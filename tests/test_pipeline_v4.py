import os,unittest,json,asyncio
from pathlib import Path
from unittest.mock import patch
from get_control import blocks,pipeline,projection,receipt_migration,journal,store
from get_control.receipt_ledger import READER_VERSION
from test_s3_datasets import FakeS3
import test_blocks as fixtures

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated PostgreSQL')
class CompactPipelineTests(unittest.TestCase):
 setUp=fixtures.BlockTests.setUp
 tearDown=fixtures.BlockTests.tearDown
 result=fixtures.BlockTests.result
 def enable(self):
  receipt_migration.activate(self.db,{name:READER_VERSION for name in ['controller','ingest','archive','cleanup',*['projector-'+str(i) for i in range(4)]]},guard_verified=True)
  self.db.execute('UPDATE get_pipeline_config SET enabled=true')
 def drain(self):
  while projection.step(self.db,0,1):pass
  projection.aggregate(self.db)
 def test_compact_write_replay_projection_and_atomic_rollback(self):
  self.enable();b=blocks.claim(self.db,'w1');values=[self.result(t) for t in b['targets']]
  with self.assertRaises(RuntimeError):
   with self.db.transaction():
    blocks.submit(self.db,'w1',b['id'],1,values,deferred=True);raise RuntimeError('crash before commit')
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_receipt_ledger').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_journal_rows').fetchone()[0],0)
  answer=blocks.submit(self.db,'w1',b['id'],1,values,deferred=True)
  self.assertEqual(len(answer['persisted']),2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_journal_hot').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_pipeline_receipts').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_receipt_ledger').fetchone()[0],2)
  blocks.submit(self.db,'w1',b['id'],1,values,deferred=True);self.drain()
  self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT sum(attempts) FROM get_admission_seconds').fetchone()[0],2)
  with self.assertRaisesRegex(ValueError,'identity'):blocks.submit(self.db,'w1',b['id'],1,[dict(values[0],status_code=201)],deferred=True)
 def test_quarantine_is_separate_and_replay_returns_to_hot_bucket_once(self):
  self.enable();b=blocks.claim(self.db,'w1');values=[self.result(t) for t in b['targets']]
  blocks.submit(self.db,'w1',b['id'],1,values,deferred=True)
  with patch.object(projection,'materialize',side_effect=ValueError('poison')):
   for _ in range(8):projection.step(self.db,0,1)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_journal_quarantine').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_journal_hot').fetchone()[0],0)
  self.db.execute("UPDATE get_journal_rows SET state='ready',failures=0,error=NULL WHERE state='quarantined'")
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_journal_quarantine').fetchone()[0],0)
  self.drain();self.db.execute("UPDATE get_journal_rows SET state='ready' WHERE state='quarantined'");self.drain()
  self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0],2)
 def test_s3_failure_keeps_full_legacy_receipts_until_verified(self):
  self.db.execute('UPDATE get_pipeline_config SET enabled=true')
  b=blocks.claim(self.db,'w1');values=[self.result(t) for t in b['targets']]
  blocks.submit(self.db,'w1',b['id'],1,values,deferred=True);self.enable()
  class Broken(FakeS3):
   def upload_file(self,*args,**kwargs):raise OSError('offline')
  with self.assertRaises(OSError):receipt_migration.step(self.db,self.temp.name,Broken())
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_pipeline_receipts').fetchone()[0],2)
  answer=receipt_migration.step(self.db,self.temp.name,FakeS3())
  self.assertEqual(answer['state'],'committed')
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_pipeline_receipts').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_receipt_ledger').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT keys FROM get_receipt_archives').fetchone()[0],[])
  blocks.submit(self.db,'w1',b['id'],1,values,deferred=True)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_journal_rows').fetchone()[0],2)
 def test_cutover_refuses_old_reader_or_missing_rollback_guard(self):
  with self.assertRaisesRegex(RuntimeError,'readers'):receipt_migration.activate(self.db,{})
  self.assertEqual(self.db.execute('SELECT writer FROM get_receipt_control').fetchone()[0],'legacy')
 def test_disk_pressure_acknowledges_only_exact_committed_replays(self):
  import psycopg
  from psycopg_pool import ConnectionPool
  from aiohttp.test_utils import TestClient,TestServer
  from get_control.ingestion import application
  self.enable();token=store.register_worker(self.db,'w3');b=blocks.claim(self.db,'w3');values=[self.result(t) for t in b['targets']]
  blocks.submit(self.db,'w3',b['id'],1,values[:1],deferred=True)
  async def check():
   pool=ConnectionPool(os.environ['GET_TEST_DSN'],kwargs={'autocommit':True,'options':'-c search_path='+self.schema},min_size=1,max_size=2)
   try:
    with patch.object(pipeline,'admission_credit',return_value={'credit':0,'reason':'disk_hard','new_blocks_allowed':False}):
     async with TestClient(TestServer(application(pool,Path(self.temp.name)))) as http:
      payload={'block_id':b['id'],'generation':1,'results':values[:1]};headers={'Authorization':'Bearer '+token}
      response=await http.post('/api/v3/agent/blocks-submit',json=payload,headers=headers)
      self.assertEqual(response.status,200,await response.text())
      payload['results']=values;response=await http.post('/api/v3/agent/blocks-submit',json=payload,headers=headers)
      self.assertEqual(response.status,503,await response.text())
   finally:pool.close()
  asyncio.run(check())
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_receipt_ledger').fetchone()[0],1)
  self.assertEqual(self.db.execute('SELECT completed_count FROM get_blocks').fetchone()[0],1)
 def scoped_nondeferred(self,compact):
  from uuid import uuid4
  if compact:self.enable()
  self.db.execute('UPDATE get_runs SET policy=policy||%s::jsonb WHERE id=%s',(json.dumps({'worker_ids':['w1']}),self.run))
  first=blocks.claim(self.db,'w1');values=[self.result(t) for t in first['targets']]
  blocks.submit(self.db,'w1',first['id'],1,values,deferred=False,protocol=3)
  other=blocks.create_run(self.db,'second scope',[self.dataset],worker_ids=['w2'],size=2)
  second=blocks.claim(self.db,'w2');next_values=[self.result(t) for t in second['targets']]
  next_values[0]['attempt_id']=values[0]['attempt_id']
  blocks.submit(self.db,'w2',second['id'],1,next_values,deferred=False,protocol=3)
  blocks.submit(self.db,'w2',second['id'],1,next_values,deferred=False,protocol=3)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],4)
  with self.assertRaisesRegex(ValueError,'identity'):blocks.submit(self.db,'w2',second['id'],1,next_values[:1],deferred=False,protocol=2)
 def test_v3_nondeferred_scoping_in_legacy_writer(self):self.scoped_nondeferred(False)
 def test_v3_nondeferred_scoping_in_compact_writer(self):self.scoped_nondeferred(True)
 def test_cutover_preserves_reader_floor_and_rejects_short_detail_retention(self):
  readers={name:READER_VERSION for name in ['controller','ingest','archive','cleanup',*['projector-'+str(i) for i in range(4)]]}
  self.db.execute('UPDATE get_pipeline_config SET hot_seconds=60')
  with self.assertRaisesRegex(RuntimeError,'30 minutes'):receipt_migration.activate(self.db,readers,True)
  self.assertEqual(self.db.execute('SELECT writer FROM get_receipt_control').fetchone()[0],'legacy')
  self.db.execute('UPDATE get_pipeline_config SET hot_seconds=1800')
  self.db.execute('UPDATE get_receipt_control SET minimum_reader=%s',(READER_VERSION+1,))
  with self.assertRaisesRegex(RuntimeError,'reader'):receipt_migration.activate(self.db,readers,True)
  self.assertEqual(self.db.execute('SELECT minimum_reader FROM get_receipt_control').fetchone()[0],READER_VERSION+1)
 def test_corrupt_restore_does_not_prune_or_commit_archive(self):
  self.db.execute('UPDATE get_pipeline_config SET enabled=true')
  b=blocks.claim(self.db,'w1');values=[self.result(t) for t in b['targets']]
  blocks.submit(self.db,'w1',b['id'],1,values,deferred=True);self.enable()
  import gzip
  def corrupt(receipt,path,**kwargs):
   with gzip.open(path,'wt') as stream:stream.write('{}\n')
  with patch.object(receipt_migration,'restore',side_effect=corrupt):
   with self.assertRaisesRegex(RuntimeError,'mismatch'):receipt_migration.step(self.db,self.temp.name,FakeS3())
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_pipeline_receipts').fetchone()[0],2)
  self.assertEqual(self.db.execute("SELECT count(*) FROM get_receipt_archives WHERE state='committed'").fetchone()[0],0)
 def test_journal_boundary_partition_only_drops_after_safe_age_and_proof(self):
  from datetime import datetime,timedelta,timezone
  from psycopg import sql
  self.enable()
  now=datetime.now(timezone.utc);old=now-timedelta(hours=2)
  journal.ensure_windows(self.db,old,hours=0)
  lower=old.replace(minute=old.minute//15*15,second=0,microsecond=0)
  name='get_journal_'+lower.strftime('%Y%m%d_%H%M')
  # Even an empty bucket cannot be reclaimed before its youngest possible
  # event has had 30 minutes online. Once aged, whole-bucket drop is bounded.
  self.assertIsNone(journal.reclaim(self.db,lower+timedelta(minutes=44)))
  self.assertEqual(journal.reclaim(self.db,now),name)
  self.assertIsNone(self.db.execute('SELECT to_regclass(%s)',(name,)).fetchone()[0])
 def test_progress_probe_sees_idle_worker_with_ready_controller_backlog(self):
  from get_control import progress_watchdog
  from types import SimpleNamespace
  store.register_worker(self.db,'get-fixture')
  self.db.execute("UPDATE get_workers SET heartbeat_at=now(),resources='{}' WHERE id='get-fixture'")
  with patch.object(progress_watchdog,'cnc',return_value=[{'id':'fixture','status':'online'}]),patch.object(progress_watchdog.subprocess,'run',return_value=SimpleNamespace(returncode=1)),patch.object(pipeline,'admission_credit',return_value={'credit':1024,'reason':None}):
   values=progress_watchdog.samples(self.db,Path(self.temp.name))
  worker=next(v for v in values if v.stage=='worker:fixture')
  self.assertGreater(worker.backlog,0);self.assertTrue(worker.available)
 def test_capacity_refusal_happens_before_creating_a_run(self):
  from get_control import capacity
  from types import SimpleNamespace
  self.db.execute('UPDATE get_capacity_policy SET enabled=true')
  before=self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0]
  with patch.object(capacity.shutil,'disk_usage',return_value=SimpleNamespace(free=0)):
   with self.assertRaises(capacity.CapacityHeld):blocks.create_run(self.db,'must not dispatch',[self.dataset])
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],before)
 def test_retention_skips_already_cleaned_runs(self):
  from get_control import receipt_retention
  from uuid import uuid4
  self.enable()
  empty=uuid4();self.db.execute("INSERT INTO get_runs(id,name,state,finished_at) VALUES(%s,'already cleaned','completed',now()-interval '10 days')",(empty,))
  self.db.execute("UPDATE get_runs SET state='stopped',finished_at=now()-interval '8 days' WHERE id=%s",(self.run,))
  partition='get_receipt_run_'+str(self.run).replace('-','')
  self.assertIsNotNone(self.db.execute('SELECT to_regclass(%s)',(partition,)).fetchone()[0])
  receipt_retention.expire(self.db)
  self.assertIsNone(self.db.execute('SELECT to_regclass(%s)',(partition,)).fetchone()[0])
 def test_concurrent_compact_duplicate_admission_counts_once(self):
  from concurrent.futures import ThreadPoolExecutor
  import psycopg,threading
  self.enable();b=blocks.claim(self.db,'w1');values=[self.result(t) for t in b['targets']];barrier=threading.Barrier(2)
  def send():
   with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as other:
    other.execute('SET search_path TO '+self.schema);other.execute("SET statement_timeout='5s'");barrier.wait(timeout=5)
    return blocks.submit(other,'w1',b['id'],1,values,deferred=True,protocol=3)
  with ThreadPoolExecutor(max_workers=2) as pool:answers=list(pool.map(lambda _:send(),range(2)))
  for answer in answers:self.assertEqual(set(answer['persisted']),{v['attempt_id'] for v in values})
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_receipt_ledger').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_journal_hot').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT sum(attempts) FROM get_admission_seconds').fetchone()[0],2)
