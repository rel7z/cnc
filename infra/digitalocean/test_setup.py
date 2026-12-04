"""Offline tests for the DigitalOcean CNC Manager deployment entry point."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import cnc_manager as manager


class DeploymentMenuTest(unittest.TestCase):
    def response(self, request, timeout):
        if request.full_url.endswith('/account'):
            return io.BytesIO(json.dumps({'account':{'uuid':'test-account','status':'active'}}).encode())
        return io.BytesIO(json.dumps({'sizes':[{'slug':'s-4vcpu-8gb','available':True,'regions':['sgp1'],'price_monthly':48}]}).encode())

    def test_menu_dispatches_digitalocean_without_legacy_sync(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with patch.object(manager,'repo_path',return_value=root),patch.object(manager,'ask',return_value='digitalocean'),patch.object(manager,'deploy_digitalocean') as deploy,patch.object(manager,'sync_tools',side_effect=AssertionError('Private tools must not be synced')):
                manager.deploy(root/'manager.json',root,True)
                deploy.assert_called_once_with(root/'manager.json',root,True)

    def test_secret_stays_in_private_state_and_command_resumes_by_account(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);index=root/'.digitalocean/account-deployments.json';state=root/'.digitalocean/existing';state.mkdir(parents=True)
            index.write_text(json.dumps({'test-account':str(state)}))
            def setup(command, repo):
                self.assertEqual(command[command.index('--state')+1],state)
                self.assertNotIn('dummy-token',str(command))
                self.assertEqual((state/'token').read_text(),'dummy-token')
                self.assertEqual((state/'token').stat().st_mode & 0o777,0o600)
                (state/'setup-result.json').write_text(json.dumps({'ssh_config':'workers.conf','dashboard':'http://localhost:8120/dashboard','requires_google_consent':False}))
            with patch.dict(os.environ,{'DIGITALOCEAN_TOKEN':'dummy-token'}),patch.object(manager.OPENER,'open',side_effect=self.response),patch.object(manager,'ask',side_effect=['8','sgp1','DEPLOY']),patch.object(manager,'executable',return_value='tool'),patch.object(manager,'run_setup',side_effect=setup),patch.object(manager,'sync_tools',side_effect=AssertionError('Private tools must not be synced')):
                manager.deploy_digitalocean(root/'manager.json',root,True)

    def test_cancellation_does_not_save_token_or_provision(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with patch.dict(os.environ,{'DIGITALOCEAN_TOKEN':'dummy-token'}),patch.object(manager.OPENER,'open',side_effect=self.response),patch.object(manager,'ask',side_effect=['8','sgp1','cancel']),patch.object(manager,'run_setup') as run:
                manager.deploy_digitalocean(root/'manager.json',root,True)
                run.assert_not_called();self.assertFalse((root/'.digitalocean').exists())

    def test_resume_defaults_to_seven_workers_in_saved_account(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);state=root/'.digitalocean/saved';state.mkdir(parents=True)
            (state/'state.json').write_text(json.dumps({'nodes':{'worker-'+str(i):{} for i in range(1,8)}}))
            (root/'.digitalocean/account-deployments.json').write_text(json.dumps({'test-account':str(state)}))
            def ask(prompt, default=None):
                if prompt.startswith('Workers'):
                    self.assertEqual(default,7);return '7'
                if prompt.startswith('DigitalOcean region'):return 'sgp1'
                return 'cancel'
            with patch.dict(os.environ,{'DIGITALOCEAN_TOKEN':'dummy-token'}),patch.object(manager.OPENER,'open',side_effect=self.response),patch.object(manager,'ask',side_effect=ask),patch.object(manager,'run_setup') as run:
                manager.deploy_digitalocean(root/'manager.json',root,True);run.assert_not_called()


class LocalSSHTest(unittest.TestCase):
    def test_handoff_replaces_only_cnc_hosts_and_exports_workers_only(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location('do_setup',Path(__file__).with_name('setup.py'));module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as folder:
            home=Path(folder);state=home/'state';state.mkdir();(home/'.ssh').mkdir()
            nodes={'controller':{'name':'cnc-do-controller','public_ip':'203.0.113.10'},'worker-1':{'name':'cnc-do-worker-1','public_ip':'203.0.113.11'}}
            (state/'state.json').write_text(json.dumps({'cluster':'dummy','nodes':nodes}))
            (state/'known_hosts').write_text('203.0.113.11 ssh-ed25519 dummy\n')
            config=home/'.ssh/config';config.write_text('Host github.com\n  User git\nHost cnc-do-worker-1\n  HostName 192.0.2.1\nHost cnc-do-worker-8\n  HostName 192.0.2.8\n')
            known=home/'.ssh/known_hosts';known.write_text('github.com ssh-ed25519 git-key\n192.0.2.1 ssh-ed25519 obsolete\n203.0.113.11 ssh-ed25519 stale-host-key\n')
            identity=home/'source-key';identity.write_text('dummy-key')
            setup=module.Setup(state,1,'sgp1',home/'manager.json');setup.nodes=nodes
            with patch.object(Path,'home',return_value=home),patch.object(module.subprocess,'check_output',return_value='ssh-ed25519 dummy'):
                export=setup.local_ssh_handoff(identity)
            self.assertIn('Host github.com',config.read_text());self.assertIn('203.0.113.11',config.read_text());self.assertNotIn('192.0.2.1',known.read_text())
            self.assertNotIn('stale-host-key',known.read_text());self.assertNotIn('cnc-do-worker-8',config.read_text());self.assertIn('git-key',known.read_text());self.assertEqual(export.read_text().count('Host '),1);self.assertNotIn('cnc-do-controller',export.read_text())
            self.assertEqual(export.stat().st_mode & 0o777,0o600)

    def test_changed_count_is_rejected_before_cloud_provisioning(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location('do_setup_count',Path(__file__).with_name('setup.py'));module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);state=root/'state';state.mkdir()
            (state/'token').write_text('dummy-token')
            (state/'state.json').write_text(json.dumps({'cluster':'dummy','nodes':{'worker-'+str(i):{} for i in range(1,9)}}))
            with patch.object(module,'ROOT',root),patch.object(module.urllib.request,'urlopen',return_value=io.BytesIO(json.dumps({'account':{'uuid':'dummy','status':'active'}}).encode())):
                setup=module.Setup(state,7,'sgp1',root/'manager.json')
                with patch.object(setup,'run') as run,self.assertRaisesRegex(RuntimeError,'worker count differs'):
                    setup.execute(True)
                run.assert_not_called()


if __name__=='__main__':unittest.main()
