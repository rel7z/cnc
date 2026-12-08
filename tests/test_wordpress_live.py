import os
import unittest
from uuid import uuid4
from get_control import store,wordpress_live as live
import test_get_v2 as base

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class LiveWordPressTests(unittest.TestCase):
 setUp=base.GetIntegrationTests.setUp
 tearDown=base.GetIntegrationTests.tearDown
 dataset=base.GetIntegrationTests.dataset
 task=base.GetIntegrationTests.task
 result=base.GetIntegrationTests.result
 def test_successful_strong_evidence_and_alias_dedup(self):
  dataset=self.dataset('targets',['example.org','www.example.org','bad.org','weak.org','redirect.org'])
  run=store.create_run(self.db,'strict',[dataset]);store.produce(self.db);store.register_worker(self.db,'worker')
  targets=store.claim(self.db,'worker',20);results=[]
  for t in targets:
   r=self.result(t);r['final_url']='https://'+t['host']+'/'
   if t['host']=='www.example.org':r['final_url']='http://example.org/'
   if t['host']=='bad.org':r['status_code']=404
   if t['host']=='weak.org':r['cms']['evidence']=['wp-content resource']
   if t['host']=='redirect.org':r['final_url']='https://other.org/'
   results.append(r)
  store.submit(self.db,'worker',results);store.submit(self.db,'worker',results)
  self.assertEqual(self.db.execute('SELECT host FROM get_wordpress_live').fetchall(),[('example.org',)])
  self.assertEqual(self.db.execute('SELECT unique_hosts FROM get_wordpress_live_progress').fetchone()[0],1)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_wordpress_live').fetchone()[0],1)
 def test_errors_stale_receipts_and_nonwordpress_are_excluded(self):
  for outcome,status,verdict,evidence in [('http_response',500,'verified',['WordPress generator metadata']),('timeout',200,'verified',['WordPress generator metadata']),('http_response',200,'probable',['wp-content resource']),('http_response',200,'no_evidence',[])]:
   dataset=self.dataset(str(uuid4()),['case'+uuid4().hex+'.org']);run=store.create_run(self.db,'strict',[dataset]);store.produce(self.db)
   if not self.db.execute("SELECT 1 FROM get_workers WHERE id='worker'").fetchone():store.register_worker(self.db,'worker')
   task=store.claim(self.db,'worker',1)[0];r=self.result(task,outcome);r['final_url']='https://'+task['host']+'/';r['status_code']=status;r['cms'].update(verdict=verdict,evidence=evidence)
   store.submit(self.db,'worker',[r])
  self.assertEqual(self.db.execute('SELECT unique_hosts FROM get_wordpress_live_progress').fetchone()[0],0)
 def test_backfill_is_bounded_resumable_and_counter_safe(self):
  _,task=self.task();r=self.result(task);store.submit(self.db,'worker',[r])
  self.db.execute('TRUNCATE get_wordpress_live');self.db.execute('UPDATE get_wordpress_live_progress SET unique_hosts=0')
  self.assertTrue(live.backfill_step(self.db,1));self.assertFalse(live.backfill_step(self.db,1));self.assertFalse(live.backfill_step(self.db,1))
  self.assertEqual(self.db.execute('SELECT unique_hosts,backfill_complete FROM get_wordpress_live_progress').fetchone(),(1,True))
 def test_stale_generation_does_not_add_host(self):
  _,task=self.task();r=self.result(task);r['generation']-=1;store.submit(self.db,'worker',[r])
  self.assertEqual(self.db.execute('SELECT unique_hosts FROM get_wordpress_live_progress').fetchone()[0],0)
 def test_live_export_query_outputs_one_canonical_host_per_line(self):
  _,task=self.task();store.submit(self.db,'worker',[self.result(task)])
  import subprocess,sys
  environment=dict(os.environ,GET_DATABASE_URL=os.environ['GET_TEST_DSN']+' options=\'-c search_path='+self.schema+'\'')
  p=subprocess.run([sys.executable,'-m','get_control.wordpress_export','--emit','--live'],capture_output=True,env=environment,text=True,check=True)
  self.assertEqual(p.stdout,'https://example.org/\n')
