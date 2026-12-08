import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from get_control import collection,campaign,store,collection_worker
import test_get_v2 as base

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated PostgreSQL')
class CollectionTests(unittest.TestCase):
 def setUp(self):
  base.GetIntegrationTests.setUp(self)
  for owner in ('one','two'):store.register_worker(self.db,owner)
  campaign.configure(self.db,'all',target=100,canary=2,batch=4,collect_before_scan=10)
  self.db.execute('UPDATE get_collection_config SET enabled=true')
  self.sources=[]
  for n in range(2):
   self.sources.append(self.db.execute("INSERT INTO get_wp_campaign_sources(url,kind) VALUES (%s,'parquet') RETURNING id",('https://data.commoncrawl.org/cc-index/table/cc-main/warc/crawl=CC-MAIN-2026-47/subset=warc/part-'+str(n)+'.parquet',)).fetchone()[0])
  collection.enqueue(self.db)
 tearDown=base.GetIntegrationTests.tearDown
 def body(self,job,hosts,cursor=0,eof=False):return {'id':job['id'],'generation':job['generation'],'hosts':hosts,'cursor':cursor,'eof':eof}
 def test_different_sources_shared_corpus_and_atomic_dedup_checkpoint(self):
  one=collection.claim(self.db,'one');two=collection.claim(self.db,'two')
  self.assertNotEqual(one['id'],two['id'])
  collection.submit(self.db,'one',self.body(one,['example.org','www.example.org']))
  collection.submit(self.db,'two',self.body(two,['example.org','other.org']))
  self.assertEqual(self.db.execute('SELECT hosts FROM get_wp_campaign_corpora').fetchone()[0],2)
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
  self.assertEqual(self.db.execute('SELECT cursor FROM get_wp_campaign_sources WHERE id=%s',(self.sources[0],)).fetchone()[0],2)
  with patch('get_control.campaign.merge_corpus',side_effect=RuntimeError('crash')):
   with self.assertRaises(RuntimeError):collection.submit(self.db,'one',self.body(one,['new.org'],2))
  self.assertEqual(self.db.execute('SELECT cursor FROM get_wp_campaign_sources WHERE id=%s',(self.sources[0],)).fetchone()[0],2)
 def test_replay_and_expired_owner_generation_cannot_duplicate_or_advance(self):
  job=collection.claim(self.db,'one');body=self.body(job,['example.org'])
  collection.submit(self.db,'one',body)
  self.assertTrue(collection.submit(self.db,'one',body)['replayed'])
  self.db.execute("UPDATE get_collection_jobs SET expires_at='epoch' WHERE id=%s",(job['id'],))
  reassigned=collection.claim(self.db,'two')
  self.assertEqual(reassigned['id'],job['id']);self.assertEqual(reassigned['cursor'],1)
  self.assertGreater(reassigned['generation'],job['generation'])
  self.assertTrue(collection.submit(self.db,'one',self.body(job,['stale.org'],1))['stale'])
  self.assertFalse(collection.heartbeat(self.db,'one',job['id'],job['generation']))
  self.assertTrue(collection.heartbeat(self.db,'two',job['id'],reassigned['generation']))
 def test_lease_failure_retains_cursor_and_ct_scope_fence(self):
  job=collection.claim(self.db,'one')
  collection.submit(self.db,'one',dict(id=job['id'],generation=job['generation'],error={'http_status':503}))
  self.assertEqual(self.db.execute('SELECT cursor FROM get_wp_campaign_sources WHERE id=%s',(self.sources[0],)).fetchone()[0],0)
  self.db.execute("INSERT INTO get_collection_jobs(kind,seed) VALUES ('crtsh','example.org')")
  ct=collection.claim(self.db,'two');self.assertEqual(ct['kind'],'crtsh')
  with self.assertRaises(ValueError):collection.submit(self.db,'two',self.body(ct,['outside.org']))
  collection.submit(self.db,'two',dict(self.body(ct,['a.example.org']),sha256='a'*64))
  result=collection.RemoteCTClient(self.db).fetch('example.org');self.assertEqual(result[0],['a.example.org'])
 def test_disabled_and_ready_corpus_do_not_release_extra_source(self):
  self.db.execute('UPDATE get_collection_config SET enabled=false');self.assertIsNone(collection.claim(self.db,'one'))
  self.db.execute('UPDATE get_collection_config SET enabled=true')
  campaign.add_batch(self.db,self.sources[0],0,[f'h{i}.org' for i in range(10)],10)
  self.assertIsNone(collection.claim(self.db,'one'))
 def test_authenticated_collection_routes_reject_revoked_or_wrong_owner(self):
  import asyncio
  from aiohttp.test_utils import TestClient,TestServer
  from psycopg_pool import ConnectionPool
  from get_control.server import application
  token=store.register_worker(self.db,'api-worker')
  async def exercise():
   pool=ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=4,kwargs={'autocommit':True,'options':'-c search_path='+self.schema})
   try:
    async with TestClient(TestServer(application(pool,self.root,'x'*40))) as http:
     response=await http.post('/api/v2/agent/collection-claim',json={});self.assertEqual(response.status,401)
     headers={'Authorization':'Bearer '+token}
     response=await http.post('/api/v2/agent/collection-claim',json={},headers=headers);self.assertEqual(response.status,200,await response.text())
     job=(await response.json())['job'];self.assertIsNotNone(job)
     response=await http.post('/api/v2/agent/collection-submit',json=self.body(job,['example.org']),headers=headers);self.assertEqual(response.status,200,await response.text());self.assertTrue((await response.json())['accepted'])
     self.db.execute("UPDATE get_workers SET revoked=true WHERE id='api-worker'")
     response=await http.post('/api/v2/agent/collection-heartbeat',json={'id':job['id'],'generation':job['generation']},headers=headers);self.assertEqual(response.status,401)
   finally:pool.close()
  asyncio.run(exercise())
 def test_controller_reader_does_not_take_remote_owned_source(self):
  self.db.execute("UPDATE get_wp_campaign_sources SET retry_at=now()+interval '1 hour' WHERE kind='vertices'")
  class Never:
   def read(self,*args):raise AssertionError('Remote source was fetched by controller')
  with patch('get_control.campaign.discover'):
   campaign.cc_tick(self.db,Never())
  self.assertEqual(self.db.execute('SELECT sum(cursor) FROM get_wp_campaign_sources').fetchone()[0],0)

class SourceBoundaryTests(unittest.TestCase):
 def test_only_official_index_partitions(self):
  collection_worker.source_url('https://data.commoncrawl.org/cc-index/table/cc-main/warc/crawl=CC-MAIN-2026-47/subset=warc/part-0.parquet')
  for url in ('http://127.0.0.1/a','https://data.commoncrawl.org.evil.test/a','https://data.commoncrawl.org/robots.txt','https://user@data.commoncrawl.org/a'):
   with self.assertRaises(ValueError):collection_worker.source_url(url)
 def test_distinct_sorted_cursor_restarts_without_lost_hosts(self):
  import duckdb,threading
  with tempfile.TemporaryDirectory() as folder:
   path=Path(folder)/'test.parquet'
   db=duckdb.connect();db.execute("COPY (SELECT unnest(['b.org','a.org','b.org','c.org']) AS url_host_name) TO ? (FORMAT PARQUET)",(str(path),));db.close()
   alive=threading.Event();alive.set();seen=[]
   def call(action,body):seen.extend(body['hosts']);return {'accepted':True,'cursor':body['cursor']+len(body['hosts'])}
   with patch('get_control.collection_worker.download',return_value=path):
    collection_worker.parquet({'url':'unused','cursor':1,'limit':2,'id':1,'generation':1},Path(folder),alive,call)
   self.assertEqual(seen,['b.org','c.org'])

if __name__=='__main__':unittest.main()
