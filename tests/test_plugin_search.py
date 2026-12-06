import asyncio
from copy import deepcopy
import json
import os
import unittest
from uuid import uuid4
from get_control import store,blocks,plugins,plugin_search as search
import test_get_v2 as base
from test_plugins import scan,official

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class PluginSearchTests(unittest.TestCase):
 setUp=base.GetIntegrationTests.setUp
 tearDown=base.GetIntegrationTests.tearDown
 dataset=base.GetIntegrationTests.dataset
 task=base.GetIntegrationTests.task
 result=base.GetIntegrationTests.result
 def ready(self,hosts=('example.org',)):
  plugins.sync(self.db,5,official)
  with self.db.transaction():search.add_hosts(self.db,hosts)
  self.db.execute("UPDATE get_wordpress_dataset_sync SET phase='ready' WHERE id=1")
 def test_backfill_resume_normalize_and_dedup(self):
  _,task=self.task();r=self.result(task);store.submit(self.db,'worker',[r])
  self.db.execute("INSERT INTO get_wordpress_origins(origin) VALUES ('http://www.example.org/'),('https://EXAMPLE.org/'),('https://other.org/'),('https://127.0.0.1/') ON CONFLICT DO NOTHING")
  self.assertTrue(search.backfill_step(self.db,1))
  cursor=self.db.execute('SELECT result_cursor FROM get_wordpress_dataset_sync').fetchone()[0]
  self.assertGreater(cursor,0)
  for _ in range(20):
   if not search.backfill_step(self.db,1):break
  self.assertEqual(self.db.execute('SELECT phase FROM get_wordpress_dataset_sync').fetchone()[0],'ready')
  search.drain(self.db)
  hosts=self.db.execute('SELECT d.host FROM get_dataset_domains m JOIN get_domains d ON d.id=m.domain_id WHERE m.dataset_id=%s ORDER BY host',(search.DATASET,)).fetchall()
  self.assertEqual(hosts,[('example.org',),('other.org',)])
  self.assertEqual(self.db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(search.DATASET,)).fetchone()[0],2)
 def test_live_queue_fence_replay_and_no_requeue_known_domain(self):
  _,task=self.task();r=self.result(task);stale=deepcopy(r);stale['attempt_id']=str(uuid4());stale['generation']-=1
  store.submit(self.db,'worker',[stale]);self.assertEqual(search.drain(self.db),0)
  store.submit(self.db,'worker',[r]);self.assertEqual(search.drain(self.db),1)
  store.submit(self.db,'worker',[r]);self.assertEqual(search.drain(self.db),0)
  other=store.create_run(self.db,'repeat',[self.db.execute('SELECT dataset_id FROM get_tasks LIMIT 1').fetchone()[0]])
  store.produce(self.db);task2=store.claim(self.db,'worker',1)[0];store.submit(self.db,'worker',[self.result(task2)])
  self.assertEqual(search.drain(self.db),0)
 def test_run_selection_validation_and_frozen_membership(self):
  self.ready();ident=store.create_run(self.db,'plugin search',[search.DATASET],plugin_slugs=['plugin-2','plugin-1','plugin-1'])
  policy=self.db.execute('SELECT policy FROM get_runs WHERE id=%s',(ident,)).fetchone()[0]
  self.assertEqual(policy['plugin_slugs'],['plugin-1','plugin-2']);self.assertEqual(policy['snapshot_domains'],1)
  with self.db.transaction():search.add_hosts(self.db,['later.org'])
  store.produce(self.db)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks WHERE run_id=%s',(ident,)).fetchone()[0],1)
  for slugs in [[],['unknown'],[None],['plugin-1']*1001]:
   with self.assertRaises(ValueError):store.create_run(self.db,'bad',[search.DATASET],plugin_slugs=slugs)
  with self.assertRaises(ValueError):store.create_run(self.db,'bad',[search.DATASET],ranges={str(search.DATASET):{'after':0,'through':1}},plugin_slugs=['plugin-1'])
  with self.assertRaises(ValueError):store.create_run(self.db,'bad',[self.dataset('raw',['other.org'])],plugin_slugs=['plugin-1'])
  self.db.execute("UPDATE get_wordpress_dataset_sync SET phase='results'")
  with self.assertRaises(ValueError):store.create_run(self.db,'bad',[search.DATASET],plugin_slugs=['plugin-1'])
 def search_task(self):
  self.ready();run=store.create_run(self.db,'search',[search.DATASET],plugin_slugs=['plugin-1','plugin-2']);store.produce(self.db)
  if not self.db.execute("SELECT 1 FROM get_workers WHERE id='worker'").fetchone():store.register_worker(self.db,'worker')
  return run,store.claim(self.db,'worker',1)[0]
 def test_any_match_run_isolation_and_idempotent_counts(self):
  old,task=self.task();r=self.result(task);r['plugin_scan']=scan('plugin-1');store.submit(self.db,'worker',[r])
  run,task=self.search_task()
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_plugin_search_results').fetchone()[0],0)
  r=self.result(task);r['plugin_scan']=scan('plugin-2');store.submit(self.db,'worker',[r]);store.submit(self.db,'worker',[r])
  self.assertEqual(self.db.execute('SELECT state,matches FROM get_plugin_search_results WHERE run_id=%s',(run,)).fetchone(),('detected',r['plugin_scan']['plugins']))
  self.assertEqual(self.db.execute('SELECT completed,detected FROM get_plugin_search_progress WHERE run_id=%s',(run,)).fetchone(),(1,1))
  self.assertEqual(self.db.execute('SELECT slug,domains FROM get_plugin_search_counts').fetchall(),[('plugin-2',1)])
 def test_coverage_and_failed_fetch_classification(self):
  for kind,expected in [('complete','not_detected'),('partial','inconclusive'),('unsupported','inconclusive'),('missing','inconclusive'),('cross_host','inconclusive'),('timeout','inconclusive'),('truncated','inconclusive')]:
   with self.subTest(kind=kind):
    run,task=self.search_task();r=self.result(task);r['plugin_scan']=scan('plugin-3')
    if kind in ('partial','complete'):r['plugin_scan']['state']=kind
    elif kind=='missing':del r['plugin_scan']
    elif kind=='timeout':r['outcome']='timeout';self.db.execute('UPDATE get_tasks SET attempts=3 WHERE id=%s',(task['id'],))
    elif kind=='truncated':r['body_truncated']=True
    else:r['plugin_scan']['state']=kind;r['plugin_scan']['plugins']=[]
    store.submit(self.db,'worker',[r])
    self.assertEqual(self.db.execute('SELECT state FROM get_plugin_search_results WHERE run_id=%s',(run,)).fetchone()[0],expected)
 def test_retry_not_terminal_and_partial_positive_counts(self):
  run,task=self.search_task();r=self.result(task,'timeout');store.submit(self.db,'worker',[r])
  self.assertEqual(self.db.execute('SELECT completed FROM get_plugin_search_progress WHERE run_id=%s',(run,)).fetchone()[0],0)
  self.db.execute('UPDATE get_tasks SET due_at=now() WHERE id=%s',(task['id'],));task=store.claim(self.db,'worker',1)[0]
  r=self.result(task);r['plugin_scan']=scan('plugin-1');r['plugin_scan']['state']='partial';store.submit(self.db,'worker',[r])
  self.assertEqual(self.db.execute('SELECT state FROM get_plugin_search_results WHERE run_id=%s',(run,)).fetchone()[0],'detected')
 def test_block_runs_keep_selection_and_snapshot(self):
  self.ready();run=blocks.create_run(self.db,'blocks',[search.DATASET],plugin_slugs=['plugin-1'])
  self.assertEqual(self.db.execute('SELECT policy FROM get_runs WHERE id=%s',(run,)).fetchone()[0]['plugin_slugs'],['plugin-1'])
 def test_api_search_results_download_auth_and_selection(self):
  from aiohttp.test_utils import TestClient,TestServer
  from psycopg_pool import ConnectionPool
  from get_control.server import application
  from get_control.ingest import Storage
  run,task=self.search_task();r=self.result(task);r['plugin_scan']=scan('plugin-1');store.submit(self.db,'worker',[r])
  async def exercise():
   pool=ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=5,kwargs={'autocommit':True,'options':'-c search_path='+self.schema})
   try:
    async with TestClient(TestServer(application(pool,self.root,'test-admin-'+'x'*40,Storage('local')))) as http:
     headers={'Authorization':'Bearer test-admin-'+'x'*40}
     for path in ['dataset','choices','searches',f'searches/{run}',f'searches/{run}/results',f'searches/{run}/download']:
      response=await http.get('/api/v2/plugins/'+path);self.assertEqual(response.status,401)
     response=await http.get('/api/v2/plugins/dataset',headers=headers);self.assertEqual((await response.json())['unique_domains'],1)
     response=await http.get('/api/v2/plugins/choices?search=Plugin+1',headers=headers);self.assertEqual((await response.json())['items'],[{'slug':'plugin-1','name':'Plugin 1'}])
     response=await http.get('/api/v2/plugins/searches',headers=headers);self.assertEqual((await response.json())['items'][0]['id'],run)
     response=await http.get(f'/api/v2/plugins/searches/{run}',headers=headers);self.assertEqual((await response.json())['detected'],1)
     response=await http.get(f'/api/v2/plugins/searches/{run}/results?slug=plugin-1',headers=headers);self.assertEqual((await response.json())['items'][0]['host'],'example.org')
     response=await http.get(f'/api/v2/plugins/searches/{run}/results?slug=plugin-2',headers=headers);self.assertEqual((await response.json())['items'],[])
     response=await http.get(f'/api/v2/plugins/searches/{run}/download',headers=headers);self.assertEqual(await response.text(),'example.org\n')
     response=await http.get(f'/api/v2/plugins/searches/{run}/results?state=bad',headers=headers);self.assertEqual(response.status,400)
     response=await http.get(f'/api/v2/plugins/searches/{uuid4()}',headers=headers);self.assertEqual(response.status,404)
     response=await http.post('/api/v2/runs',headers=headers,json={'name':'via UI','datasets':[str(search.DATASET)],'plugin_slugs':['plugin-2'],'dispatch':'tasks'});self.assertEqual(response.status,201,await response.text())
   finally:pool.close()
  asyncio.run(exercise())
 def test_actual_block_results_match_and_ignore_replay(self):
  self.ready();store.register_worker(self.db,'worker');run=blocks.create_run(self.db,'block search',[search.DATASET],plugin_slugs=['plugin-1'])
  block=blocks.claim(self.db,'worker');target=block['targets'][0]
  r=self.result({'id':target['id'],'generation':block['generation']});r['attempt']=target['attempt'];r['plugin_scan']=scan('plugin-1')
  blocks.submit(self.db,'worker',block['id'],block['generation'],[r]);blocks.submit(self.db,'worker',block['id'],block['generation'],[r])
  self.assertEqual(self.db.execute('SELECT completed,detected FROM get_plugin_search_progress WHERE run_id=%s',(run,)).fetchone(),(1,1))
 def test_cross_host_response_and_stale_receipt_never_match(self):
  run,task=self.search_task();r=self.result(task);r['plugin_scan']=scan('plugin-1');r['generation']-=1
  store.submit(self.db,'worker',[r]);self.assertEqual(self.db.execute('SELECT count(*) FROM get_plugin_search_results').fetchone()[0],0)
  r=self.result(task);r['plugin_scan']=scan('plugin-1');r['final_url']='https://unrelated.org/'
  store.submit(self.db,'worker',[r]);self.assertEqual(self.db.execute('SELECT state,matches FROM get_plugin_search_results WHERE run_id=%s',(run,)).fetchone(),('inconclusive',[]))
 def test_snapshot_waits_for_membership_transaction(self):
  import threading
  import psycopg
  self.ready();locked=threading.Event();release=threading.Event();started=threading.Event();done=threading.Event();errors=[];runs=[]
  def connect():
   db=psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True);db.execute('SET search_path TO '+self.schema);return db
  def writer():
   try:
    with connect() as db,db.transaction():
     search.add_hosts(db,['pending.org']);locked.set()
     if not release.wait(5):raise RuntimeError('Test writer timed out')
   except Exception as e:errors.append(e);locked.set()
  def creator():
   try:
    with connect() as db:
     started.set();runs.append(store.create_run(db,'snapshot',[search.DATASET],plugin_slugs=['plugin-1']))
   except Exception as e:errors.append(e)
   finally:done.set()
  a=threading.Thread(target=writer);b=threading.Thread(target=creator);a.start()
  try:
   self.assertTrue(locked.wait(5));b.start();self.assertTrue(started.wait(5));self.assertFalse(done.wait(.15))
  finally:release.set();a.join(5);b.join(5)
  self.assertEqual(errors,[]);self.assertTrue(done.is_set())
  self.assertEqual(self.db.execute('SELECT policy FROM get_runs WHERE id=%s',(runs[0],)).fetchone()[0]['snapshot_domains'],2)
  with self.db.transaction():search.add_hosts(self.db,['future.org'])
  store.produce(self.db);self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks WHERE run_id=%s',(runs[0],)).fetchone()[0],2)
 def test_catalog_limit_result_pagination_and_unique_download(self):
  from aiohttp.test_utils import TestClient,TestServer
  from psycopg_pool import ConnectionPool
  from get_control.server import application
  from get_control.ingest import Storage
  hosts=[f'site{i}.example.org' for i in range(60)];self.ready(hosts);plugins.sync(self.db,1001,official)
  selected=['plugin-'+str(i) for i in range(1,1001)]
  run=store.create_run(self.db,'large selection',[search.DATASET],plugin_slugs=selected)
  self.assertEqual(len(self.db.execute('SELECT policy FROM get_runs WHERE id=%s',(run,)).fetchone()[0]['plugin_slugs']),1000)
  store.produce(self.db);store.register_worker(self.db,'worker');tasks=store.claim(self.db,'worker',100)
  results=[]
  for task in tasks:
   r=self.result(task);r['final_url']='https://'+task['host']+'/'
   r['plugin_scan']=scan('plugin-1');r['plugin_scan']['plugins']+=scan('plugin-2')['plugins'];results.append(r)
  store.submit(self.db,'worker',results)
  async def exercise():
   pool=ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=5,kwargs={'autocommit':True,'options':'-c search_path='+self.schema})
   try:
    async with TestClient(TestServer(application(pool,self.root,'test-admin-'+'x'*40,Storage('local')))) as http:
     h={'Authorization':'Bearer test-admin-'+'x'*40}
     response=await http.get('/api/v2/plugins/choices',headers=h);data=await response.json();self.assertEqual(len(data['items']),1000);self.assertTrue(data['has_more'])
     response=await http.get(f'/api/v2/plugins/searches/{run}/results',headers=h);first=await response.json();self.assertEqual(len(first['items']),50);self.assertIsNotNone(first['next'])
     response=await http.get(f'/api/v2/plugins/searches/{run}/results?after='+str(first['next']),headers=h);second=await response.json();self.assertEqual(len(second['items']),10);self.assertIsNone(second['next'])
     self.assertEqual(len({r['domain_id'] for r in first['items']+second['items']}),60)
     response=await http.get(f'/api/v2/plugins/searches/{run}/download?slug=plugin-2',headers=h);export=(await response.text()).splitlines();self.assertEqual(set(export),set(hosts));self.assertEqual(len(export),60)
     response=await http.get(f'/api/v2/plugins/searches/{run}',headers=h);data=await response.json();self.assertEqual(data['completed'],60);self.assertEqual(data['detected'],60)
   finally:pool.close()
  asyncio.run(exercise())
