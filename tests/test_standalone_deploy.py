"""Standalone packaging must never read CNC source or tools."""
import importlib.util
from pathlib import Path
import tempfile,tarfile,unittest
spec=importlib.util.spec_from_file_location('manager',Path(__file__).resolve().parents[1]/'infra/internet_map_manager.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
class StandaloneTests(unittest.TestCase):
 def test_source_package_without_cnc(self):
  with tempfile.TemporaryDirectory() as folder:
   repo=Path(folder)/'app';(repo/'infra').mkdir(parents=True)
   for name in ['get_control','get_engine','web']:(repo/name).mkdir()
   (repo/'infra/install-get-controller.py').write_text('# standalone installer')
   (repo/'get_control/server.py').write_text('# controller')
   out=Path(folder)/'package.tgz'
   digest,count=m.make_package(repo,None,out,standalone=True)
   self.assertEqual(len(digest),64)
   with tarfile.open(out) as archive:
    self.assertIn('get_control/server.py',archive.getnames())
    self.assertFalse(any(n.startswith('cnc-source/') for n in archive.getnames()))
if __name__=='__main__':unittest.main()
