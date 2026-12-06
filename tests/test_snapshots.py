import asyncio
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4
from get_control import snapshots,store
from get_control.ingest import Storage

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires server validation database')
class SnapshotTests(unittest.TestCase):
 def setUp(self):
  import psycopg
  self.db=psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True);self.schema='snapshot_test_'+uuid4().hex
  self.db.execute('CREATE SCHEMA '+self.schema);self.db.execute('SET search_path TO '+self.schema);self.db.execute(Path('get_control/schema.sql').read_text());self.db.execute(snapshots.SCHEMA)
  self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name);self.dataset=uuid4()
  self.db.execute("INSERT INTO get_datasets(id,name,source_type,state) VALUES (%s,'S3 restored fixture','s3','ready')",(self.dataset,))
  for host in ['a.org','b.org','c.org','d.org','e.org']:
   domain=self.db.execute('INSERT INTO get_domains(host) VALUES (%s) RETURNING id',(host,)).fetchone()[0];self.db.execute('INSERT INTO get_dataset_domains(dataset_id,domain_id) VALUES (%s,%s)',(self.dataset,domain))
  self.run=store.create_run(self.db,'snapshot fixture',[self.dataset])
  rows=self.db.execute('SELECT domain_id FROM get_dataset_domains ORDER BY id').fetchall()
  for index,(domain,) in enumerate(rows):
   task=self.db.execute("INSERT INTO get_tasks(run_id,dataset_id,domain_id,state) VALUES (%s,%s,%s,'done') RETURNING id",(self.run,self.dataset,domain)).fetchone()[0]
   cms={'name':'wordpress','verdict':'verified' if index<3 else 'probable','evidence':['WordPress generator metadata']}
   final=['https://x.org/','http://x.org/','https://y.org/','https://probable.org/','https://other.org/'][index]
   self.db.execute("INSERT INTO get_results(task_id,attempt_id,generation,outcome,status_code,final_url,cms,observed_at) VALUES (%s,%s,1,'http_response',200,%s,%s::jsonb,now())",(task,uuid4(),final,json.dumps(cms)))
 def tearDown(self):self.db.execute('DROP SCHEMA '+self.schema+' CASCADE');self.db.close();self.temp.cleanup()
 def test_exact_unique_scoped_snapshot_and_idempotency(self):
  job=snapshots.create(self.db,self.run,self.dataset,2);self.assertEqual(snapshots.create(self.db,self.run,self.dataset,2),job)
  snapshots.finish(self.db,job,self.root,Storage('local'));path=self.root/(job+'.txt.gz')
  self.assertEqual(gzip.decompress(path.read_bytes()).decode(),'x.org\ny.org\n')
  row=self.db.execute('SELECT state,domains,metadata FROM get_snapshots').fetchone();self.assertEqual(row[:2],('ready',2));self.assertEqual(row[2]['sha256'],hashlib.sha256(path.read_bytes()).hexdigest())
  snapshots.finish(self.db,job,self.root,Storage('local'));self.assertEqual(len(list(self.root.glob('*.txt.gz'))),1)
 def test_insufficient_and_invalid_target_publish_no_partial(self):
  for target in [0,True,'2',10000001]:
   with self.assertRaises(ValueError):snapshots.create(self.db,self.run,self.dataset,target)
  with self.assertRaises(ValueError):snapshots.create(self.db,self.run,uuid4(),1)
  job=snapshots.create(self.db,self.run,self.dataset,3);snapshots.finish(self.db,job,self.root,Storage('local'))
  self.assertEqual(self.db.execute('SELECT state,domains FROM get_snapshots').fetchone(),('failed',2));self.assertEqual(list(self.root.iterdir()),[])
 def test_cloud_failure_keeps_verified_local_download(self):
  class FailedStorage:
   def put(self,path):raise OSError('private details must not leak')
  job=snapshots.create(self.db,self.run,self.dataset,1);snapshots.finish(self.db,job,self.root,FailedStorage())
  row=self.db.execute('SELECT state,metadata FROM get_snapshots').fetchone();self.assertEqual(row[0],'ready');self.assertEqual(row[1]['storage_state'],'backup_failed');self.assertNotIn('private details',str(row))
 def test_authenticated_api_download_and_startup_recovery(self):
  from aiohttp.test_utils import TestClient,TestServer
  from psycopg_pool import ConnectionPool
  from get_control.server import application
  job=snapshots.create(self.db,self.run,self.dataset,1)
  self.db.execute("UPDATE get_snapshots SET state='running' WHERE id=%s",(job,))
  async def exercise():
   pool=ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=5,kwargs={'autocommit':True,'options':'-c search_path='+self.schema})
   try:
    async with TestClient(TestServer(application(pool,self.root,'test-admin-'+'x'*40,Storage('local')))) as http:
     headers={'Authorization':'Bearer test-admin-'+'x'*40}
     response=await http.get('/api/v2/results/snapshots');self.assertEqual(response.status,401)
     response=await http.get('/api/v2/results/snapshot-sources',headers=headers);self.assertEqual(len((await response.json())['items']),1)
     async with asyncio.timeout(10):
      while True:
       response=await http.get('/api/v2/results/snapshots',headers=headers);items=(await response.json())['items']
       if items[0]['state']=='ready':break
       await asyncio.sleep(.05)
     url='/api/v2/results/snapshots/'+job+'/download'
     response=await http.get(url,headers=headers);raw=await response.read();self.assertEqual(gzip.decompress(raw),b'x.org\n');self.assertIn('attachment',response.headers['Content-Disposition'])
     response=await http.get(url);self.assertEqual(response.status,401)
     response=await http.post('/api/v2/results/snapshots',json={'run_id':self.run,'dataset_id':str(self.dataset),'target':0},headers=headers);self.assertEqual(response.status,400)
   finally:pool.close()
  asyncio.run(exercise())
