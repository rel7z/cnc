import importlib.util
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('im_manager',Path(__file__).resolve().parents[1]/'infra/internet_map_manager.py')
manager=importlib.util.module_from_spec(spec);spec.loader.exec_module(manager)


class ManagerTests(unittest.TestCase):
    def test_private_profile_and_reject_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            p=Path(directory)/'profile.json';manager.save(p,{'controller':'cnc-do-controller'})
            self.assertEqual(p.stat().st_mode&0o777,0o600)
            link=p.with_name('link.json');link.symlink_to(p)
            with self.assertRaises(manager.ManagerError):manager.save(link,{})

    def test_package_is_deterministic_excludes_secrets_and_protected_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);repo=root/'app';cnc=root/'cnc'
            for path,body in {'infra/install-get-controller.py':'# installer','get_control/server.py':'# server','get_engine/go.mod':'module test','web/package.json':'{}','web/.env.local':'SECRET','web/node_modules/x/a.js':'secret dependency','cnc/cnc-api/rest_targeted.go':'package cnc\n//go:embed static.txt\n','cnc/cnc-api/static.txt':'asset','cnc/processor/tools/private/program.go':'NEVER READ'}.items():
                target=(root/path if path.startswith('cnc/') else repo/path);target.parent.mkdir(parents=True,exist_ok=True);target.write_text(body)
            original=Path.read_text
            def guarded(path,*args,**kwargs):
                if '/processor/tools/' in str(path):raise AssertionError('Protected tool content accessed')
                return original(path,*args,**kwargs)
            with patch.object(Path,'read_text',guarded):
                a=root/'a.tar.gz';b=root/'b.tar.gz'
                da,_=manager.make_package(repo,cnc,a);db,_=manager.make_package(repo,cnc,b)
            self.assertEqual(da,db)
            with tarfile.open(a) as archive:names=archive.getnames()
            self.assertIn('cnc-source/cnc-api/static.txt',names)
            self.assertFalse(any('.env' in n or '/tools/' in n or 'node_modules' in n for n in names))

    def test_configuration_rejects_options_as_alias_and_port_collisions(self):
        with tempfile.TemporaryDirectory() as directory:
            p=Path(directory)/'profile.json';ssh=Path(directory)/'ssh';ssh.touch()
            p.write_text(json.dumps({'ssh_config':str(ssh),'controller':'host; id'}))
            with self.assertRaises(manager.ManagerError):manager.config(p)
            p.write_text(json.dumps({'ssh_config':str(ssh),'local_port':13501,'api_port':13501}))
            with self.assertRaises(manager.ManagerError):manager.config(p)

class ControllerLauncherTests(unittest.TestCase):
    def test_generated_remote_launcher_is_valid_and_runs_as_single_job(self):
        import ast,io,contextlib
        original_path=Path
        source=next(n.value for n in ast.walk(ast.parse(Path(manager.__file__).read_text())) if isinstance(n,ast.Constant) and isinstance(n.value,str) and 'launcher.write_text' in n.value)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);archive=root/'release.tar.gz'
            with tarfile.open(archive,'w:gz') as tar:
                for name in ['install-get-controller.py','install-durable-pipeline.py','release_components.py']:
                    data=b'# dummy installer\n';info=tarfile.TarInfo('infra/'+name);info.size=len(data);tar.addfile(info,io.BytesIO(data))
            import hashlib
            digest=hashlib.sha256(archive.read_bytes()).hexdigest()
            payload={'archive':str(archive),'sha256':digest,'standalone':False}
            def local_path(value,*args):
                value=str(value)
                if value.startswith('/var/tmp/internet-map-install-'):value=str(root/('install-'+digest[:20]))
                return original_path(value,*args)
            with patch('sys.stdin',io.StringIO(json.dumps(payload))),patch('pathlib.Path',side_effect=local_path),patch('subprocess.check_output',return_value='LoadState=not-found\nActiveState=inactive\nResult=success\n'),patch('subprocess.run') as run,contextlib.redirect_stdout(io.StringIO()):
                exec(compile(source,'remote-installer','exec'),{})
            launcher=root/('install-'+digest[:20])/'launch.py'
            compile(launcher.read_text(),'generated-launcher','exec')
            self.assertEqual(run.call_count,1)
            self.assertEqual(run.call_args.args[0][-1],str(launcher))
            self.assertIn('install-durable-pipeline.py',launcher.read_text())
    def test_old_profile_defaults_to_combined_and_standalone_is_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            profile=Path(directory)/'profile.json';ssh=Path(directory)/'ssh';ssh.touch()
            profile.write_text(json.dumps({'ssh_config':str(ssh),'standalone':True}))
            self.assertFalse(manager.config(profile)['standalone'])
            profile.write_text(json.dumps({'ssh_config':str(ssh),'deployment_mode':'standalone'}))
            self.assertTrue(manager.config(profile)['standalone'])
