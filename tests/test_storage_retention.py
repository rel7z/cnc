"""Cold-storage correctness under failure, replay, and concurrent result updates."""
import gzip,json,os,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from get_control import blocks,storage_retention as cold,result_archive,result_cleanup,pipeline,disk_reclaim
import test_blocks as fixtures
from test_s3_datasets import FakeS3

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated PostgreSQL')
class RetentionTests(unittest.TestCase):
 setUp=fixtures.BlockTests.setUp
 tearDown=fixtures.BlockTests.tearDown
 result=fixtures.BlockTests.result
 def accepted(self):
  block=blocks.claim(self.db,'w1');values=[self.result(t) for t in block['targets']]
  blocks.submit(self.db,'w1',block['id'],1,values)
  self.db.execute('UPDATE get_pipeline_config SET hot_seconds=0')
  return block,values
 def test_failed_upload_and_corrupt_restore_never_delete(self):
  self.accepted()
  class Broken(FakeS3):
   def upload_file(self,*a,**kw):raise OSError('offline')
  with self.assertRaises(OSError):cold.archive(self.db,self.temp.name,s3=Broken())
  self.assertEqual(cold.cleanup_archive(self.db,self.temp.name),0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],2)
  fake=FakeS3();answer=cold.archive(self.db,self.temp.name,s3=fake)
  path=Path(self.temp.name)/(answer['id']+'.jsonl.gz');path.write_bytes(b'corrupt')
  with self.assertRaises(RuntimeError):cold.cleanup_archive(self.db,self.temp.name,s3=fake)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],2)
 def test_verified_legacy_detail_gc_is_checkpointed_and_replay_safe(self):
  block,values=self.accepted();fake=FakeS3();answer=cold.archive(self.db,self.temp.name,s3=fake)
  ident=answer['id'];receipt=self.db.execute('SELECT receipt FROM get_storage_archives WHERE id=%s',(ident,)).fetchone()[0]
  raw=gzip.decompress(fake.objects[(receipt['bucket'],receipt['key'])]);events=[json.loads(line) for line in raw.splitlines()]
  self.assertEqual([e['result']['attempt_id'] for e in events],[r['attempt_id'] for r in values])
  self.assertEqual(cold.cleanup_archive(self.db,self.temp.name,limit=1,s3=fake),1)
  # Crash/restart: discard caches and local file, then restore from verified S3.
  cold._trusted.clear();(Path(self.temp.name)/(ident+'.jsonl.gz')).unlink()
  self.assertEqual(cold.cleanup_archive(self.db,self.temp.name,limit=1,s3=fake),1)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_attempt_receipts').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks').fetchone()[0],2)
  before=self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0]
  blocks.submit(self.db,'w1',block['id'],1,values)
  self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0],before)
  self.assertEqual(cold.cleanup_archive(self.db,self.temp.name,s3=fake),0)
 def test_cleanup_reuses_decompressor_between_committed_chunks(self):
  self.accepted();fake=FakeS3();answer=cold.archive(self.db,self.temp.name,s3=fake)
  archive_path=Path(self.temp.name)/(answer['id']+'.jsonl.gz')
  cold.cleanup_archive(self.db,self.temp.name,limit=1,s3=fake)
  stream=cold._readers[archive_path][0]
  with patch.object(cold.gzip,'open',side_effect=AssertionError('Must resume existing reader')):
   self.assertEqual(cold.cleanup_archive(self.db,self.temp.name,limit=1,s3=fake),1)
  self.assertTrue(stream.closed);self.assertNotIn(archive_path,cold._readers)

 def test_changed_result_or_active_task_is_retained(self):
  _,values=self.accepted();fake=FakeS3();cold.archive(self.db,self.temp.name,s3=fake)
  self.db.execute("UPDATE get_results SET headers='{\"new\":\"enrichment\"}'::jsonb WHERE attempt_id=%s",(values[0]['attempt_id'],))
  self.db.execute("UPDATE get_tasks SET state='leased',owner='w1',expires_at=now()+interval '1 minute' WHERE id=(SELECT task_id FROM get_results WHERE attempt_id=%s)",(values[1]['attempt_id'],))
  self.assertEqual(cold.cleanup_archive(self.db,self.temp.name,s3=fake),0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],2)
 def test_hot_results_are_never_evicted(self):
  self.accepted();self.db.execute('UPDATE get_pipeline_config SET hot_seconds=1800')
  self.assertEqual(cold.archive(self.db,self.temp.name,s3=FakeS3())['state'],'idle')
 def source(self):
  dataset=uuid4();corpus=uuid4()
  self.db.execute("INSERT INTO get_datasets(id,name,source_type,state) VALUES(%s,'source','legacy','ready'),(%s,'corpus','legacy','ready')",(dataset,corpus))
  corpus_id=self.db.execute("INSERT INTO get_wp_campaign_corpora(dataset_id,target,hosts,state) VALUES(%s,10,5,'ready') RETURNING id",(corpus,)).fetchone()[0]
  self.db.execute("INSERT INTO get_wp_campaign_batches(kind,dataset_id,corpus_merged) VALUES('cc',%s,true)",(dataset,))
  domains=[r[0] for r in self.db.execute('SELECT id FROM get_domains ORDER BY id LIMIT 2').fetchall()]
  for ident in domains:
   self.db.execute('INSERT INTO get_dataset_domains(dataset_id,domain_id) VALUES(%s,%s),(%s,%s)',(dataset,ident,corpus,ident))
   self.db.execute('INSERT INTO get_wp_campaign_claims(domain_id,dataset_id,corpus_id) VALUES(%s,%s,%s)',(ident,dataset,corpus_id))
  return dataset,corpus
 def test_redundant_source_roundtrip_preserves_ids_corpus_and_claims(self):
  dataset,corpus=self.source();before=self.db.execute('SELECT id,domain_id FROM get_dataset_domains WHERE dataset_id=%s ORDER BY id',(dataset,)).fetchall();fake=FakeS3()
  self.assertEqual(cold.archive(self.db,self.temp.name,'membership',fake)['state'],'verified')
  self.assertEqual(cold.cleanup_archive(self.db,self.temp.name,s3=fake),2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_dataset_domains WHERE dataset_id=%s',(dataset,)).fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_dataset_domains WHERE dataset_id=%s',(corpus,)).fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wp_campaign_claims').fetchone()[0],2)
  with self.assertRaises(ValueError):blocks.create_run(self.db,'cannot scan archived',[dataset])
  cold.restore_membership(self.db,dataset,self.temp.name,s3=fake)
  self.assertEqual(self.db.execute('SELECT id,domain_id FROM get_dataset_domains WHERE dataset_id=%s ORDER BY id',(dataset,)).fetchall(),before)
  self.assertEqual(cold.archive(self.db,self.temp.name,'membership',fake)['state'],'idle')
 def test_source_with_run_or_unassigned_claim_never_evicted(self):
  dataset,_=self.source();blocks.create_run(self.db,'active source',[dataset])
  self.assertEqual(cold.archive(self.db,self.temp.name,'membership',FakeS3())['state'],'idle')
 def test_cleanup_phases_commit_independently_and_reduce_retry_batch(self):
  from unittest.mock import MagicMock
  health=MagicMock();batches={p:1000 for p in ['cold','payload','compact','inbox','receipts']}
  def phase(db,name,limit):
   if name=='inbox':raise __import__('psycopg').errors.QueryCanceled('fixture timeout')
   return 1
  with patch.object(cold,'cleanup_archive',return_value=0),patch.object(result_archive,'cleanup_phase',side_effect=phase) as phases:
   self.assertEqual(result_cleanup.cycle(self.db,self.temp.name,health,batches),3)
   self.assertEqual(batches['inbox'],500)
   self.assertEqual([x.args[1] for x in phases.call_args_list],['payload','compact','inbox','receipts'])
 def test_disk_hysteresis_survives_service_calls(self):
  from types import SimpleNamespace
  def check(free):
   with patch.object(pipeline.shutil,'disk_usage',return_value=SimpleNamespace(free=free*1024**3)):
    return pipeline.admission_credit(self.db,Path('/'))
  self.assertFalse(check(34)['new_blocks_allowed']);self.assertFalse(check(37)['new_blocks_allowed'])
  self.assertTrue(check(41)['new_blocks_allowed']);self.assertTrue(check(37)['new_blocks_allowed'])
  self.assertEqual(check(24)['credit'],0)

 def test_legacy_receipts_do_not_block_later_closed_blocks(self):
  from get_control import projection
  self.db.execute('UPDATE get_pipeline_config SET enabled=true,hot_seconds=0')
  jobs=[]
  for worker in ['w1','w2']:
   job=blocks.claim(self.db,worker);values=[self.result(t) for t in job['targets']]
   blocks.submit(self.db,worker,job['id'],1,values,deferred=True);jobs.append((worker,job,values))
  while projection.step(self.db,0,1):pass
  for worker,job,_ in jobs:blocks.complete(self.db,worker,job['id'],1)
  self.db.execute("UPDATE get_pipeline_closed_blocks SET closed_at=now()-interval '1 minute' WHERE block_id=%s",(jobs[0][1]['id'],))
  self.db.execute('INSERT INTO get_attempt_receipts(attempt_id,task_id,owner,generation,authoritative,outcome,payload_sha256) SELECT attempt_id,task_id,owner,generation,authoritative,outcome,payload_sha256 FROM get_pipeline_receipts WHERE attempt_id=ANY(%s::uuid[])',([r['attempt_id'] for r in jobs[0][2]],))
  result_archive.archive(self.db,Path(self.temp.name)/'raw',FakeS3())
  result_archive.cleanup_phase(self.db,'payload')
  result_archive.cleanup_phase(self.db,'compact');result_archive.cleanup_phase(self.db,'compact')
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_attempt_receipts').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks').fetchone()[0],2)
  self.assertIsNone(self.db.execute('SELECT compacted_at FROM get_pipeline_closed_blocks WHERE block_id=%s',(jobs[0][1]['id'],)).fetchone()[0])
  self.assertIsNotNone(self.db.execute('SELECT compacted_at FROM get_pipeline_closed_blocks WHERE block_id=%s',(jobs[1][1]['id'],)).fetchone()[0])
 def test_closed_proof_allows_inbox_gc_while_legacy_fk_holds_tasks(self):
  from get_control import projection,block_lifecycle
  self.db.execute('UPDATE get_pipeline_config SET enabled=true,hot_seconds=0')
  b=blocks.claim(self.db,'w1');values=[self.result(t) for t in b['targets']]
  blocks.submit(self.db,'w1',b['id'],1,values,deferred=True)
  while projection.step(self.db,0,1):pass
  blocks.complete(self.db,'w1',b['id'],1)
  self.db.execute('INSERT INTO get_attempt_receipts(attempt_id,task_id,owner,generation,authoritative,outcome,payload_sha256) SELECT attempt_id,task_id,owner,generation,authoritative,outcome,payload_sha256 FROM get_pipeline_receipts')
  raw=result_archive.archive(self.db,Path(self.temp.name)/'raw',FakeS3())
  result_archive.cleanup_phase(self.db,'payload');result_archive.cleanup_phase(self.db,'compact')
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_block_lifecycle').fetchone()[0],1)
  self.assertEqual(result_archive.cleanup_phase(self.db,'inbox'),2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks').fetchone()[0],2)
  proof=self.db.execute('SELECT checkpoint_hash,archive_receipts FROM get_block_lifecycle').fetchone()
  self.db.execute('DELETE FROM get_attempt_receipts')
  # Cursor wraps, then tasks are reclaimed without the original inbox rows.
  result_archive.cleanup_phase(self.db,'compact');result_archive.cleanup_phase(self.db,'compact')
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT checkpoint_hash,archive_receipts FROM get_block_lifecycle').fetchone(),proof)
 def test_proof_scan_resumes_at_committed_chunk(self):
  from get_control import projection,block_lifecycle
  self.db.execute('UPDATE get_pipeline_config SET enabled=true,hot_seconds=0')
  b=blocks.claim(self.db,'w1');values=[self.result(t) for t in b['targets']]
  blocks.submit(self.db,'w1',b['id'],1,values,deferred=True)
  while projection.step(self.db,0,1):pass
  blocks.complete(self.db,'w1',b['id'],1)
  result_archive.archive(self.db,Path(self.temp.name)/'raw',FakeS3());result_archive.cleanup_phase(self.db,'payload')
  with self.db.transaction():self.assertFalse(block_lifecycle.seal(self.db,b['id'],limit=1))
  first=self.db.execute('SELECT event_cursor,event_count FROM get_block_proof_scan').fetchone()
  self.assertEqual(first[1],1)
  # A failed next transaction must leave the committed checkpoint untouched.
  with self.assertRaises(RuntimeError):
   with self.db.transaction():
    block_lifecycle.seal(self.db,b['id'],limit=1);raise RuntimeError('crash')
  self.assertEqual(self.db.execute('SELECT event_cursor,event_count FROM get_block_proof_scan').fetchone(),first)
  for _ in range(6):
   with self.db.transaction():done=block_lifecycle.seal(self.db,b['id'],limit=1)
   if done:break
  self.assertTrue(done)
  self.assertEqual(self.db.execute('SELECT member_count,event_count FROM get_block_lifecycle').fetchone(),(2,2))
 def test_quarantine_or_unverified_archive_cannot_seal_block(self):
  from get_control import projection,block_lifecycle
  self.db.execute('UPDATE get_pipeline_config SET enabled=true,hot_seconds=0')
  b=blocks.claim(self.db,'w1');values=[self.result(t) for t in b['targets']]
  blocks.submit(self.db,'w1',b['id'],1,values,deferred=True)
  while projection.step(self.db,0,1):pass
  blocks.complete(self.db,'w1',b['id'],1)
  with self.db.transaction():self.assertFalse(block_lifecycle.seal(self.db,b['id']))
  result_archive.archive(self.db,Path(self.temp.name)/'raw',FakeS3());result_archive.cleanup_phase(self.db,'payload')
  self.db.execute("UPDATE get_pipeline_inbox SET state='quarantined'")
  with self.db.transaction():self.assertFalse(block_lifecycle.seal(self.db,b['id']))
  self.assertEqual(result_archive.cleanup_phase(self.db,'inbox'),0)
 def test_active_legacy_receipts_survive_seven_days(self):
  from get_control import store
  self.accepted()
  self.db.execute("UPDATE get_attempt_receipts SET received_at=now()-interval '8 days'")
  store.maintenance(self.db)
  result_archive.cleanup_phase(self.db,'receipts')
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_attempt_receipts').fetchone()[0],2)
  self.db.execute("UPDATE get_runs SET state='stopped',finished_at=now()-interval '8 days'")
  result_archive.cleanup_phase(self.db,'receipts')
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_attempt_receipts').fetchone()[0],0)
 def test_retry_does_not_erase_monotonic_gc_counter(self):
  from unittest.mock import MagicMock
  self.db.execute("INSERT INTO get_storage_progress(name,detail) VALUES('gc_inbox','{\"total_removed\":123,\"removed\":7}'::jsonb)")
  def fail(db,name,limit):
   if name=='inbox':raise __import__('psycopg').errors.QueryCanceled('fixture')
   return 0
  with patch.object(cold,'background_ready',return_value=True),patch.object(cold,'cleanup_archive',return_value=0),patch.object(result_archive,'cleanup_phase',side_effect=fail):
   result_cleanup.cycle(self.db,self.temp.name,MagicMock(),{p:1000 for p in ['cold','payload','compact','inbox','receipts']})
  detail=self.db.execute("SELECT detail FROM get_storage_progress WHERE name='gc_inbox'").fetchone()[0]
  self.assertEqual(detail['total_removed'],123);self.assertEqual(detail['state'],'retrying')
 def test_maintenance_reports_overlapping_vacuum_lock_without_crashing(self):
  import psycopg
  from types import SimpleNamespace
  self.db.execute('CREATE TABLE reclaim_fixture(id bigint)');self.db.execute('INSERT INTO reclaim_fixture SELECT generate_series(1,100)');self.db.execute('ANALYZE reclaim_fixture')
  with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True,options='-c search_path='+self.schema) as other:
   other.execute('BEGIN');other.execute('LOCK TABLE reclaim_fixture IN SHARE UPDATE EXCLUSIVE MODE')
   with patch.object(disk_reclaim,'TABLES',('reclaim_fixture',)),patch.object(disk_reclaim,'MIN_BYTES',1),patch.object(disk_reclaim.shutil,'disk_usage',return_value=SimpleNamespace(free=33*1024**3)):
    answer=disk_reclaim.maintain(self.db,Path('/'))
   self.assertEqual(answer['state'],'waiting_lock');other.execute('ROLLBACK')
  self.assertEqual(self.db.execute('SELECT count(*) FROM reclaim_fixture').fetchone()[0],100)
 def test_supervisor_stop_cancels_the_database_statement(self):
  import subprocess,sys,time,signal
  marker='retention_stop_'+uuid4().hex
  code="from get_control import disk_reclaim as m\ndef block(db,**kwargs): db.execute('SELECT pg_sleep(20)')\nm.maintain=block\nm.main()"
  env=dict(os.environ,GET_DATABASE_URL=os.environ['GET_TEST_DSN']+' application_name='+marker)
  child=subprocess.Popen([sys.executable,'-c',code],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
  try:
   until=time.monotonic()+5
   while time.monotonic()<until:
    if self.db.execute("SELECT 1 FROM pg_stat_activity WHERE application_name=%s AND state='active'",(marker,)).fetchone():break
    time.sleep(.05)
   else:self.fail('Disposable maintenance backend did not start')
   child.send_signal(signal.SIGTERM);child.communicate(timeout=5)
   self.assertNotEqual(child.returncode,-signal.SIGTERM)
   self.assertFalse(self.db.execute("SELECT 1 FROM pg_stat_activity WHERE application_name=%s AND state='active'",(marker,)).fetchone())
  finally:
   if child.poll() is None:child.kill();child.communicate()
 def test_background_io_yields_to_projection_unless_disk_recovery_is_required(self):
  from types import SimpleNamespace
  self.db.execute('UPDATE get_pipeline_health SET projection_lag_seconds=90,observed_at=now()')
  with patch.object(cold.shutil,'disk_usage',return_value=SimpleNamespace(free=39*1024**3)):
   self.assertFalse(cold.background_ready(self.db,Path('/')))
   self.db.execute('UPDATE get_pipeline_config SET disk_paused=true')
   self.assertTrue(cold.background_ready(self.db,Path('/')))
   self.db.execute('UPDATE get_pipeline_config SET disk_paused=false')
   self.db.execute('UPDATE get_pipeline_health SET projection_lag_seconds=0')
   self.assertTrue(cold.background_ready(self.db,Path('/')))
 def test_maintenance_is_idle_in_healthy_hysteresis_band(self):
  from types import SimpleNamespace
  self.db.execute('UPDATE get_pipeline_config SET disk_paused=false')
  with patch.object(disk_reclaim.shutil,'disk_usage',return_value=SimpleNamespace(free=38*1024**3)):
   answer=disk_reclaim.maintain(self.db,Path('/'))
  self.assertEqual(answer['state'],'idle')
 def test_native_reclaim_returns_physical_relation_space(self):
  from types import SimpleNamespace
  self.db.execute('CREATE TABLE reclaim_fixture(id bigint PRIMARY KEY,payload text)')
  self.db.execute("INSERT INTO reclaim_fixture SELECT n,repeat(md5(n::text),30) FROM generate_series(1,5000) n")
  self.db.execute('ANALYZE reclaim_fixture')
  before=self.db.execute("SELECT pg_total_relation_size('reclaim_fixture')").fetchone()[0]
  self.db.execute("INSERT INTO get_storage_progress(name,detail) VALUES('baseline_reclaim_fixture',jsonb_build_object('bytes',%s::bigint,'rows',5000))",(before,))
  self.db.execute('DELETE FROM reclaim_fixture')
  with patch.object(disk_reclaim,'TABLES',('reclaim_fixture',)),patch.object(disk_reclaim,'MIN_BYTES',1),patch.object(disk_reclaim.shutil,'disk_usage',return_value=SimpleNamespace(free=33*1024**3)):
   answer=disk_reclaim.maintain(self.db,Path('/'))
  after=self.db.execute("SELECT pg_total_relation_size('reclaim_fixture')").fetchone()[0]
  self.assertEqual(answer['state'],'reclaimed');self.assertLess(after,before)
  baseline=self.db.execute("SELECT detail FROM get_storage_progress WHERE name='baseline_reclaim_fixture'").fetchone()[0]
  self.assertEqual(baseline['bytes'],after);self.assertEqual(baseline['rows'],0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_dataset_domains').fetchone()[0],5)

class ReclaimBudgetTests(unittest.TestCase):
 def test_insufficient_disk_refuses_rewrite(self):
  self.assertFalse(disk_reclaim.budget(30*1024**3,10*1024**3,100,100,25)['allowed'])
 def test_small_live_tail_can_be_reclaimed_without_crossing_floor(self):
  self.assertTrue(disk_reclaim.budget(33*1024**3,10*1024**3,1,100,25)['allowed'])

 def test_null_payload_space_is_detected_even_without_row_deletion(self):
  estimate=disk_reclaim.budget(36*1024**3,10*1024**3,10000000,10000000,25,16,int(.2*1024**3))
  self.assertTrue(estimate['allowed']);self.assertLess(estimate['estimated_copy_bytes'],3*1024**3)

if __name__=='__main__':unittest.main()
