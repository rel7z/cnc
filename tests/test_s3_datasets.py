import io
import tempfile
from pathlib import Path
import unittest
import importlib.util
from s3_datasets import upload,restore


class FakeS3:
    def __init__(self):self.objects={};self.metadata={}
    def upload_file(self,path,bucket,key,ExtraArgs,Config):
        self.objects[(bucket,key)]=Path(path).read_bytes()
        self.metadata[(bucket,key)]=ExtraArgs['Metadata']
    def head_object(self,Bucket,Key,**kwargs):
        return {'ContentLength':len(self.objects[(Bucket,Key)]),'Metadata':self.metadata[(Bucket,Key)]}
    def put_object(self,Bucket,Key,Body,**kwargs):self.objects[(Bucket,Key)]=Body
    def get_object(self,Bucket,Key,**kwargs):return {'Body':io.BytesIO(self.objects[(Bucket,Key)])}


@unittest.skipUnless(importlib.util.find_spec('boto3'),'Requires storage dependencies')
class S3Tests(unittest.TestCase):
    def test_verified_roundtrip_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder);source=p/'domains.txt';source.write_text('example.org\n')
            s3=FakeS3();receipt=upload(source,s3=s3)
            self.assertEqual(restore(receipt,p/'restored.txt',s3).read_bytes(),source.read_bytes())
            with self.assertRaises(ValueError):restore(receipt,p/'restored.txt',s3)
            self.assertIn('/'+receipt['sha256']+'/',receipt['key'])

    def test_corrupt_restore_is_not_published(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder);source=p/'domains.txt';source.write_text('example.org\n')
            s3=FakeS3();receipt=upload(source,s3=s3)
            s3.objects[(receipt['bucket'],receipt['key'])]=b'corrupt'
            with self.assertRaises(RuntimeError):restore(receipt,p/'restored.txt',s3)
            self.assertFalse((p/'restored.txt').exists())
