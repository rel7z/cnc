import gzip,io,unittest
from unittest.mock import patch
from get_control import commoncrawl
class ManifestTests(unittest.TestCase):
 def test_selects_warc_from_mixed_official_subsets(self):
  base='cc-index/table/cc-main/warc/crawl=CC-MAIN-2026-47/subset='
  body='\n'.join(base+x+'/part-00000.parquet' for x in ['crawldiagnostics','robotstxt','warc'])
  with patch.object(commoncrawl,'urlopen',return_value=io.BytesIO(gzip.compress(body.encode()))):
   result=commoncrawl.manifest('CC-MAIN-2026-47')
   self.assertEqual(result['paths'],[base+'warc/part-00000.parquet'])
 def test_rejects_cross_collection_or_unsafe_path(self):
  for body in ['cc-index/table/cc-main/warc/crawl=CC-MAIN-2025-01/subset=warc/part.parquet','../../etc/passwd']:
   with patch.object(commoncrawl,'urlopen',return_value=io.BytesIO(gzip.compress(body.encode()))):
    with self.assertRaises(ValueError):commoncrawl.manifest('CC-MAIN-2026-47')
if __name__=='__main__':unittest.main()
