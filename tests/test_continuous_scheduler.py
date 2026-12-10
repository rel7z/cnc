"""Behavioral regression for the continuous dispatcher, using isolated SQL only."""
import json,os,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
from get_control import campaign,campaign_scheduler,collection,capacity,blocks,store,projection,receipt_migration
from get_control.receipt_ledger import READER_VERSION
import test_get_v2 as fixtures
import test_blocks as block_fixtures

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated PostgreSQL')
class ContinuousSchedulerTests(unittest.TestCase):
 tearDown=fixtures.GetIntegrationTests.tearDown
 dataset=fixtures.GetIntegrationTests.dataset
 result=block_fixtures.BlockTests.result
 def setUp(self):
  fixtures.GetIntegrationTests.setUp(self)
  store.register_worker(self.db,'one');store.register_worker(self.db,'two')
  self.db.execute("UPDATE get_workers SET heartbeat_at=now(),resources='{\"protocol\":\"dataset_blocks_v1\"}' WHERE id='one'")
  campaign.configure(self.db,'all',target=100000000,canary=1000,batch=50000)
  self.db.execute('UPDATE get_wp_campaign SET managed_dispatch=true')
  self.disk=patch('shutil.disk_usage',return_value=SimpleNamespace(free=1024*1024**3));self.disk.start();self.addCleanup(self.disk.stop)
 def add(self,count=10):
  after=self.db.execute('SELECT cursor FROM get_wp_campaign_sources ORDER BY id LIMIT 1').fetchone()[0]
  source=self.db.execute('SELECT id FROM get_wp_campaign_sources ORDER BY id LIMIT 1').fetchone()[0]
  return campaign.add_batch(self.db,source,after,[f's{after+i}.example.org' for i in range(count)],count)
 def tick(self):return campaign_scheduler.tick(self.db,self.root)
 def test_discovery_only_commits_inputs_dispatch_does_not_wait_for_eight_workers(self):
  self.assertIsNone(self.add());self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
  with patch.object(campaign,'cc_tick',side_effect=AssertionError('must not collect')),patch.object(campaign,'ct_tick',side_effect=AssertionError('must not collect')):
   self.tick()
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
  self.assertIsNotNone(blocks.claim(self.db,'one'))
 def test_partial_corpus_is_released_without_waiting_for_fifty_million(self):
  self.db.execute('UPDATE get_wp_campaign SET collect_before_scan=50000000')
  self.add(256);self.assertEqual(self.db.execute('SELECT state FROM get_wp_campaign_corpora').fetchone()[0],'collecting')
  self.tick()
  count,state,run=self.db.execute('SELECT hosts,state,run_id FROM get_wp_campaign_corpora').fetchone()
  self.assertEqual(count,256);self.assertEqual(state,'running');self.assertIsNotNone(run)
  self.assertEqual(len(blocks.claim(self.db,'one')['targets']),128)
 def test_slow_first_corpus_does_not_prevent_next_pack_from_running(self):
  self.db.execute('UPDATE get_wp_campaign SET collect_before_scan=50000000')
  self.add(256);self.tick();first=blocks.claim(self.db,'one');second=blocks.claim(self.db,'one',[first['id']])
  self.assertIsNotNone(second)
  self.add(256);self.tick()
  self.assertEqual(self.db.execute("SELECT count(*) FROM get_wp_campaign_corpora WHERE state='running'").fetchone()[0],2)
  other=blocks.claim(self.db,'two');self.assertNotEqual(other['run_id'],first['run_id'])
 def test_zero_workers_wait_then_one_worker_resumes_without_service_restart(self):
  self.db.execute("UPDATE get_workers SET heartbeat_at=NULL")
  self.add();self.tick();self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
  self.db.execute("UPDATE get_workers SET heartbeat_at=now() WHERE id='one'")
  self.tick();self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
 def test_user_pause_is_preserved(self):
  self.add();self.db.execute("UPDATE get_wp_campaign SET state='paused'")
  for _ in range(3):self.assertEqual(self.tick()['state'],'paused')
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
 def test_partial_worker_pool_can_collect_while_another_pack_is_running(self):
  self.db.execute('UPDATE get_wp_campaign SET collect_before_scan=50000000')
  self.add(256);self.tick();self.db.execute('UPDATE get_collection_config SET enabled=true')
  source=self.db.execute("INSERT INTO get_wp_campaign_sources(url,kind) VALUES('https://data.commoncrawl.org/source.parquet','parquet') RETURNING id").fetchone()[0]
  collection.enqueue(self.db)
  self.assertIsNotNone(collection.claim(self.db,'two'))
 def test_missing_capacity_sample_creates_one_canary_then_automatically_releases_full_input(self):
  readers={n:READER_VERSION for n in ['controller','ingest','archive','cleanup',*['projector-'+str(i) for i in range(4)]]}
  receipt_migration.activate(self.db,readers,True);self.db.execute('UPDATE get_pipeline_config SET enabled=true');self.db.execute('UPDATE get_capacity_policy SET enabled=true')
  self.db.execute('UPDATE get_wp_campaign SET collect_before_scan=50000000')
  self.add(1200)
  self.assertEqual(self.tick()['state'],'waiting_capacity')
  self.tick();self.tick()
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
  canary=self.db.execute("SELECT detail->>'run_id' FROM get_storage_progress WHERE name='capacity_canary'").fetchone()[0]
  for _ in range(4):
   b=blocks.claim(self.db,'one');self.assertEqual(b['run_id'],canary)
   values=[self.result(t) for t in b['targets']]
   blocks.submit(self.db,'one',b['id'],b['generation'],values,deferred=True,protocol=3)
   while projection.step(self.db,0,1):pass
   projection.aggregate(self.db);self.assertTrue(blocks.complete(self.db,'one',b['id'],b['generation'])['complete'])
  store.maintenance(self.db)
  self.assertEqual(self.db.execute('SELECT state FROM get_runs WHERE id=%s',(canary,)).fetchone()[0],'completed')
  self.tick()
  self.assertIsNotNone(self.db.execute('SELECT sample FROM get_capacity_policy').fetchone()[0])
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT state FROM get_wp_campaign').fetchone()[0],'running')
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_dataset_domains').fetchone()[0],2400)
 def test_restart_does_not_replay_schema_writes_against_busy_batch_history(self):
  import psycopg
  with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as other:
   other.execute('SET search_path TO '+self.schema)
   with other.transaction():
    other.execute('LOCK TABLE get_wp_campaign_batches IN SHARE MODE')
    self.db.execute("SET statement_timeout='500ms'")
    campaign.configure(self.db,'all',target=100000000,canary=1000,batch=50000)
  self.assertTrue(campaign.managed_dispatch(self.db))
 def test_slow_source_transaction_cannot_lock_out_ready_dispatch(self):
  import psycopg,threading
  from concurrent.futures import ThreadPoolExecutor
  from get_control import ingest
  self.add(10)
  second=self.db.execute("INSERT INTO get_wp_campaign_sources(url,kind) VALUES('https://data.commoncrawl.org/slow-source','vertices') RETURNING id").fetchone()[0]
  entered=threading.Event();release=threading.Event();original=ingest.commit_batch
  def delayed(*args,**kwargs):
   entered.set()
   if not release.wait(5):raise AssertionError('Test source release timed out')
   return original(*args,**kwargs)
  def collect():
   with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as other:
    other.execute('SET search_path TO '+self.schema)
    campaign.add_batch(other,second,0,['slow.example.org'],1)
  with ThreadPoolExecutor(max_workers=1) as pool,patch.object(ingest,'commit_batch',side_effect=delayed):
   future=pool.submit(collect);self.assertTrue(entered.wait(3))
   try:
    self.db.execute("SET lock_timeout='250ms'")
    self.tick()
    self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],1)
   finally:release.set()
   future.result(timeout=5)
  self.assertEqual(self.db.execute('SELECT collected_hosts FROM get_wp_campaign').fetchone()[0],11)
 def test_moving_to_live_pool_keeps_paused_history_and_releases_old_affinity(self):
  self.db.execute("UPDATE get_wp_campaign SET worker='one'")
  self.add(10);self.tick()
  run=self.db.execute('SELECT id FROM get_runs').fetchone()[0]
  self.db.execute("UPDATE get_runs SET state='paused' WHERE id=%s",(run,))
  campaign.configure(self.db,'all',target=100000000,canary=1000,batch=50000,allow_worker_change=True,managed=True)
  state,policy=self.db.execute('SELECT state,policy FROM get_runs WHERE id=%s',(run,)).fetchone()
  self.assertEqual(state,'paused');self.assertNotIn('worker_ids',policy)
  self.add(10);self.tick()
  newer=blocks.claim(self.db,'two');self.assertIsNotNone(newer);self.assertNotEqual(newer['run_id'],str(run))
