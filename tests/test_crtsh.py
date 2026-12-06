import asyncio
import gzip
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4
from get_control import crtsh,ingest


class CertificateNameTests(unittest.TestCase):
    def test_names_are_scoped_normalized_and_deduplicated(self):
        raw=json.dumps([{'name_value':'*.Example.org\nWWW.EXAMPLE.ORG\nwww.example.org\nnotexample.org\nhttps://bad.example.org/x\n127.0.0.1','common_name':None},
                        {'name_value':'api.example.org\n*.*.example.org','common_name':'example.org'}]).encode()
        names,stats=crtsh.names_from_json(raw,'example.org')
        self.assertEqual(names,['api.example.org','example.org','www.example.org'])
        self.assertEqual(stats['out_of_scope_names'],1);self.assertGreaterEqual(stats['invalid_names'],3)

    def test_idna_names(self):
        names,_=crtsh.names_from_json(json.dumps([{'name_value':'*.BÜCHER.de\nwww.bücher.de'}]).encode(),'xn--bcher-kva.de')
        self.assertEqual(names,['www.xn--bcher-kva.de','xn--bcher-kva.de'])

    def test_malformed_or_oversized_responses_fail_without_partial_results(self):
        for raw in [b'<html>unavailable</html>',b'{}',b'[1]',b'[{"name_value":[]}]',b'x'*(crtsh.MAX_BYTES+1)]:
            with self.assertRaises(ValueError):crtsh.names_from_json(raw,'example.org')


@unittest.skipUnless(os.environ.get('GET_TEST_DSN') and importlib.util.find_spec('psycopg'),'Requires disposable PostgreSQL')
class ExpansionTests(unittest.TestCase):
    def setUp(self):
        import psycopg
        self.db=psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True)
        self.schema='ct_test_'+uuid4().hex;self.db.execute('CREATE SCHEMA '+self.schema);self.db.execute('SET search_path TO '+self.schema)
        self.db.execute(Path('get_control/schema.sql').read_text());self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
    def tearDown(self):
        self.db.execute('DROP SCHEMA '+self.schema+' CASCADE');self.db.close();self.temp.cleanup()
    def parent(self,names):
        ident=uuid4();self.db.execute("INSERT INTO get_datasets(id,name,source_type,state) VALUES (%s,'existing','txt','importing')",(ident,))
        ingest.commit_batch(self.db,ident,names,0,len(names));self.db.execute("UPDATE get_datasets SET state='ready' WHERE id=%s",(ident,));return ident
    def fake(self):
        class Client:
            calls=[]
            def fetch(inner,seed):
                inner.calls.append(seed)
                return sorted([seed,'new.'+seed]),'a'*64,{}
        return Client()
    def test_existing_catalog_is_reused_and_cache_prevents_repeat_queries(self):
        parent=self.parent(['example.org']);client=self.fake()
        one=crtsh.create(self.db,parent,1);crtsh.finish(self.db,one['id'],ingest.Storage('local'),self.root,client)
        two=crtsh.create(self.db,parent,1);crtsh.finish(self.db,two['id'],ingest.Storage('local'),self.root,client)
        self.assertEqual(client.calls,['example.org'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM get_domains').fetchone()[0],2)
        self.assertEqual(self.db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(parent,)).fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(one['id'],)).fetchone()[0],1)
        self.assertEqual(self.db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(two['id'],)).fetchone()[0],0)
        config=self.db.execute('SELECT source_config FROM get_datasets WHERE id=%s',(one['id'],)).fetchone()[0]
        with gzip.open(config['normalized_receipt']['key'],'rt') as stream:self.assertEqual(stream.read(),'new.example.org\n')
        self.assertEqual(config['source_dataset'],str(parent))
    def test_seed_cursor_and_resume_preserve_committed_queries(self):
        parent=self.parent(['one.org','two.org']);first=crtsh.create(self.db,parent,1)
        next_batch=crtsh.create(self.db,parent,1,after=first['next_seed_cursor'])
        self.assertTrue(first['has_more_seeds']);self.assertFalse(next_batch['has_more_seeds'])
        job=crtsh.create(self.db,parent,2);client=self.fake();original=client.fetch
        seeds=[r[1] for r in self.db.execute('SELECT source_config FROM get_datasets WHERE id=%s',(job['id'],)).fetchone()[0]['seeds']]
        def fail_second(seed):
            if seed==seeds[1]:raise OSError('temporary')
            return original(seed)
        with patch.object(client,'fetch',side_effect=fail_second):
            with self.assertRaises(OSError):crtsh.finish(self.db,job['id'],ingest.Storage('local'),self.root,client)
        self.assertEqual(self.db.execute('SELECT record_offset FROM get_import_progress WHERE dataset_id=%s',(job['id'],)).fetchone()[0],1)
        with patch.object(crtsh.time,'sleep'):
            crtsh.finish(self.db,job['id'],ingest.Storage('local'),self.root,client)
        self.assertEqual(client.calls,seeds)
        self.assertEqual(self.db.execute('SELECT valid_rows,unique_domains,state FROM get_datasets WHERE id=%s',(job['id'],)).fetchone(),(4,2,'ready'))
    def test_optional_known_membership_reuses_domain_identity(self):
        parent=self.parent(['example.org']);client=self.fake()
        job=crtsh.create(self.db,parent,1,new_only=False);crtsh.finish(self.db,job['id'],ingest.Storage('local'),self.root,client)
        self.assertEqual(self.db.execute('SELECT count(*) FROM get_domains').fetchone()[0],2)
        self.assertEqual(self.db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(job['id'],)).fetchone()[0],2)
    def test_invalid_batch_and_exhausted_cursor_are_rejected(self):
        parent=self.parent(['example.org'])
        for kwargs in [{'seed_limit':0},{'seed_limit':101},{'seed_limit':True},{'after':-1},{'new_only':'true'}]:
            with self.assertRaises(ValueError):crtsh.create(self.db,parent,**kwargs)
        page=crtsh.create(self.db,parent,1)
        with self.assertRaises(ValueError):crtsh.create(self.db,parent,1,after=page['next_seed_cursor'])
    def test_existing_schema_migration_preserves_the_parent_dataset(self):
        import psycopg
        parent=self.parent(['example.org'])
        self.db.execute('ALTER TABLE get_datasets DROP CONSTRAINT get_datasets_source_type_check')
        self.db.execute("ALTER TABLE get_datasets ADD CONSTRAINT get_datasets_source_type_check CHECK(source_type IN ('txt','csv','commoncrawl','legacy'))")
        with self.assertRaises(psycopg.errors.CheckViolation):crtsh.create(self.db,parent,1)
        self.db.execute(Path('get_control/schema.sql').read_text())
        job=crtsh.create(self.db,parent,1)
        self.assertEqual(job['seed_count'],1)
        self.assertEqual(self.db.execute('SELECT state,unique_domains FROM get_datasets WHERE id=%s',(parent,)).fetchone(),('ready',1))
    def test_provider_cooldown_is_bounded_and_releases_global_client_lock(self):
        import psycopg
        from urllib.error import HTTPError
        parent=self.parent(['example.org']);job=crtsh.create(self.db,parent,1)
        class BusyClient:
            def fetch(self,seed):raise HTTPError('https://crt.sh/',429,'busy',{'Retry-After':'3600'},None)
        with self.assertRaises(HTTPError):crtsh.finish(self.db,job['id'],ingest.Storage('local'),self.root,BusyClient())
        self.assertEqual(self.db.execute('SELECT state FROM get_datasets WHERE id=%s',(job['id'],)).fetchone()[0],'failed')
        delay=self.db.execute("SELECT extract(epoch FROM next_at-clock_timestamp()) FROM get_source_rate WHERE source='crtsh'").fetchone()[0]
        self.assertGreater(delay,250);self.assertLessEqual(delay,300)
        with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as other:
            self.assertTrue(other.execute("SELECT pg_try_advisory_lock(hashtext('internet-map-crtsh-client'))").fetchone()[0])
    def test_api_import_does_not_hold_the_get_connection_pool(self):
        from aiohttp.test_utils import TestClient,TestServer
        from psycopg_pool import ConnectionPool
        from get_control.server import application
        parent=self.parent(['example.org']);started=threading.Event();release=threading.Event()
        def fetch(_client,seed):
            started.set()
            if not release.wait(5):raise TimeoutError('Test release missing')
            return [seed,'new.'+seed],'a'*64,{}
        async def check():
            with ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=1,kwargs={'autocommit':True,'options':'-c search_path='+self.schema}) as pool:
                app=application(pool,self.root/'api','admin-'+'x'*40,ingest.Storage('local'))
                async with TestClient(TestServer(app)) as http:
                    headers={'Authorization':'Bearer '+'admin-'+'x'*40}
                    try:
                        response=await http.post('/api/v2/datasets/crtsh',json={'source_dataset':str(parent)})
                        self.assertEqual(response.status,401)
                        response=await http.post('/api/v2/datasets/crtsh',json={'source_dataset':str(parent),'seed_limit':1},headers=headers)
                        self.assertEqual(response.status,201,await response.text());job=await response.json()
                        self.assertTrue(await asyncio.to_thread(started.wait,3))
                        response=await asyncio.wait_for(http.get('/api/v2/datasets',headers=headers),2)
                        self.assertEqual(response.status,200)
                    finally:release.set()
                    for _ in range(100):
                        response=await http.get('/api/v2/datasets',headers=headers);items=(await response.json())['items']
                        row=next(d for d in items if d['id']==job['id'])
                        if row['state'] in ('ready','failed'):break
                        await asyncio.sleep(.02)
                    self.assertEqual(row['state'],'ready',row.get('error'));self.assertEqual(row['unique_domains'],1)
        with patch.object(crtsh.Client,'fetch',fetch):asyncio.run(check())
