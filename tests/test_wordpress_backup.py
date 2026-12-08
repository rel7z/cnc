import gzip,json,os,unittest
from pathlib import Path
from get_control import wordpress_backup as backup,store
import test_get_v2 as base
from test_s3_datasets import FakeS3

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class WordPressBackupTests(unittest.TestCase):
 setUp=base.GetIntegrationTests.setUp
 tearDown=base.GetIntegrationTests.tearDown
 dataset=base.GetIntegrationTests.dataset
 task=base.GetIntegrationTests.task
 result=base.GetIntegrationTests.result
 def seed(self):
  _,task=self.task();store.submit(self.db,'worker',[self.result(task)])
 def test_empty_waits_without_publishing_fake_backup(self):
  s3=FakeS3();r=backup.sync(self.db,self.root/'cloud',s3)
  self.assertEqual(r,{'state':'waiting','domains':0});self.assertEqual(s3.objects,{})
 def test_verified_dedup_snapshot_pointer_and_unchanged_skip(self):
  self.seed();s3=FakeS3();r=backup.sync(self.db,self.root/'cloud',s3)
  self.assertEqual(r['state'],'ready');self.assertEqual(r['domains'],1)
  receipt=r['receipt'];raw=s3.objects[(receipt['bucket'],receipt['key'])]
  self.assertEqual(gzip.decompress(raw),b'https://example.org/\n')
  pointer=json.loads(s3.objects[(receipt['bucket'],receipt['latest_manifest_key'])])
  self.assertEqual(pointer['domains'],1);self.assertEqual(pointer['storage_state'],'backed_up')
  count=len(s3.objects);r=backup.sync(self.db,self.root/'cloud',s3)
  self.assertEqual(r['state'],'unchanged');self.assertEqual(len(s3.objects),count)
  self.assertEqual(self.db.execute('SELECT state,domains,pending FROM get_wordpress_backup').fetchone(),('ready',1,None))
 def test_failed_upload_keeps_pending_and_retry_does_not_regenerate(self):
  self.seed()
  class Broken(FakeS3):
   def upload_file(self,*a,**kw):raise OSError('offline')
  with self.assertRaises(OSError):backup.sync(self.db,self.root/'cloud',Broken())
  pending=self.db.execute('SELECT pending FROM get_wordpress_backup').fetchone()[0]
  self.assertIsNotNone(pending)
  from unittest.mock import patch
  with patch('get_control.wordpress_backup.snapshot',side_effect=AssertionError('Must retry immutable pending file')):
   r=backup.sync(self.db,self.root/'cloud',FakeS3())
  self.assertEqual(r['state'],'ready')
  self.assertEqual(self.db.execute('SELECT sha256 FROM get_wordpress_backup').fetchone()[0],pending['sha256'])
 def test_corrupt_s3_restore_never_publishes_latest(self):
  self.seed()
  class Corrupt(FakeS3):
   def get_object(self,Bucket,Key,**kw):
    if Key.endswith('.txt.gz'):
     import io
     return {'Body':io.BytesIO(b'corrupt')}
    return super().get_object(Bucket,Key,**kw)
  s3=Corrupt()
  with self.assertRaises(RuntimeError):backup.sync(self.db,self.root/'cloud',s3)
  self.assertFalse(any(key.endswith('/latest.json') for _,key in s3.objects))
  self.assertEqual(self.db.execute('SELECT state,domains FROM get_wordpress_backup').fetchone(),('failed',0))
