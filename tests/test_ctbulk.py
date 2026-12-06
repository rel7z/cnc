"""Server-side validation fixtures for bulk CT. No collection starts on import."""
import base64
from datetime import datetime,timedelta,timezone
import gzip
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
from get_control import ctbulk,ingest


@unittest.skipUnless(importlib.util.find_spec('cryptography'),'Requires cryptography')
class CertificateEntryTests(unittest.TestCase):
    def entry(self,precertificate=False):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes,serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        key=ec.generate_private_key(ec.SECP256R1())
        name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,'example.org')])
        now=datetime.now(timezone.utc)
        cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
              .serial_number(1).not_valid_before(now-timedelta(days=1)).not_valid_after(now+timedelta(days=1))
              .add_extension(x509.SubjectAlternativeName([x509.DNSName('*.example.org'),x509.DNSName('www.example.org')]),critical=False)
              .sign(key,hashes.SHA256()).public_bytes(serialization.Encoding.DER))
        encoded=len(cert).to_bytes(3,'big')+cert
        leaf=b'\x00\x00'+b'\x00'*8+(b'\x00\x01' if precertificate else b'\x00\x00')
        if not precertificate:leaf+=encoded+b'\x00\x00'
        return {'leaf_input':base64.b64encode(leaf).decode(),'extra_data':base64.b64encode(encoded+b'\x00\x00\x00').decode()}
    def test_certificate_and_precertificate_dns_extraction(self):
        for pre in (False,True):
            self.assertEqual(ctbulk.certificate_names(self.entry(pre)),{'example.org','www.example.org'})
    def test_truncated_and_unsupported_entries_fail(self):
        for entry in [{'leaf_input':'!','extra_data':''},{'leaf_input':base64.b64encode(b'\x00'*12).decode(),'extra_data':''}]:
            with self.assertRaises(ValueError):ctbulk.certificate_names(entry)


@unittest.skipUnless(os.environ.get('GET_TEST_DSN') and importlib.util.find_spec('psycopg'),'Requires disposable server-side PostgreSQL')
class BulkCollectorTests(unittest.TestCase):
    urls=['https://ct.example.org/log/','https://ct2.example.org/log/']
    def setUp(self):
        import psycopg
        self.db=psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True)
        self.schema='bulk_test_'+uuid4().hex;self.db.execute('CREATE SCHEMA '+self.schema);self.db.execute('SET search_path TO '+self.schema)
        self.db.execute(Path('get_control/schema.sql').read_text());self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
    def tearDown(self):
        self.db.execute('DROP SCHEMA '+self.schema+' CASCADE');self.db.close();self.temp.cleanup()
    def job(self,target=3):
        catalog=[{'url':self.urls[0],'operator':'fixture','name':'fixture'}]
        job=ctbulk.create(self.db,10000000,self.urls[:1],catalog)
        # Tiny quotas exist only in this disposable fixture; production API
        # accepts 10–50 million and never uses this override.
        self.db.execute('UPDATE get_datasets SET source_config=jsonb_set(source_config,%s,%s::jsonb) WHERE id=%s',
                        ('{target_domains}',str(target),job['id']))
        return job['id']
    def client(self,entries):
        class Client:
            starts=[]
            def head(inner,url):return {'tree_size':len(entries)}
            def entries(inner,url,start,end):
                inner.starts.append(start)
                return entries[start:start+1]  # Deliberately shorter than requested.
        return Client()
    def test_quota_global_dedup_and_no_automatic_scan(self):
        self.db.execute('INSERT INTO get_domains(host) VALUES (%s)',('known.org',))
        job=self.job(3);client=self.client([['known.org','one.org'],['one.org','two.org','three.org','four.org']])
        ctbulk.finish(self.db,job,ingest.Storage('local'),self.root,client,extract=lambda entry:set(entry))
        state,count,config=self.db.execute('SELECT state,unique_domains,source_config FROM get_datasets WHERE id=%s',(job,)).fetchone()
        self.assertEqual((state,count),('ready',3));self.assertEqual(client.starts,[0,1])
        with gzip.open(config['normalized_receipt']['key'],'rt') as stream:names=stream.read().splitlines()
        self.assertEqual(len(names),3);self.assertEqual(len(set(names)),3);self.assertNotIn('known.org',names)
        self.assertEqual(self.db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
    def test_uncommitted_file_suffix_is_discarded_on_resume(self):
        job=self.job(1);client=self.client([['one.org']]);original=ctbulk.save_progress
        def fail_commit(db,dataset,progress,offset):
            if progress['entries_processed']:raise OSError('simulated failure after file fsync')
            return original(db,dataset,progress,offset)
        with patch.object(ctbulk,'save_progress',side_effect=fail_commit):
            with self.assertRaises(OSError):ctbulk.finish(self.db,job,ingest.Storage('local'),self.root,client,extract=set)
        self.assertEqual(self.db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(job,)).fetchone()[0],0)
        ctbulk.finish(self.db,job,ingest.Storage('local'),self.root,client,extract=set)
        path=self.root/('normalized-'+job+'.txt.gz')
        with gzip.open(path,'rt') as stream:self.assertEqual(stream.read(),'one.org\n')
    def test_exhausted_snapshots_remain_incomplete_until_more_sources_added(self):
        job=self.job(2);client=self.client([['one.org']])
        with self.assertRaisesRegex(RuntimeError,'target 2 not reached'):
            ctbulk.finish(self.db,job,ingest.Storage('local'),self.root,client,extract=set)
        self.assertEqual(self.db.execute('SELECT state,unique_domains FROM get_datasets WHERE id=%s',(job,)).fetchone(),('failed',1))
        ctbulk.extend(self.db,job,self.urls[1:],[{'url':self.urls[1]}])
        class ExtraClient:
            def head(inner,url):return {'tree_size':1}
            def entries(inner,url,start,end):return [['two.org']]
        ctbulk.finish(self.db,job,ingest.Storage('local'),self.root,ExtraClient(),extract=set)
        self.assertEqual(self.db.execute('SELECT state,unique_domains FROM get_datasets WHERE id=%s',(job,)).fetchone(),('ready',2))
    def test_target_bounds_and_unapproved_urls_are_rejected(self):
        for target in (9999999,50000001,True):
            with self.assertRaises(ValueError):ctbulk.create(self.db,target,available=[])
        with self.assertRaises(ValueError):ctbulk.create(self.db,10000000,['https://unapproved.example/'],[{'url':self.urls[0]}])


if __name__=='__main__':unittest.main()
