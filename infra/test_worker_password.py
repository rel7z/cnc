import contextlib,csv,io,json,os,subprocess,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
import worker_fleet as fleet
import worker_password as password

class PasswordTests(unittest.TestCase):
 def test_askpass_and_options_require_password_without_public_keys(self):
  with tempfile.TemporaryDirectory() as d:
   p=Path(d)/'secret.json';p.write_text(json.dumps({'username':'root','password':'fixture-only'}));profile={'ssh_config':'fixture','password_file':str(p),'auth_mode':'password'}
   args=fleet.options(profile);self.assertIn('PubkeyAuthentication=no',args);self.assertIn('PreferredAuthentications=password',args);self.assertIn('BatchMode=no',args)
   env=fleet.environment(profile);self.assertEqual(env['CNC_WORKER_PASSWORD'],'fixture-only');self.assertEqual(env['SSH_ASKPASS_REQUIRE'],'force');self.assertNotIn('fixture-only',' '.join(args))
 def test_bootstrap_ignores_password_env_before_server_password_is_installed(self):
  with patch.dict(os.environ,{'CNC_WORKER_PASSWORD':'fixture-only'}):
   profile={'ssh_config':'fixture','auth_mode':'bootstrap'}
   self.assertNotIn('PubkeyAuthentication=no',fleet.options(profile));self.assertNotIn('CNC_WORKER_PASSWORD',fleet.environment(profile))
 def test_csv_matches_template_and_contains_saved_password(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);p=root/'secret.json';p.write_text(json.dumps({'username':'root','password':'fixture-only'}))
   profile={'password_file':str(p),'workers':[{'alias':'worker-01','username':'root','address':'203.0.113.1','port':22}]}
   with contextlib.redirect_stdout(io.StringIO()):fleet.export_termius(profile,root/'out')
   with (root/'out/cnc-workers.csv').open(newline='') as stream:
    reader=csv.DictReader(stream);self.assertEqual(reader.fieldnames,['Groups','Label','Tags','Hostname/IP','Protocol','Port','Username','Password']);row=next(reader)
   self.assertEqual(row['Username'],'root');self.assertEqual(row['Password'],'fixture-only');self.assertEqual(row['Protocol'],'ssh');self.assertEqual(row['Groups'],'CNC Workers Password');self.assertEqual((root/'out/cnc-workers.csv').stat().st_mode&0o777,0o600)
   ssh=(root/'out/cnc-workers.sshconfig').read_text();self.assertNotIn('IdentityFile',ssh);self.assertIn('PubkeyAuthentication no',ssh)
 def test_canary_does_not_switch_other_workers_to_unverified_password(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);p=root/'secret.json';p.write_text(json.dumps({'username':'root','password':'fixture-only'}));inventory={'ssh_config':'fixture','workers':[{'alias':'worker-01'},{'alias':'worker-02'}]}
   with patch.object(password,'SUPPORT',root),patch.object(password.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'{}','')),patch.object(password,'remote',return_value='CNC_PASSWORD_OK:root') as remote,contextlib.redirect_stdout(io.StringIO()):password.apply_fleet(inventory,p,inventory['workers'][:1])
   self.assertFalse((root/'workers.json').exists());self.assertIn('PubkeyAuthentication=no',fleet.options(remote.call_args.args[0]))
 def test_failed_password_proof_never_exports_ready_profile(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);p=root/'secret.json';p.write_text(json.dumps({'username':'root','password':'fixture-only'}));inventory={'ssh_config':'fixture','workers':[{'alias':'worker-01'}]}
   with patch.object(password,'SUPPORT',root),patch.object(password.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'{}','')),patch.object(password,'remote',side_effect=RuntimeError('password refused')),contextlib.redirect_stdout(io.StringIO()):
    with self.assertRaises(RuntimeError):password.apply_fleet(inventory,p)
   self.assertFalse((root/'workers.json').exists())
 def test_remote_script_compiles_and_uses_reload_not_restart(self):
  compile(password.INSTALL,'ssh-password-install','exec');self.assertIn("['systemctl','reload','ssh']",password.INSTALL);self.assertNotIn("['systemctl','restart'",password.INSTALL)

 def test_default_export_updates_desktop_csv_privately(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);(root/'Desktop').mkdir();p=root/'secret.json';p.write_text(json.dumps({'username':'root','password':'fixture-only'}))
   profile={'password_file':str(p),'workers':[{'alias':'worker-01','username':'root','address':'203.0.113.1','port':22}]}
   with patch.object(fleet.Path,'home',return_value=root),contextlib.redirect_stdout(io.StringIO()):fleet.export_termius(profile,root/'Downloads/CNC Workers')
   self.assertEqual((root/'Desktop/termius_import.csv').stat().st_mode&0o777,0o600)
   with (root/'Desktop/termius_import.csv').open() as stream:self.assertEqual(next(csv.DictReader(stream))['Password'],'fixture-only')

if __name__=='__main__':unittest.main()
