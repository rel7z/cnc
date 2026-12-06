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
