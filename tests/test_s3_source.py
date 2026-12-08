import gzip
import json
import os
from pathlib import Path
import tempfile
import unittest
from uuid import uuid4
from s3_datasets import upload
from get_control import s3_source
from get_control.ingest import records
from test_s3_datasets import FakeS3

class CatalogTests(unittest.TestCase):
    def test_manifest_and_catalog_filter(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'domains.txt.gz'
            with gzip.open(path,'wt') as stream:stream.write('example.org\n')
            s3=FakeS3();receipt=upload(path,s3=s3)
            s3.list_objects_v2=lambda **kw: {'Contents':[{'Key':k,'Size':len(v)} for (b,k),v in s3.objects.items()],'NextContinuationToken':'next'}
            result=s3_source.list_objects(s3=s3)
            self.assertEqual(len(result['items']),1);self.assertEqual(result['next_cursor'],'next')
            self.assertEqual(s3_source.manifest(receipt['key'],s3)[1: ],('txt','.txt.gz'))
            body=json.loads(s3.objects[(receipt['bucket'],receipt['manifest_key'])]);body['sha256']='0'*64
            s3.objects[(receipt['bucket'],receipt['manifest_key'])]=json.dumps(body).encode()
            with self.assertRaisesRegex(ValueError,'SHA-256'):s3_source.manifest(receipt['key'],s3)
    def test_compressed_vertices(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'cc-domain-vertices.txt.gz'
            with gzip.open(path,'wt') as stream:stream.write('1\torg.example\n2\tcom.example.www\nbad\n')
            self.assertEqual(list(records(path,'commoncrawl_vertices',None)),['example.org','www.example.com',''])
    def test_official_three_column_vertices_and_malformed_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'cc-domain-vertices.txt.gz'
            with gzip.open(path,'wt') as stream:
                stream.write('0\tcom.example\t12\n1\torg.example\t1\n2\tnet.example\tinvalid\n3\tcom.example\t2\textra\n')
            self.assertEqual(list(records(path,'commoncrawl_vertices',None)),['example.com','example.org','',''])
    def test_key_boundary(self):
        for key in ['other/'+'a'*64+'/x.txt',s3_source.PREFIX+'a'*64+'/../x.txt',s3_source.PREFIX+'a'*64+'/x.json']:
            with self.assertRaises(ValueError):s3_source.key_format(key)

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated PostgreSQL')
class RegistrationTests(unittest.TestCase):
    def test_restore_dedup_resume_and_no_scan(self):
        import psycopg
        with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as db,tempfile.TemporaryDirectory() as folder:
            schema='s3_test_'+uuid4().hex;db.execute('CREATE SCHEMA '+schema);db.execute('SET search_path TO '+schema)
            try:
                db.execute(Path('get_control/schema.sql').read_text());path=Path(folder)/'domains.txt.gz'
                with gzip.open(path,'wt') as stream:stream.write('https://EXAMPLE.org/admin\nexample.org\nother.org\nlocalhost\n')
                s3=FakeS3();receipt=upload(path,s3=s3)
                first=s3_source.register(db,receipt['key'],s3=s3)
                self.assertFalse(first['existing'])
                self.assertEqual(s3_source.register(db,receipt['key'],s3=s3)['id'],first['id'])
                s3_source.finish(db,first['id'],folder,s3)
                self.assertEqual(db.execute('SELECT state,unique_domains,invalid_rows FROM get_datasets WHERE id=%s',(first['id'],)).fetchone(),('ready',2,1))
                self.assertEqual(db.execute('SELECT count(*) FROM get_runs').fetchone()[0],0)
                s3_source.finish(db,first['id'],folder,s3)
                self.assertEqual(db.execute('SELECT count(*) FROM get_domains').fetchone()[0],2)
            finally:db.execute('DROP SCHEMA '+schema+' CASCADE')
