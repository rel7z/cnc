import asyncio
from contextlib import closing
from datetime import datetime,timezone
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from uuid import uuid4
from get_control.domain import normalize


class NormalizationTests(unittest.TestCase):
    def test_homepage_domain_only(self):
        self.assertEqual(normalize('https://EXAMPLE.org:443/admin?a=1#b'),'example.org')
        self.assertEqual(normalize('www.example.org'),'www.example.org')
        for bad in ['localhost','127.0.0.1','https://u:p@example.org','http://example.org:81/','bad_host.org','a..org']:
            with self.assertRaises(ValueError,msg=bad):normalize(bad)

    def test_high_throughput_batch_1024_and_capacity_8192_validation(self):
        from get_control import store
        with self.assertRaisesRegex(ValueError, '1..1024'):
            store.submit(None, 'worker', [{}] * 1025)
        with self.assertRaisesRegex(ValueError, 'Invalid capacity'):
            store.claim(None, 'worker', 8193)
        with self.assertRaisesRegex(ValueError, 'Too many leases'):
            store.heartbeat(None, 'worker', [{}] * 16385, {})


@unittest.skipUnless(importlib.util.find_spec('aiohttp'),'Requires aiohttp')
class SnapshotCacheTests(unittest.TestCase):
    def test_concurrent_counters_share_query_and_expire(self):
        from get_control.server import AsyncSnapshot
        async def check():
            cache=AsyncSnapshot(ttl=.01);calls=0;release=asyncio.Event()
            async def load():
                nonlocal calls
                calls+=1;await release.wait();return [{'state':'ready','count':calls}]
            requests=[asyncio.create_task(cache.get(load)) for _ in range(20)]
            await asyncio.sleep(.001);self.assertEqual(calls,1)
            release.set();results=await asyncio.gather(*requests)
            self.assertTrue(all(r==results[0] for r in results))
            await cache.get(load);self.assertEqual(calls,1)
            await asyncio.sleep(.02);await cache.get(load);self.assertEqual(calls,2)
        asyncio.run(check())

    def test_cancelled_client_does_not_cancel_shared_counter(self):
        from get_control.server import AsyncSnapshot
        async def check():
            cache=AsyncSnapshot();release=asyncio.Event();calls=0
            async def load():
                nonlocal calls
                calls+=1;await release.wait();return []
            abandoned=asyncio.create_task(cache.get(load));remaining=asyncio.create_task(cache.get(load))
            await asyncio.sleep(.001);abandoned.cancel()
            with self.assertRaises(asyncio.CancelledError):await abandoned
            release.set();self.assertEqual(await remaining,[]);self.assertEqual(calls,1)
        asyncio.run(check())

    def test_failed_counter_can_be_retried(self):
        from get_control.server import AsyncSnapshot
        async def check():
            cache=AsyncSnapshot()
            async def fail():raise RuntimeError('temporary')
            with self.assertRaises(RuntimeError):await cache.get(fail)
            async def recover():return [1]
            self.assertEqual(await cache.get(recover),[1])
        asyncio.run(check())


@unittest.skipUnless(os.environ.get('GET_TEST_DSN') and importlib.util.find_spec('psycopg'),'Requires GET_TEST_DSN PostgreSQL')
class GetIntegrationTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.db=psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True)
        self.schema='get_test_'+uuid4().hex
        self.db.execute('CREATE SCHEMA '+self.schema);self.db.execute('SET search_path TO '+self.schema)
        self.db.execute(Path('get_control/schema.sql').read_text())
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
    def tearDown(self):
        self.db.execute('DROP SCHEMA '+self.schema+' CASCADE');self.db.close();self.temp.cleanup()
    def dataset(self,name,values):
        from get_control.ingest import finish_dataset,Storage
        ident=uuid4();path=self.root/(str(ident)+'.txt');path.write_text('\n'.join(values))
        self.db.execute("INSERT INTO get_datasets(id,name,source_type,state,source_config) VALUES (%s,%s,'txt','importing',%s::jsonb)",(ident,name,json.dumps({'local_path':str(path)})))
        finish_dataset(self.db,ident,Storage('local'))
        self.assertEqual(self.db.execute('SELECT state FROM get_datasets WHERE id=%s',(ident,)).fetchone()[0],'ready')
        return ident
    def task(self):
        from get_control import store
        ident=self.dataset('a',['example.org'])
        run=store.create_run(self.db,'run',[ident]);store.produce(self.db)
        store.register_worker(self.db,'worker')
        return run,store.claim(self.db,'worker',1)[0]
    def result(self,task,outcome='http_response'):
        return dict(task_id=task['id'],generation=task['generation'],attempt_id=str(uuid4()),outcome=outcome,status_code=200,
                    cms={'name':'wordpress','verdict':'verified','version':'wordpress-homepage-v1','complete':False,'evidence':['WordPress generator metadata']},final_url='https://example.org/',headers={'Server':'fixture'},timings={'total_ms':1.5},observed_at=datetime.now(timezone.utc).isoformat())
    def test_duplicates_per_dataset_but_not_across_datasets(self):
        from get_control import store
        a=self.dataset('a',['https://example.org/a','example.org','https://other.org/','invalid'])
        b=self.dataset('b',['https://example.org/b'])
        run=store.create_run(self.db,'run',[a,b])
        for _ in range(5):store.produce(self.db)
        self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks').fetchone()[0],3)
        self.assertEqual(self.db.execute('SELECT valid_rows,invalid_rows,unique_domains FROM get_datasets WHERE id=%s',(a,)).fetchone(),(3,1,2))
    def test_result_batch_idempotency_and_fencing(self):
        from get_control import store
        _,task=self.task();result=self.result(task)
        self.assertEqual(store.submit(self.db,'worker',[result]),[result['attempt_id']])
        store.submit(self.db,'worker',[result])
        self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],1)
        altered=dict(result,status_code=500)
        with self.assertRaises(ValueError):store.submit(self.db,'worker',[altered])
        self.assertEqual(self.db.execute('SELECT status_code FROM get_results').fetchone()[0],200)
        self.assertEqual(self.db.execute('SELECT origin FROM get_wordpress_origins').fetchall(),[('https://example.org/',)])
        altered_cms=dict(result,cms=dict(result['cms'],verdict='probable'))
        with self.assertRaises(ValueError):store.submit(self.db,'worker',[altered_cms])
        self.assertEqual(self.db.execute("SELECT cms->>'verdict' FROM get_results").fetchone()[0],'verified')
    def test_committed_counters_ignore_replay_and_transient_attempts(self):
        from get_control import store
        run,task=self.task()
        failed=self.result(task,'dns_temporary')
        store.submit(self.db,'worker',[failed])
        self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits WHERE run_id=%s',(run,)).fetchone()[0],0)
        self.db.execute('UPDATE get_tasks SET due_at=now()')
        current=store.claim(self.db,'worker',1)[0]
        result=self.result(current)
        store.submit(self.db,'worker',[result])
        received=self.db.execute('SELECT received_at FROM get_results').fetchone()[0]
        store.submit(self.db,'worker',[result])
        self.assertEqual(self.db.execute('SELECT received_at FROM get_results').fetchone()[0],received)
        self.assertEqual(self.db.execute('SELECT persisted_terminal,http_responses,wordpress_verified FROM get_run_commits WHERE run_id=%s',(run,)).fetchone(),(1,1,1))
        self.assertEqual(self.db.execute('SELECT sum(persisted_terminal) FROM get_commit_seconds WHERE run_id=%s',(run,)).fetchone()[0],1)

    def test_producer_hysteresis_and_set_based_cursor(self):
        from get_control import store
        dataset=self.dataset('bounded',['host'+str(i)+'.org' for i in range(20)])
        run=store.create_run(self.db,'bounded',[dataset]);budgets={}
        self.assertEqual(store.produce(self.db,3,6,budgets,2),3)
        self.assertEqual(store.produce(self.db,3,6,budgets,2),3)
        self.assertEqual(store.produce(self.db,3,6,budgets,2),0)
        store.register_worker(self.db,'worker')
        tasks=store.claim(self.db,'worker',5)
        store.submit(self.db,'worker',[self.result(task) for task in tasks])
        self.assertEqual(store.produce(self.db,3,6,budgets,2),3)
        self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks').fetchone()[0],9)
        self.assertEqual(self.db.execute("SELECT count(*) FROM get_tasks WHERE state='ready'").fetchone()[0],4)

    def test_run_worker_selection_and_cursor_bounds(self):
        from get_control import store
        dataset=self.dataset('scoped',['a.org','b.org','c.org'])
        store.register_worker(self.db,'other')
        store.register_worker(self.db,'chosen')
        ids=[r[0] for r in self.db.execute('SELECT id FROM get_dataset_domains WHERE dataset_id=%s ORDER BY id',(dataset,))]
        run=store.create_run(self.db,'scoped',[dataset],['chosen'],{str(dataset):{'after':ids[0],'through':ids[-1]}})
        store.produce(self.db)
        self.assertEqual(store.claim(self.db,'other',5),[])
        self.assertEqual(len(store.claim(self.db,'chosen',5)),2)
        self.assertEqual(self.db.execute('SELECT persisted_terminal FROM get_run_commits WHERE run_id=%s',(run,)).fetchone()[0],0)

    def test_nonstandard_http_status_does_not_poison_batch(self):
        from get_control import store
        dataset=self.dataset('nonstandard',['a.org','b.org'])
        run=store.create_run(self.db,'nonstandard',[dataset]);store.produce(self.db)
        store.register_worker(self.db,'worker');tasks=store.claim(self.db,'worker',2)
        results=[self.result(task) for task in tasks];results[0]['status_code']=888
        store.submit(self.db,'worker',results)
        self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],2)
        self.assertEqual(self.db.execute('SELECT persisted_terminal,http_responses FROM get_run_commits WHERE run_id=%s',(run,)).fetchone(),(2,1))

    def test_retries_cannot_starve_fresh_domains(self):
        from get_control import store
        dataset=self.dataset('retry-fairness',['h'+str(i)+'.org' for i in range(30)])
        run=store.create_run(self.db,'fair',[dataset]);store.produce(self.db)
        store.register_worker(self.db,'worker')
        first=store.claim(self.db,'worker',10)
        store.submit(self.db,'worker',[self.result(task,'dns_temporary') for task in first])
        self.db.execute('UPDATE get_tasks SET due_at=now()')
        mixed=store.claim(self.db,'worker',10,1)
        self.assertEqual(sum(t['attempt']==1 for t in mixed),9)
        self.assertEqual(sum(t['attempt']>1 for t in mixed),1)
        self.assertEqual(self.db.execute('SELECT first_claimed FROM get_run_commits WHERE run_id=%s',(run,)).fetchone()[0],19)

    def test_expiry_reclaims_and_rejects_late_result(self):
        from get_control import store
        _,task=self.task()
        self.db.execute("UPDATE get_tasks SET expires_at=now()-interval '1 second'")
        store.maintenance(self.db);new=store.claim(self.db,'worker',1)[0]
        self.assertGreater(new['generation'],task['generation'])
        store.submit(self.db,'worker',[self.result(task)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM get_results').fetchone()[0],0)
        self.assertEqual(self.db.execute('SELECT state FROM get_tasks').fetchone()[0],'leased')
    def test_retry_and_run_pause(self):
        from get_control import store
        run,task=self.task();store.submit(self.db,'worker',[self.result(task,'dns_temporary')])
        self.assertEqual(self.db.execute('SELECT state,due_at>now() FROM get_tasks').fetchone(),('ready',True))
        self.db.execute("UPDATE get_runs SET state='paused'")
        self.db.execute('UPDATE get_tasks SET due_at=now()')
        self.assertEqual(store.claim(self.db,'worker',1),[])
    def test_csv_column_and_resume(self):
        from get_control.ingest import import_file
        ident=uuid4();path=self.root/'list.csv';path.write_text('name,url\na,https://a.org/path\nb,https://b.org/x\n')
        self.db.execute("INSERT INTO get_datasets(id,name,source_type,state) VALUES (%s,'csv','csv','importing')",(ident,))
        import_file(self.db,ident,path,'csv','url');import_file(self.db,ident,path,'csv','url')
        self.assertEqual(self.db.execute('SELECT valid_rows,unique_domains FROM get_datasets WHERE id=%s',(ident,)).fetchone(),(2,2))

    def test_http_upload_start_and_worker_flow(self):
        from aiohttp import FormData,ClientSession
        from aiohttp.test_utils import TestClient,TestServer
        from psycopg_pool import ConnectionPool
        from get_control.server import application
        from get_control.ingest import Storage
        async def exercise():
            key='admin-fixture-'+'x'*40
            pool=ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=6,open=True,kwargs={'autocommit':True,'options':'-c search_path='+self.schema})
            try:
                async with TestClient(TestServer(application(pool,self.root,key,Storage('local')))) as http:
                    denied=await http.get('/api/v2/datasets');self.assertEqual(denied.status,401)
                    headers={'Authorization':'Bearer '+key}
                    form=FormData();form.add_field('file',b'url,name\nhttps://EXAMPLE.org/path?a=1,a\nhttps://EXAMPLE.org/other,b\n',filename='domains.csv',content_type='text/csv')
                    response=await http.post('/api/v2/datasets/upload',data=form,headers=headers)
                    self.assertEqual(response.status,201,await response.text());created=await response.json()
                    self.assertEqual(created['preview']['suggested_column'],'url')
                    response=await http.post('/api/v2/datasets/'+created['id']+'/import',json={'column':'url'},headers=headers)
                    self.assertEqual(response.status,200)
                    async with asyncio.timeout(5):
                        while True:
                            response=await http.get('/api/v2/datasets',headers=headers);data=await response.json()
                            if data['items'][0]['state']=='ready':break
                            if data['items'][0]['state']=='failed':self.fail(str(data))
                            await asyncio.sleep(.05)
                    self.assertEqual(data['items'][0]['unique_domains'],1)
                    self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
                    response=await http.post('/api/v2/runs',json={'name':'test','datasets':[created['id']],'dispatch':'tasks'},headers=headers)
                    self.assertEqual(response.status,201);run=(await response.json())['id']
                    response=await http.post('/api/v2/workers',json={'name':'worker-http'},headers=headers)
                    self.assertEqual(response.status,201);token=(await response.json())['token']
                    agent_headers={'Authorization':'Bearer '+token}
                    response=await http.post('/api/v2/agent/claim',json={'capacity':2},headers=agent_headers)
                    self.assertEqual(response.status,200,await response.text());targets=(await response.json())['targets']
                    self.assertEqual(len(targets),1)
                    result=self.result(targets[0])
                    response=await http.post('/api/v2/agent/submit',json={'results':[result]},headers=agent_headers)
                    self.assertEqual(response.status,200,await response.text())
                    self.assertEqual((await response.json())['persisted'],[result['attempt_id']])
                    response=await http.get('/api/v2/results?run='+run,headers=headers);results=await response.json()
                    self.assertEqual(results['items'][0]['host'],'example.org')
                    self.assertEqual(results['items'][0]['cms']['verdict'],'verified')
                    response=await http.get('/api/v2/runs/'+run+'/metrics',headers=headers)
                    self.assertEqual((await response.json())['totals']['persisted_terminal'],1)
                    response=await http.get('/api/v2/results/export?run='+run+'&format=csv',headers=headers)
                    self.assertIn('example.org',await response.text())
                    response=await http.post('/api/v2/workers/worker-http/tuning',json={'max_concurrency':512},headers=headers)
                    self.assertEqual(response.status,200)
                    response=await http.post('/api/v2/agent/heartbeat',json={'leases':[],'resources':{}},headers=agent_headers)
                    self.assertEqual((await response.json())['tuning']['max_concurrency'],512)
                    response=await http.post('/api/v2/workers/worker-http/tuning',json={'max_concurrency':99999},headers=headers)
                    self.assertEqual(response.status,400)
                    response=await http.post('/api/v2/workers/worker-http/revoke',json={},headers=headers)
                    self.assertEqual(response.status,200)
                    response=await http.post('/api/v2/agent/claim',json={'capacity':1},headers=agent_headers)
                    self.assertEqual(response.status,401)
            finally:pool.close()
        asyncio.run(exercise())

    def test_deployment_api_auth_validation_and_queue(self):
        from aiohttp.test_utils import TestClient,TestServer
        from psycopg_pool import ConnectionPool
        from get_control.server import application
        from get_control import store
        async def exercise():
            key='admin-deploy-'+'x'*40
            token=store.register_worker(self.db,'deploy-worker')
            pool=ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=4,kwargs={'autocommit':True,'options':'-c search_path='+self.schema})
            try:
                async with TestClient(TestServer(application(pool,self.root,key))) as http:
                    admin={'Authorization':'Bearer '+key}
                    response=await http.post('/api/v2/artifacts/upload',data=b'bad');self.assertEqual(response.status,401)
                    response=await http.post('/api/v2/artifacts/upload',data=b'bad',headers={'Authorization':'Bearer '+token});self.assertEqual(response.status,401)
                    response=await http.post('/api/v2/artifacts/upload',data=b'bad',headers=admin);self.assertEqual(response.status,400)
                    elf=bytearray(64);elf[:6]=b'\x7fELF\x02\x01';elf[18:20]=b'\x3e\x00'
                    response=await http.post('/api/v2/artifacts/upload',data=bytes(elf),headers=admin)
                    self.assertEqual(response.status,201,await response.text());artifact=await response.json()
                    self.assertEqual((self.root/'artifacts'/(artifact['sha256']+'.elf')).read_bytes(),elf)
                    payload={'sha256':artifact['sha256'],'worker_ids':['deploy-worker'],'parallelism':2}
                    response=await http.post('/api/v2/deployments',json=payload,headers=admin);self.assertEqual(response.status,400)
                    self.db.execute("INSERT INTO get_deploy_hosts(worker_id,private_ip) VALUES ('deploy-worker','10.104.0.3')")
                    response=await http.post('/api/v2/deployments',json=dict(payload,parallelism=3),headers=admin);self.assertEqual(response.status,400)
                    request_id=str(uuid4());payload['request_id']=request_id
                    response=await http.post('/api/v2/deployments',json=payload,headers=admin);self.assertEqual(response.status,202,await response.text());job=await response.json()
                    response=await http.post('/api/v2/deployments',json=payload,headers=admin);self.assertEqual(response.status,202,await response.text());self.assertEqual((await response.json())['id'],job['id'])
                    response=await http.post('/api/v2/deployments',json=dict(payload,parallelism=1),headers=admin);self.assertEqual(response.status,400)
                    payload.pop('request_id')
                    response=await http.post('/api/v2/deployments',json=payload,headers=admin);self.assertEqual(response.status,400)
                    response=await http.get('/api/v2/deployments/'+job['id'],headers=admin);result=await response.json()
                    self.assertEqual(result['state'],'queued');self.assertEqual(result['workers'][0]['worker_id'],'deploy-worker')
                    self.assertEqual(result['workers'][0]['state'],'pending')
                    response=await http.get('/api/v2/deployments/hosts',headers=admin);self.assertEqual((await response.json())['items'][0]['private_ip'],'10.104.0.3')
            finally:pool.close()
        asyncio.run(exercise())

    def test_deployment_request_identity_with_dict_rows(self):
        from get_control import deploy,store
        import psycopg.rows
        worker='idempotent-worker';store.register_worker(self.db,worker)
        self.db.execute("INSERT INTO get_deploy_hosts(worker_id,private_ip) VALUES(%s,'10.104.0.3')",(worker,))
        digest='a'*64;deploy.register_artifact(self.db,digest,64);request_id=str(uuid4())
        self.db.row_factory=psycopg.rows.dict_row
        first=deploy.queue(self.db,digest,[worker],2,request_id)
        self.assertEqual(deploy.queue(self.db,digest,[worker],2,request_id),first)
        with self.assertRaisesRegex(ValueError,'reused'):deploy.queue(self.db,'b'*64,[worker],2,request_id)
        self.assertEqual(self.db.execute('SELECT count(*) AS n FROM get_deployments').fetchone()['n'],1)

    def test_commoncrawl_acquisition_queue_bounds_and_dedup(self):
        from get_control import acquisition
        for count in [255,9999999,20000001,True,20000000.0]:
            with self.assertRaises(ValueError):acquisition.queue(self.db,count)
        job=acquisition.queue(self.db,20000000,True)
        self.assertEqual(job['state'],'queued')
        with self.assertRaises(ValueError):acquisition.queue(self.db,10000000,False)
        self.db.execute("UPDATE get_acquisitions SET state='ready' WHERE id=%s",(job['id'],))
        other=acquisition.queue(self.db,10000000,False)
        self.assertNotEqual(job['id'],other['id'])

    def test_streaming_run_follows_only_sealed_import_without_replay(self):
        from get_control import store
        from get_control.ingest import commit_batch
        dataset=self.dataset('streaming',['stream-one.org','stream-two.org'])
        self.db.execute("UPDATE get_datasets SET state='importing',source_config=source_config || %s::jsonb WHERE id=%s",(json.dumps({'pre_normalized':True,'raw_receipt':{'key':'fixture','sha256':'a'*64}}),dataset))
        store.register_worker(self.db,'stream-worker')
        with self.assertRaises(ValueError):store.create_run(self.db,'regular',[dataset])
        run=store.create_run(self.db,'stream',[dataset],['stream-worker'],None,True)
        self.assertEqual(store.produce(self.db),2)
        first=store.claim(self.db,'stream-worker',10)
        store.submit(self.db,'stream-worker',[self.result(t) for t in first])
        self.assertEqual(store.produce(self.db),0);store.maintenance(self.db)
        self.assertEqual(self.db.execute('SELECT state FROM get_runs WHERE id=%s',(run,)).fetchone()[0],'running')
        commit_batch(self.db,dataset,['stream-three.org'],0,3)
        self.assertEqual(store.produce(self.db),1)
        second=store.claim(self.db,'stream-worker',10)
        self.assertEqual(len(second),1);self.assertEqual(second[0]['host'],'stream-three.org')
        store.submit(self.db,'stream-worker',[self.result(second[0])])
        self.db.execute("UPDATE get_datasets SET state='ready' WHERE id=%s",(dataset,))
        store.produce(self.db);store.maintenance(self.db)
        self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks WHERE run_id=%s',(run,)).fetchone()[0],3)
        self.assertEqual(self.db.execute('SELECT state FROM get_runs WHERE id=%s',(run,)).fetchone()[0],'completed')

    def test_import_lock_contention_does_not_mark_dataset_failed(self):
        import psycopg
        from get_control.ingest import finish_dataset,Storage
        dataset=self.dataset('busy-import',['busy.org'])
        self.db.execute("UPDATE get_datasets SET state='importing',error=NULL WHERE id=%s",(dataset,))
        self.db.execute('SELECT pg_advisory_lock(hashtext(%s))',(str(dataset),))
        try:
            with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as other:
                other.execute('SET search_path TO '+self.schema)
                finish_dataset(other,dataset,Storage('local'))
            self.assertEqual(self.db.execute('SELECT state,error FROM get_datasets WHERE id=%s',(dataset,)).fetchone(),('importing',None))
        finally:self.db.execute('SELECT pg_advisory_unlock(hashtext(%s))',(str(dataset),))

    def test_import_metadata_lock_allows_producer_foreign_keys(self):
        import psycopg
        from get_control import store
        from get_control.ingest import commit_batch
        dataset=self.dataset('parallel-import',['committed.org'])
        run=store.create_run(self.db,'producer',[dataset])
        with self.db.transaction():
            commit_batch(self.db,dataset,['uncommitted.org'],0,2)
            with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as other:
                other.execute('SET search_path TO '+self.schema)
                other.execute("SET lock_timeout='500ms'")
                self.assertEqual(store.produce(other),1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM get_tasks WHERE run_id=%s',(run,)).fetchone()[0],1)

    def test_heartbeat_avoids_rewriting_fresh_leases_and_fences_expired(self):
        from get_control import store
        _,task=self.task()
        leases=[{'id':task['id'],'generation':task['generation']}]
        expiry=self.db.execute('SELECT expires_at FROM get_tasks WHERE id=%s',(task['id'],)).fetchone()[0]
        self.assertEqual(store.heartbeat(self.db,'worker',leases,{}),[task['id']])
        self.assertEqual(self.db.execute('SELECT expires_at FROM get_tasks WHERE id=%s',(task['id'],)).fetchone()[0],expiry)
        self.db.execute("UPDATE get_tasks SET expires_at=now()+interval '20 seconds' WHERE id=%s",(task['id'],))
        self.assertEqual(store.heartbeat(self.db,'worker',leases,{}),[task['id']])
        self.assertTrue(self.db.execute("SELECT expires_at>now()+interval '110 seconds' FROM get_tasks WHERE id=%s",(task['id'],)).fetchone()[0])
        self.assertEqual(store.heartbeat(self.db,'worker',[dict(leases[0],generation=task['generation']+1)],{}),[])
        self.db.execute("UPDATE get_tasks SET expires_at=now()-interval '1 second' WHERE id=%s",(task['id'],))
        self.assertEqual(store.heartbeat(self.db,'worker',leases,{}),[])

    def test_heartbeat_does_not_wait_for_a_result_task_lock(self):
        import psycopg
        from get_control import store
        _,task=self.task()
        self.db.execute("UPDATE get_tasks SET expires_at=now()+interval '20 seconds' WHERE id=%s",(task['id'],))
        with self.db.transaction():
            self.db.execute('SELECT id FROM get_tasks WHERE id=%s FOR UPDATE',(task['id'],))
            with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as other:
                other.execute('SET search_path TO '+self.schema)
                other.execute("SET lock_timeout='300ms'")
                self.assertEqual(store.heartbeat(other,'worker',[{'id':task['id'],'generation':task['generation']}],{}),[task['id']])

    def test_deployment_persists_pending_cnc_job_and_resumes_it(self):
        from unittest.mock import patch
        from psycopg.rows import dict_row
        from get_control import deploy,store
        from get_control.cnc_deploy import DeploymentPending
        worker='durable-deploy';store.register_worker(self.db,worker)
        self.db.execute('INSERT INTO get_deploy_hosts(worker_id,private_ip) VALUES (%s,%s)',(worker,'10.0.0.2'))
        digest='a'*64;pending={'transport':'cnc-rest','artifact_sha256':digest,'cnc_job_id':'existing-native-job'}
        deploy.register_artifact(self.db,digest,100)
        self.db.row_factory=dict_row
        job=deploy.queue(self.db,digest,[worker],1)
        job=self.db.execute('SELECT * FROM get_deployments WHERE id=%s',(job['id'],)).fetchone()
        fleet={worker:{'transport':'cnc','cnc_worker_id':worker,'cnc_url':'http://10.0.0.1:8080'}}
        (self.root/'tokens').mkdir();(self.root/'tokens'/(worker+'.json')).write_text(json.dumps({'token':'new-worker-token'}))
        try:
            with patch.object(deploy,'freeze_artifact',return_value=self.root/'agent'),patch.object(deploy,'STATE_ROOT',self.root):
                with patch.object(deploy,'send',side_effect=DeploymentPending(pending)):
                    deploy.run_job(self.db,job,fleet)
                row=self.db.execute('SELECT state,report,error FROM get_deployment_targets WHERE deployment_id=%s',(job['id'],)).fetchone()
                self.assertEqual(row['state'],'pending');self.assertIsNone(row['error'])
                self.assertEqual(row['report']['cnc_job_id'],'existing-native-job')
                self.assertEqual(self.db.execute('SELECT state FROM get_deployments WHERE id=%s',(job['id'],)).fetchone()['state'],'running')
                with patch.object(deploy,'send',return_value={'transport':'cnc-rest','sha256':digest}) as send:
                    deploy.run_job(self.db,job,fleet)
                    self.assertEqual(send.call_args.args[1]['pending_deployment']['cnc_job_id'],'existing-native-job')
                self.assertEqual(self.db.execute('SELECT state FROM get_deployments WHERE id=%s',(job['id'],)).fetchone()['state'],'completed')
        finally:self.db.row_factory=__import__('psycopg').rows.tuple_row

    def test_pending_native_jobs_count_toward_deployment_parallelism(self):
        from unittest.mock import patch
        from psycopg.rows import dict_row
        from get_control import deploy,store
        from get_control.cnc_deploy import DeploymentPending
        workers=['parallel-a','parallel-b','parallel-c'];digest='b'*64
        for worker in workers:
            store.register_worker(self.db,worker)
            self.db.execute('INSERT INTO get_deploy_hosts(worker_id,private_ip) VALUES (%s,%s)',(worker,'10.0.0.2'))
        deploy.register_artifact(self.db,digest,100);self.db.row_factory=dict_row
        job=deploy.queue(self.db,digest,workers,2)
        job=self.db.execute('SELECT * FROM get_deployments WHERE id=%s',(job['id'],)).fetchone()
        fleet={worker:{'transport':'cnc'} for worker in workers}
        def pending(worker,host,artifact,digest):
            raise DeploymentPending({'artifact_sha256':digest,'cnc_job_id':'native-'+worker})
        try:
            with patch.object(deploy,'freeze_artifact',return_value=self.root/'agent'),patch.object(deploy,'send',side_effect=pending) as send:
                deploy.run_job(self.db,job,fleet)
                self.assertEqual([c.args[0] for c in send.call_args_list],workers[:2])
                send.reset_mock();deploy.run_job(self.db,job,fleet)
                self.assertEqual([c.args[0] for c in send.call_args_list],workers[:2])
                self.assertTrue(all('pending_deployment' in c.args[1] for c in send.call_args_list))
            self.assertIsNone(self.db.execute('SELECT report FROM get_deployment_targets WHERE deployment_id=%s AND worker_id=%s',(job['id'],workers[2])).fetchone()['report'])
        finally:self.db.row_factory=__import__('psycopg').rows.tuple_row

    def test_verified_domain_snapshot_checks_scope_evidence_and_exact_size(self):
        import gzip
        import hashlib
        from get_control import store
        spec=importlib.util.spec_from_file_location('wp_snapshot',Path('infra/export-verified-wordpress.py'))
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        hosts=['example.org','www.example.org','paired.org','probable.org','othercms.org','weak.org']
        dataset=self.dataset('Common Crawl fixture',hosts)
        source='https://data.commoncrawl.org/projects/hyperlinkgraph/fixture/domain/fixture-domain-vertices.txt.gz'
        self.db.execute('UPDATE get_datasets SET source_config=source_config || %s::jsonb WHERE id=%s',(json.dumps({'source_url':source}),dataset))
        run=store.create_run(self.db,'source run',[dataset]);store.produce(self.db);store.register_worker(self.db,'export-worker')
        tasks=store.claim(self.db,'export-worker',len(hosts));results=[]
        for task in tasks:
            result=self.result(task);host=task['host'];result['final_url']='https://'+host+'/'
            if host=='www.example.org':result['final_url']='http://example.org/other-path'
            if host=='paired.org':result['cms']['evidence']=['wp-content resource','wp-includes resource']
            if host=='probable.org':result['cms']['verdict']='probable'
            if host=='weak.org':result['cms']['evidence']=['wp-content resource']
            results.append(result)
        store.submit(self.db,'export-worker',results)
        other=next(t['id'] for t in tasks if t['host']=='othercms.org')
        self.db.execute("UPDATE get_results SET cms=jsonb_set(cms,'{name}',%s::jsonb) WHERE task_id=%s",(json.dumps('drupal'),other))
        destination=self.root/'verified.txt.gz'
        report=module.snapshot(self.db,run,dataset,destination,2)
        with gzip.open(destination,'rb') as stream:plain=stream.read()
        self.assertEqual(plain,b'example.org\npaired.org\n')
        self.assertEqual(report['domains'],2);self.assertEqual(report['run_id'],run)
        self.assertEqual(report['uncompressed_sha256'],hashlib.sha256(plain).hexdigest())
        previous=destination.read_bytes()
        with self.assertRaises(module.InsufficientVerifiedDomains):module.snapshot(self.db,run,dataset,destination,3)
        self.assertEqual(destination.read_bytes(),previous)
        unrelated=store.create_run(self.db,'empty run',[dataset])
        with self.assertRaises(module.InsufficientVerifiedDomains):module.snapshot(self.db,unrelated,dataset,destination,1)
        self.assertEqual(destination.read_bytes(),previous)
