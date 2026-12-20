import csv, io, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import en_micro_source as source
from worker_fleet import split_file

class SourceTests(unittest.TestCase):
    def csv(self,path,hosts,seen="2026-12-19T00:00:00Z"):
        with path.open('w',newline='') as f:
            w=csv.DictWriter(f,fieldnames=['host','url','status','cms','last_seen']);w.writeheader()
            for host in hosts:w.writerow(dict(host=host,url='https://'+host+'/',status='200',cms='wordpress',last_seen=seen))
    def test_resume_overlapping_exports_and_equal_random_split(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);db=source.database(root/'db',20,'shuffle')
            first=root/'a.csv';second=root/'b.csv'
            self.csv(first,['a'+str(i)+'.example.com' for i in range(15)])
            self.csv(second,['a'+str(i)+'.example.com' for i in range(10,25)],'2026-12-18T00:00:00Z')
            self.assertEqual(source.ingest(db,first,0,20)[0],15);db.close()
            db=source.database(root/'db',20,'shuffle')
            self.assertEqual(source.ingest(db,second,1,20)[0],20)
            proof=source.write_master(db,root/'wordpress.txt',20)
            before=(root/'wordpress.txt').read_bytes()
            source.write_master(db,root/'wordpress.txt',20)
            self.assertEqual(before,(root/'wordpress.txt').read_bytes())
            self.assertEqual(proof['lines'],20)
            parts=split_file(root/'wordpress.txt',10,root)
            self.assertTrue(all(len(p.read_text().splitlines())==2 for p in parts))
            self.assertEqual(len(set(before.splitlines())),20)
            self.assertNotEqual(before, b''.join(('https://a'+str(i)+'.example.com/\n').encode() for i in range(20)))
            self.assertEqual(db.execute('SELECT done FROM pages WHERE n=0').fetchone()[0],1)
            with self.assertRaises(ValueError):source.database(root/'db',30)
            db.close()
    def test_invalid_and_unverified_rows(self):
        for host in ['127.0.0.1','*.example.com','a/b.example.com','user@a.com','-bad.example.com']:
            self.assertIsNone(source.canonical(dict(host=host,status='200',cms='wordpress')))
        self.assertIsNone(source.canonical(dict(host='example.com',status='403',cms='wordpress')))
        self.assertIsNone(source.canonical(dict(host='example.com',status='200',cms='unknown')))
        self.assertEqual(source.canonical(dict(host='EXAMPLE.COM.',status='200',cms='wordpress',url='http://example.com'))[1],'http://example.com/')
    def test_incomplete_never_publishes(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);db=source.database(root/'db',10)
            with self.assertRaises(ValueError):source.write_master(db,root/'wordpress.txt',10)
            self.assertFalse((root/'wordpress.txt').exists());db.close()
    def test_collect_resumes_download_and_published_results(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);owner=self
            class Fake:
                calls=0
                def export(self,q,path,until=None,limit=100000):
                    self.calls+=1
                    owner.csv(path,['h'+str(self.calls)+'.example.com','repeat.example.com'],'2026-12-'+str(20-self.calls).zfill(2)+'T00:00:00Z')
            client=Fake()
            proof=source.collect(client,root,3)
            self.assertEqual(proof['lines'],3);calls=client.calls
            second=source.collect(client,root,3)
            self.assertEqual(second['sha256'],proof['sha256']);self.assertEqual(client.calls,calls)
    def test_provider_failure_retains_committed_progress(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);owner=self
            class Fail:
                calls=0
                def export(self,q,path,until=None,limit=100000):
                    self.calls+=1
                    if self.calls>1:raise RuntimeError('en-micro HTTP 429')
                    owner.csv(path,['one.example.com'])
            with self.assertRaises(RuntimeError):source.collect(Fail(),root,3)
            db=source.database(root/'state.sqlite',3)
            self.assertEqual(db.execute('SELECT count(*) FROM hosts').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT done FROM pages WHERE n=0').fetchone()[0],1);db.close()

    def test_nonadvancing_boundary_rolls_back_insertions(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);db=source.database(root/'db',3)
            first=root/'first.csv';second=root/'second.csv'
            self.csv(first,['one.example.com'])
            source.ingest(db,first,0,3)
            self.csv(second,['two.example.com'])
            with self.assertRaises(ValueError):source.ingest(db,second,1,3)
            self.assertEqual(db.execute('SELECT count(*) FROM hosts').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT done FROM pages WHERE n=1').fetchone()[0],0)
            db.close()

    def test_unlimited_api_stream_stops_at_requested_rows(self):
        with tempfile.TemporaryDirectory() as d:
            payload='host,url,status,cms,last_seen\n'+''.join('h'+str(i)+'.example.com,https://h'+str(i)+'.example.com/,200,wordpress,2026-12-19T00:00:00Z\n' for i in range(100))
            response=io.BytesIO(payload.encode());client=source.Client.__new__(source.Client)
            with patch.object(client,'request',return_value=response):client.export(source.BASE_QUERY,Path(d)/'test.csv',limit=3)
            self.assertTrue(response.closed)
            with (Path(d)/'test.csv').open() as f:self.assertEqual(len(list(csv.DictReader(f))),3)

if __name__=='__main__':unittest.main()
