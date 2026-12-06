import asyncio
from copy import deepcopy
import json
import os
import unittest
from uuid import uuid4
from get_control import plugins,store
import test_get_v2 as base


def scan(slug='elementor',hint='3.2.1'):
 return {'version':'wp-plugins-homepage-v1','mode':'homepage_assets','state':'complete','plugins':[{'slug':slug,'asset_paths':['/wp-content/plugins/'+slug+'/assets/a.js'],'version_hints':[hint]}]}


def official(page):
 return {'plugins':[{'slug':'plugin-'+str(i),'name':'Plugin '+str(i),'version':'1.2','active_installs':1000,'downloaded':5000,'rating':95} for i in range((page-1)*100+1,page*100+1)]}

class CatalogParsingTests(unittest.TestCase):
 def test_official_pagination_exact_1000_and_unique(self):
  pages=[]
  def fetch(page):pages.append(page);return official(page)
  rows=plugins.collect(1000,fetch);self.assertEqual(len(rows),1000);self.assertEqual(pages,list(range(1,11)));self.assertEqual(rows[-1][2],1000)
 def test_untrusted_observation_shape_and_query_rejected(self):
  plugins.validate(scan())
  for mutation in ['duplicate','query','slug','version','cross_host','too_many']:
   value=scan()
   if mutation=='duplicate':value['plugins']*=2
   if mutation=='query':value['plugins'][0]['asset_paths'][0]+='?token=private'
   if mutation=='slug':value['plugins'][0]['slug']='../escape'
   if mutation=='version':value['version']='unknown-version'
   if mutation=='cross_host':value['state']='cross_host'
   if mutation=='too_many':value['plugins']*=33
   with self.assertRaises(ValueError,msg=mutation):plugins.validate(value)

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class PluginIntegrationTests(unittest.TestCase):
 setUp=base.GetIntegrationTests.setUp
 tearDown=base.GetIntegrationTests.tearDown
 dataset=base.GetIntegrationTests.dataset
 task=base.GetIntegrationTests.task
 result=base.GetIntegrationTests.result
 def test_catalog_refresh_atomic_and_old_metadata_retained(self):
  plugins.sync(self.db,3,official)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_plugin_catalog WHERE popular_rank IS NOT NULL').fetchone()[0],3)
  def failed(page):raise ValueError('upstream failed')
  with self.assertRaises(ValueError):plugins.sync(self.db,4,failed)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_plugin_catalog WHERE popular_rank IS NOT NULL').fetchone()[0],3)
  plugins.sync(self.db,2,official)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_plugin_catalog').fetchone()[0],3)
  self.assertEqual(self.db.execute("SELECT state,processed FROM get_plugin_sync").fetchone(),('ready',2))
 def test_scan_persisted_and_unique_pair_counter_replay_safe(self):
  run,task=self.task();result=self.result(task);result['plugin_scan']=scan()
  store.submit(self.db,'worker',[result]);store.submit(self.db,'worker',[result])
  self.assertEqual(self.db.execute("SELECT plugin_scan->>'mode' FROM get_results").fetchone()[0],'homepage_assets')
  self.assertEqual(self.db.execute('SELECT slug,sites_observed FROM get_plugin_counts').fetchone(),('elementor',1))
  self.assertEqual(self.db.execute('SELECT version_hints FROM get_site_plugins').fetchone()[0],['3.2.1'])
 def test_same_domain_in_two_runs_counts_once_and_refreshes_hints(self):
  run,task=self.task();dataset=self.db.execute('SELECT dataset_id FROM get_tasks WHERE id=%s',(task['id'],)).fetchone()[0]
  run2=store.create_run(self.db,'second run',[dataset]);store.produce(self.db);task2=store.claim(self.db,'worker',1)[0]
  first=self.result(task);first['plugin_scan']=scan()
  second=self.result(task2);second['plugin_scan']=scan(hint='3.3.0')
  store.submit(self.db,'worker',[first,second])
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_site_plugins').fetchone()[0],1)
  self.assertEqual(self.db.execute('SELECT sites_observed FROM get_plugin_counts').fetchone()[0],1)
  self.assertEqual(self.db.execute('SELECT version_hints FROM get_site_plugins').fetchone()[0],['3.3.0'])
 def test_cross_host_and_stale_results_do_not_create_observations(self):
  _,task=self.task();result=self.result(task);result['plugin_scan']=scan();result['generation']-=1
  store.submit(self.db,'worker',[result]);self.assertEqual(self.db.execute('SELECT count(*) FROM get_site_plugins').fetchone()[0],0)
  result=self.result(task);result['plugin_scan']=scan();result['final_url']='https://other.org/'
  store.submit(self.db,'worker',[result]);self.assertEqual(self.db.execute('SELECT count(*) FROM get_site_plugins').fetchone()[0],0)
 def test_api_auth_catalog_search_and_site_filters(self):
  from aiohttp.test_utils import TestClient,TestServer
  from psycopg_pool import ConnectionPool
  from get_control.server import application
  from get_control.ingest import Storage
  plugins.sync(self.db,5,official);_,task=self.task();result=self.result(task);result['plugin_scan']=scan('plugin-1');store.submit(self.db,'worker',[result])
  async def exercise():
   pool=ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=5,kwargs={'autocommit':True,'options':'-c search_path='+self.schema})
   try:
    async with TestClient(TestServer(application(pool,self.root,'test-admin-'+'x'*40,Storage('local')))) as http:
     headers={'Authorization':'Bearer test-admin-'+'x'*40}
     r=await http.get('/api/v2/plugins/status');self.assertEqual(r.status,401)
     r=await http.get('/api/v2/plugins/status',headers=headers);self.assertEqual((await r.json())['catalog_count'],5)
     r=await http.get('/api/v2/plugins/catalog?search=plugin-1',headers=headers);self.assertEqual((await r.json())['items'][0]['sites_observed'],1)
     r=await http.get('/api/v2/plugins/observations?slug=plugin-1&host=example',headers=headers);self.assertEqual(len((await r.json())['items']),1)
     r=await http.post('/api/v2/plugins/refresh',json={'limit':0},headers=headers);self.assertEqual(r.status,400)
   finally:pool.close()
  asyncio.run(exercise())
 def test_concurrent_first_observations_keep_latest_metadata_and_one_count(self):
  import psycopg
  from concurrent.futures import ThreadPoolExecutor
  from datetime import datetime,timedelta,timezone
  _,task=self.task();dataset=self.db.execute('SELECT dataset_id FROM get_tasks WHERE id=%s',(task['id'],)).fetchone()[0]
  store.create_run(self.db,'concurrent second',[dataset]);store.produce(self.db);task2=store.claim(self.db,'worker',1)[0]
  first=self.result(task);first['plugin_scan']=scan(hint='3.2.1');first['observed_at']=datetime.now(timezone.utc).isoformat()
  second=self.result(task2);second['plugin_scan']=scan(hint='3.3.0');second['observed_at']=(datetime.now(timezone.utc)+timedelta(seconds=1)).isoformat()
  def submit(result):
   with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True,options='-c search_path='+self.schema) as db:return store.submit(db,'worker',[result])
  with ThreadPoolExecutor(max_workers=2) as executor:list(executor.map(submit,[first,second]))
  self.assertEqual(self.db.execute('SELECT sites_observed FROM get_plugin_counts').fetchone()[0],1)
  self.assertEqual(self.db.execute('SELECT version_hints FROM get_site_plugins').fetchone()[0],['3.3.0'])
