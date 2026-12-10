import json,os,unittest
from pathlib import Path
from unittest.mock import patch
from get_control import pipeline,projection,blocks,result_archive,store
import test_blocks as fixtures
from test_s3_datasets import FakeS3

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated PostgreSQL')
class PipelineTests(unittest.TestCase):
 setUp=fixtures.BlockTests.setUp
 tearDown=fixtures.BlockTests.tearDown
 result=fixtures.BlockTests.result
 def enable(self):self.db.execute('UPDATE get_pipeline_config SET enabled=true')
 def accept(self,result=None):
  self.enable();block=blocks.claim(self.db,'w1');results=[result(t) if result else self.result(t) for t in block['targets']]
  response=blocks.submit(self.db,'w1',block['id'],1,results,deferred=True)
  return block,results,response
 def drain(self):
  while projection.step(self.db,0,1):pass
  projection.aggregate(self.db)
 def test_ack_is_durable_before_projection_and_replay_is_exact(self):
  b,rs,answer=self.accept();self.assertEqual(answer['ack_stage'],'durable')
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT completed_count FROM get_blocks WHERE id=%s',(b['id'],)).fetchone()[0],2)
  blocks.submit(self.db,'w1',b['id'],1,rs,deferred=True)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_pipeline_inbox').fetchone()[0],2)
  with self.assertRaisesRegex(ValueError,'identity'):blocks.submit(self.db,'w1',b['id'],1,[dict(rs[0],status_code=201)],deferred=True)
  self.drain();self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0],2)
  self.drain();self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0],2)
 def test_admission_transaction_rollback_never_acknowledges_missing_payload(self):
  self.enable();b=blocks.claim(self.db,'w1');r=self.result(b['targets'][0])
  with self.assertRaises(ValueError):blocks.submit(self.db,'w1',b['id'],1,[dict(r,status_code=9999)],deferred=True)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_pipeline_inbox').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_pipeline_receipts').fetchone()[0],0)
 def test_retry_receipt_and_accepted_observation_survives_expiry(self):
  b,rs,_=self.accept(lambda t:self.result(t,'timeout'))
  self.db.execute("UPDATE get_block_leases SET expires_at=now()-interval '1 second'")
  self.drain();self.assertEqual(self.db.execute('SELECT attempts FROM get_run_commits').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0],0)
  self.assertTrue(blocks.submit(self.db,'w1',b['id'],1,rs,deferred=True)['discarded'])
 def test_wp_projection_and_unrequested_plugin_branch(self):
  def result(t):
   r=self.result(t);r['final_url']='https://'+t['host']+'/'
   r['cms']={'name':'wordpress','verdict':'verified','version':'wordpress-homepage-v1','complete':True,'evidence':['WordPress generator metadata']}
   r['plugin_scan']={'version':'wp-plugins-homepage-v1','mode':'homepage_assets','state':'complete','plugins':[{'slug':'akismet','asset_paths':['/wp-content/plugins/akismet/a.js'],'version_hints':[]}]}
   return r
  b,rs,_=self.accept(result);self.drain()
  self.assertEqual(self.db.execute('SELECT unique_hosts FROM get_wordpress_live_progress').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_site_plugins').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_results WHERE plugin_scan IS NOT NULL').fetchone()[0],0)
 def test_projection_failure_keeps_inbox_then_quarantines_only_poison(self):
  self.accept()
  with patch('get_control.projection.materialize',side_effect=ValueError('poison')):
   for _ in range(8):projection.step(self.db,0,1)
  self.assertEqual(self.db.execute("SELECT count(*) FROM get_pipeline_inbox WHERE state='projected'").fetchone()[0],0)
  self.assertGreater(self.db.execute("SELECT count(*) FROM get_journal_quarantine WHERE state='quarantined'").fetchone()[0],0)
 def test_projection_lock_does_not_block_lease_heartbeat(self):
  import psycopg,time
  b,_,_=self.accept()
  with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True,options='-c search_path='+self.schema) as other:
   other.execute('BEGIN');other.execute('LOCK TABLE get_wordpress_live IN ACCESS EXCLUSIVE MODE')
   start=time.monotonic();answer=blocks.heartbeat(self.db,'w1',[{'id':b['id'],'generation':1}],{})
   self.assertLess(time.monotonic()-start,.5);self.assertEqual(len(answer),1);other.execute('ROLLBACK')
 def test_archive_verified_before_payload_gc_and_resume(self):
  b,_,_=self.accept();self.drain();s3=FakeS3()
  self.db.execute('UPDATE get_pipeline_config SET hot_seconds=0')
  self.assertEqual(result_archive.cleanup(self.db),0)
  class Broken(FakeS3):
   def upload_file(self,*args,**kw):raise OSError('offline')
  with self.assertRaises(OSError):result_archive.archive(self.db,Path(self.temp.name)/'archive',Broken())
  first=self.db.execute('SELECT id FROM get_pipeline_archives').fetchone()[0]
  self.assertEqual(result_archive.cleanup(self.db),0)
  result=result_archive.archive(self.db,Path(self.temp.name)/'archive',s3)
  self.assertEqual(result['state'],'verified');self.assertEqual(result['id'],str(first))
  self.assertEqual(result_archive.cleanup(self.db),2)
 def test_explicit_plugin_search_is_projected_with_original_match_shape(self):
  self.db.execute("UPDATE get_runs SET policy=policy||'{\"plugin_slugs\":[\"akismet\"]}'::jsonb")
  def result(t):
   r=self.result(t);r['final_url']='https://'+t['host']+'/'
   r['plugin_scan']={'version':'wp-plugins-homepage-v1','mode':'homepage_assets','state':'complete','plugins':[{'slug':'akismet','asset_paths':['/wp-content/plugins/akismet/a.js'],'version_hints':[]}]}
   return r
  self.accept(result);self.drain()
  self.assertEqual(self.db.execute('SELECT completed,detected FROM get_plugin_search_progress').fetchone(),(2,2))
  self.assertEqual(self.db.execute('SELECT domains FROM get_plugin_search_counts').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT sites_observed FROM get_plugin_counts').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT matches FROM get_plugin_search_results LIMIT 1').fetchone()[0][0]['slug'],'akismet')
 def test_v3_attempt_identity_is_scoped_to_run_and_v2_remains_strict(self):
  self.enable();self.db.execute("UPDATE get_runs SET policy=policy||'{\"worker_ids\":[\"w1\"]}'::jsonb")
  first=blocks.claim(self.db,'w1');r1=self.result(first['targets'][0])
  blocks.submit(self.db,'w1',first['id'],1,[r1],deferred=True,protocol=3)
  other=blocks.create_run(self.db,'other',[self.dataset],['w2'],size=2);second=blocks.claim(self.db,'w2');r2=self.result(second['targets'][0]);r2['attempt_id']=r1['attempt_id']
  with self.assertRaisesRegex(ValueError,'identity'):blocks.submit(self.db,'w2',second['id'],1,[r2],deferred=True,protocol=2)
  blocks.submit(self.db,'w2',second['id'],1,[r2],deferred=True,protocol=3)
  self.drain();self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],2)
 def test_admission_progress_row_lock_cannot_block_existing_lease_renewal(self):
  import psycopg,time
  b,_,_=self.accept()
  with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True,options='-c search_path='+self.schema) as other:
   other.execute('BEGIN');other.execute('SELECT id FROM get_blocks WHERE id=%s FOR UPDATE',(b['id'],))
   try:
    self.db.execute("SET statement_timeout='500ms'")
    start=time.monotonic();answer=blocks.heartbeat(self.db,'w1',[{'id':b['id'],'generation':1}],{})
    self.assertLess(time.monotonic()-start,.5);self.assertEqual(len(answer),1)
   finally:other.execute('ROLLBACK');self.db.execute('SET statement_timeout=0')
 def test_disabling_feature_keeps_existing_receipt_replays_durable(self):
  b,rs,_=self.accept(lambda t:self.result(t,'timeout'))
  self.db.execute('UPDATE get_pipeline_config SET enabled=false')
  answer=blocks.submit(self.db,'w1',b['id'],1,rs,deferred=False)
  self.assertEqual(answer['ack_stage'],'durable');self.assertEqual(self.db.execute('SELECT count(*) FROM get_pipeline_inbox').fetchone()[0],2)
  self.assertTrue(all(r[0]=='ready' for r in self.db.execute('SELECT state FROM get_tasks').fetchall()))
 def test_canary_mode_is_explicit(self):
  self.db.execute('UPDATE get_pipeline_config SET enabled=true,worker_ids=%s::jsonb',(json.dumps(['w1']),))
  self.assertTrue(pipeline.enabled(self.db,'w1'));self.assertFalse(pipeline.enabled(self.db,'w2'))


 def test_database_errors_never_increment_poison_failures(self):
  import psycopg
  self.accept()
  for error in [psycopg.OperationalError,psycopg.errors.QueryCanceled,psycopg.errors.DeadlockDetected,psycopg.errors.LockNotAvailable]:
   with patch('get_control.projection.materialize',side_effect=error('fixture infrastructure failure')):
    with self.assertRaises(error):projection.step(self.db,0,1)
   self.assertEqual(self.db.execute("SELECT count(*) FROM get_pipeline_inbox WHERE failures<>0 OR state<>'ready'").fetchone()[0],0)
  self.drain();self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],2)

 def test_backend_termination_reconnect_preserves_durable_events(self):
  import psycopg
  self.accept()
  # Kill only our disposable-schema client, never the cluster or another service.
  victim=psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True,options='-c search_path='+self.schema)
  try:
   self.assertTrue(self.db.execute('SELECT pg_terminate_backend(%s)',(victim.info.backend_pid,)).fetchone()[0])
   with self.assertRaises(psycopg.OperationalError):projection.step(victim,0,1)
  finally:victim.close()
  self.drain();self.drain()
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits').fetchone()[0],2)

 def test_lock_timeout_retains_events_for_retry(self):
  import psycopg
  from get_control.service_health import configure
  self.accept();configure(self.db);self.db.execute("SET lock_timeout='100ms'")
  with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True,options='-c search_path='+self.schema) as other:
   other.execute('BEGIN');other.execute('LOCK TABLE get_tasks IN ACCESS EXCLUSIVE MODE')
   with self.assertRaises(psycopg.errors.LockNotAvailable):projection.step(self.db,0,1)
   other.execute('ROLLBACK')
  self.assertEqual(self.db.execute('SELECT max(failures) FROM get_pipeline_inbox').fetchone()[0],0)
  self.drain();self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],2)

if __name__=='__main__':unittest.main()
