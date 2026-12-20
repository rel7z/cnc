import contextlib,importlib.util,io,json,os,shutil,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
spec=importlib.util.spec_from_file_location('worker_fleet',Path(__file__).with_name('worker_fleet.py'));fleet=importlib.util.module_from_spec(spec);spec.loader.exec_module(fleet)

class FileDistributionTests(unittest.TestCase):
 def test_equal_split_preserves_all_bytes_including_final_line(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);source=root/'input.txt';original='a\né\nthird\nfourth\nlast'.encode();source.write_bytes(original)
   parts=fleet.split_file(source,3,root)
   self.assertEqual(b''.join(p.read_bytes() for p in parts),original)
   self.assertEqual([len(p.read_bytes().splitlines()) for p in parts],[2,2,1])
 def test_more_workers_than_lines_retains_empty_parts(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);source=root/'a';source.write_bytes(b'a\nb')
   parts=fleet.split_file(source,4,root);self.assertEqual([p.read_bytes() for p in parts],[b'a\n',b'b',b'',b''])
 def test_commit_persists_stable_file_and_backup_after_staging_cleanup(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);target=root/'x.txt';target.write_bytes(b'previous')
   job='a'*32;temp=root/('.cnc-upload-'+job+'.part');temp.write_bytes(b'new input\n')
   proof=fleet.commit_upload({'filename':'x.txt','job':job,'sha256':fleet.digest(temp)},root)
   self.assertFalse(temp.exists());self.assertEqual(target.read_bytes(),b'new input\n')
   self.assertEqual(Path(proof['backup']).read_bytes(),b'previous')
   self.assertEqual(proof['sha256'],fleet.digest(target));self.assertEqual(target.stat().st_mode&0o777,0o600)
 def test_corrupt_upload_does_not_replace_previous_input(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);(root/'x.txt').write_bytes(b'keep');job='b'*32;(root/('.cnc-upload-'+job+'.part')).write_bytes(b'corrupt')
   with self.assertRaisesRegex(ValueError,'checksum'):fleet.commit_upload({'filename':'x.txt','job':job,'sha256':'0'*64},root)
   self.assertEqual((root/'x.txt').read_bytes(),b'keep')
 def test_symlink_and_traversal_are_refused(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);outside=root/'outside';outside.write_bytes(b'private');(root/'x.txt').symlink_to(outside)
   with self.assertRaisesRegex(ValueError,'Symlink'):fleet.commit_upload({'filename':'x.txt','job':'c'*32,'sha256':'0'*64},root)
   for name in ['../x','/tmp/x','..','x\ny']:
    with self.assertRaises(ValueError):fleet.commit_upload({'filename':name,'job':'c'*32,'sha256':'0'*64},root)
   self.assertEqual(outside.read_bytes(),b'private')
 def test_partial_failure_then_resume_rechecks_and_skips_successful_workers(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);source=root/'x.txt';source.write_bytes(b'one\ntwo\nthree\nfour\nfive')
   workers=[{'alias':name} for name in ('w1','w2','w3')];profile={'ssh_config':'fixture','workers':workers};failed={'w3'};uploads=[]
   homes={w['alias']:root/w['alias'] for w in workers}
   for home in homes.values():home.mkdir()
   def copy(args,*unused):
    worker=args[-1].split(':',1)[0]
    if worker in failed:return 255,'','fixture offline'
    shutil.copyfile(args[-2],homes[worker]/Path(args[-1].split(':',1)[1]).name);uploads.append(worker);return 0,'',''
   def remote(profile,worker,command,timeout=30):
    home=homes[worker['alias']]
    if command.startswith('sha256sum'):
     target=home/'x.txt'
     if not target.exists():raise RuntimeError('missing')
     return fleet.digest(target)+'  /root/x.txt'
    import shlex
    payload=json.loads(shlex.split(command)[-1]);proof=fleet.commit_upload(payload,home);proof['path']='/root/x.txt';return json.dumps(proof)
   with patch.object(fleet,'bounded_command',side_effect=copy),patch.object(fleet,'remote',side_effect=remote),contextlib.redirect_stdout(io.StringIO()):
    self.assertFalse(fleet.distribute(profile,workers,source,True,root/'jobs'))
    job=next((root/'jobs').iterdir()).name;failed.clear()
    self.assertTrue(fleet.distribute(profile,workers,None,False,root/'jobs',job))
   self.assertEqual(uploads.count('w1'),1);self.assertEqual(uploads.count('w2'),1);self.assertEqual(uploads.count('w3'),1)
   self.assertEqual(b''.join((homes[w['alias']]/'x.txt').read_bytes() for w in workers),source.read_bytes())
   self.assertEqual((root/'jobs'/job/'job.json').stat().st_mode&0o777,0o600)
 def test_embedded_remote_code_has_same_persistence_behavior(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);job='f'*32;temp=root/('.cnc-upload-'+job+'.part');temp.write_bytes(b'payload')
   payload={'filename':'payload.txt','job':job,'sha256':fleet.digest(temp)}
   code=fleet.REMOTE_COMMIT.replace('commit_upload(json.loads(sys.argv[1]))','commit_upload(json.loads(sys.argv[1]),root=Path('+repr(str(root))+'))')
   with patch('sys.argv',['remote',json.dumps(payload)]),contextlib.redirect_stdout(io.StringIO()) as output:exec(compile(code,'remote-commit','exec'),{})
   self.assertEqual(json.loads(output.getvalue())['sha256'],fleet.digest(root/'payload.txt'))
 def test_termius_exports_no_password_or_key_bytes(self):
  with tempfile.TemporaryDirectory() as d:
   profile={'workers':[{'alias':'worker-1','address':'203.0.113.1','username':'root','port':22,'identity_file':'/private/key path'}]}
   with contextlib.redirect_stdout(io.StringIO()):fleet.export_termius(profile,d)
   import csv as csv_reader
   with (Path(d)/'cnc-workers.csv').open(newline='') as stream:
    rows=csv_reader.DictReader(stream)
    self.assertEqual(rows.fieldnames,['Groups','Label','Tags','Hostname/IP','Protocol','Port','Username','Password'])
    records=list(rows)
   self.assertEqual(records,[{'Groups':'CNC Workers','Label':'worker-1','Tags':'','Hostname/IP':'203.0.113.1','Protocol':'ssh','Port':'22','Username':'root','Password':''}])
   securecrt=(Path(d)/'cnc-workers-securecrt.csv').read_text();self.assertIn('session_name,hostname,protocol,port,username,folder,emulation',securecrt);self.assertIn('SSH2',securecrt);self.assertNotIn('password',securecrt.lower())
   self.assertIn('IdentityFile "/private/key path"',(Path(d)/'cnc-workers.sshconfig').read_text())

if __name__=='__main__':unittest.main()
