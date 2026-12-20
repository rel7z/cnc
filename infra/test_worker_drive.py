import contextlib, io, json, os, subprocess, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
import worker_drive as drive
import worker_drive_agent as agent

class DriveTests(unittest.TestCase):
    def fixture(self,root):
        source=root/'files';source.mkdir();(source/'wordpress.txt').write_text('https://example.com/\n');os.utime(source/'wordpress.txt',(time.time()-10,)*2)
        state=root/'state';state.mkdir();conf=root/'rclone.conf';conf.write_text('fixture')
        return {'rclone_config':str(conf),'state_root':str(state),'destination':'CNC Workers/fleet/worker-01','sources':[{'directory':str(source),'include':['wordpress.txt']}]}
    def test_upload_rechecks_remote_after_restart_without_deleting_input(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg=self.fixture(root);calls=[]
            def run(args,**kwargs):
                calls.append(args);self.assertEqual(Path(args[args.index('copyto')+1]).read_text(),'https://example.com/\n');return subprocess.CompletedProcess(args,0,'','')
            for _ in range(2):
                result=agent.cycle(cfg,run)
                self.assertEqual(result['status'],'connected');self.assertEqual(result['files'][0]['status'],'verified')
            self.assertEqual(len(calls),2);self.assertIn('--checksum',calls[0]);self.assertNotIn('sync',calls[0]);self.assertNotIn('delete',calls[0])
            self.assertTrue((root/'files/wordpress.txt').is_file());self.assertEqual(list((root/'state').glob('upload-*')),[])
    def test_allowlist_and_symlinks(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg=self.fixture(root);(root/'files/secret.txt').write_text('not authorized');(root/'files/link.txt').symlink_to(root/'files/secret.txt')
            cfg['sources'][0]['include']=['wordpress.txt','link.txt']
            self.assertEqual([p.name for p,_ in agent.candidates(cfg)],['wordpress.txt'])
    def test_changed_snapshot_is_not_uploaded(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg=self.fixture(root);source=root/'files/wordpress.txt'
            real=agent.shutil.copyfileobj
            def changing(a,b,*args):real(a,b,*args);source.write_text('changed')
            with patch.object(agent.shutil,'copyfileobj',side_effect=changing):self.assertIsNone(agent.snapshot(source,root/'state'))
            self.assertEqual(list((root/'state').glob('upload-*')),[])
    def test_authorization_failure_redacts_provider_output(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg=self.fixture(root)
            result=agent.cycle(cfg,lambda *a,**k:subprocess.CompletedProcess(a,1,'','invalid_grant PRIVATE_TOKEN'))
            self.assertEqual(result['status'],'needs_google_login');self.assertNotIn('PRIVATE_TOKEN',json.dumps(result))
    def test_missing_credentials_waits_without_running_rclone(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg=self.fixture(root);Path(cfg['rclone_config']).unlink()
            with patch.object(agent.subprocess,'run') as run:self.assertEqual(agent.cycle(cfg)['status'],'needs_google_login');run.assert_not_called()
    def test_restore_is_automatic_and_never_claims_missing_auth_ready(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);settings=root/'drive.json';google=root/'google.json';google.write_text('{}');settings.write_text(json.dumps({'enabled':True,'profile':str(google)}))
            with patch.object(drive,'SETTINGS',settings),patch.object(drive,'refresh',side_effect=RuntimeError('login required')),patch.object(drive,'deploy') as deploy:
                with self.assertRaises(RuntimeError):drive.restore_if_enabled({'workers':[]})
                deploy.assert_called_once_with({'workers':[]},None,None,update_watch=False)
    def test_worker_destinations_are_distinct(self):
        inventory={'fleet_id':'fleet'}
        one=drive.worker_settings(inventory,{'alias':'worker-01'});two=drive.worker_settings(inventory,{'alias':'worker-02'})
        self.assertNotEqual(one['destination'],two['destination']);self.assertIn('Restart=always',drive.UNIT);self.assertIn('WantedBy=multi-user.target',drive.UNIT)

    def test_folder_id_pins_shared_parent_and_preserves_worker_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg=self.fixture(root);cfg.update(drive_folder_id='FOLDER',remote_path='worker-01')
            calls=[]
            def run(args,**kwargs):calls.append(args);return subprocess.CompletedProcess(args,0,'','')
            agent.cycle(cfg,run)
            self.assertEqual(calls[0][calls[0].index('--drive-root-folder-id')+1],'FOLDER')
            self.assertIn('cnc:worker-01/wordpress.txt',calls[0])

if __name__=='__main__':unittest.main()
