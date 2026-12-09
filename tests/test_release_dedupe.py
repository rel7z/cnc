import importlib.util,tempfile,unittest,os
from pathlib import Path
spec=importlib.util.spec_from_file_location('dedupe',Path(__file__).parents[1]/'infra/dedupe-release-dependencies.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)

class DedupeTests(unittest.TestCase):
 def test_identical_rollback_content_remains_after_current_release_removal(self):
  with tempfile.TemporaryDirectory() as directory:
   root=Path(directory);a=root/'releases/a/web';b=root/'releases/b/web'
   for web in (a,b):
    (web/'node_modules').mkdir(parents=True);(web/'package-lock.json').write_text('locked')
    (web/'node_modules/same.js').write_text('same immutable bytes')
   (root/'web').symlink_to(a)
   before=(b/'node_modules/same.js').stat().st_ino
   dry=module.dedupe(root);self.assertEqual(dry['identical_files'],1)
   self.assertEqual((b/'node_modules/same.js').stat().st_ino,before)
   result=module.dedupe(root,True);self.assertEqual(result['identical_files'],1)
   self.assertEqual((a/'node_modules/same.js').stat().st_ino,(b/'node_modules/same.js').stat().st_ino)
   (a/'node_modules/same.js').unlink()
   self.assertEqual((b/'node_modules/same.js').read_text(),'same immutable bytes')
 def test_changed_content_modes_symlinks_and_different_locks_are_not_merged(self):
  with tempfile.TemporaryDirectory() as directory:
   root=Path(directory);a=root/'releases/a/web';b=root/'releases/b/web';c=root/'releases/c/web'
   for web in (a,b,c):
    (web/'node_modules').mkdir(parents=True);(web/'package-lock.json').write_text('locked')
   (root/'web').symlink_to(a)
   for name in ['changed','mode','link']:(a/'node_modules'/name).write_text('reference')
   (b/'node_modules/changed').write_text('different');(b/'node_modules/mode').write_text('reference');(b/'node_modules/mode').chmod(0o600)
   (b/'node_modules/link').symlink_to(a/'node_modules/link')
   (c/'node_modules/changed').write_text('reference');(c/'package-lock.json').write_text('different lock')
   result=module.dedupe(root,True);self.assertEqual(result['identical_files'],0)

if __name__=='__main__':unittest.main()
