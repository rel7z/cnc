import contextlib, io, json, shutil, subprocess, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import worker_app as app
import worker_drive as drive
import worker_fleet as fleet
import worker_fleet_do as cloud
import worker_snmp as snmp
import package_workers as package

class AppTests(unittest.TestCase):
    def config(self,root,count=10):
        watch=root/'watch.json';watch.write_text(json.dumps({'sources':[{'directory':'/root/hasil','include':['*.txt']}]}))
        deploy=root/'deploy.json';deploy.write_text(json.dumps({'count':count,'region':'sgp1','size':'s-4vcpu-8gb','fleet':'test','drive':True,'monitoring':False,'watch_file':'watch.json'}))
        return deploy
    def test_preview_does_not_request_credentials_or_mutate_servers(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);config=self.config(root)
            with patch.object(app,'SUPPORT',root/'private'),patch.object(app,'ensure_token') as token,patch.object(app,'ssh_key') as key,patch.object(app.subprocess,'run') as run,contextlib.redirect_stdout(io.StringIO()):app.deploy(config,True)
            token.assert_not_called();key.assert_not_called();run.assert_not_called()
    def test_plan_rejects_invalid_or_mismatched_existing_fleet(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);config=self.config(root);private=root/'private';(private/'fleet-states').mkdir(parents=True)
            (private/'fleet-states/test.json').write_text(json.dumps({'count':2,'region':'sgp1','size':'s-4vcpu-8gb'}))
            with patch.object(app,'SUPPORT',private),self.assertRaisesRegex(ValueError,'Saved fleet differs'):app.deployment(config)
            config.write_text(json.dumps({'count':100,'watch_file':'watch.json'}))
            with self.assertRaises(ValueError):app.deployment(config)
    def test_deploy_applies_project_watch_settings_and_restores_drive(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);config=self.config(root,3);private=root/'private';private.mkdir();google=root/'google.json';google.write_text('{}');settings=private/'drive.json';settings.write_text(json.dumps({'profile':str(google)}))
            data=json.loads(config.read_text());data['monitoring']=True;config.write_text(json.dumps(data));events=[]
            with patch.object(app,'SUPPORT',private),patch.object(drive,'SETTINGS',settings),patch.object(drive,'WATCH_SETTINGS',private/'watch.json'),patch.object(drive,'refresh') as refresh,patch.object(app.shutil,'which',return_value='/usr/bin/rclone'),patch.object(app,'ensure_token',return_value=root/'token'),patch.object(app,'ssh_key',return_value=root/'key'),patch.object(cloud,'DigitalOcean') as api,patch.object(cloud,'provision',return_value={'nodes':[{}, {}, {}]}) as provision,patch.object(fleet,'profile',return_value={'workers':[]}),patch.object(drive,'protect_service'),patch.object(drive,'verify_drive_dummy'),patch.object(app,'monitoring_ready') as dashboard,patch.object(drive,'restore_if_enabled',side_effect=lambda *a,**k:events.append('drive')) as restore,patch.object(snmp,'ensure_client'),patch.object(snmp,'install_fleet',side_effect=lambda *a,**k:events.append('snmp')) as monitoring,patch.object(drive,'install_settings_watcher') as install_watcher,contextlib.redirect_stdout(io.StringIO()):
                app.deploy(config)
            self.assertEqual(events,['drive','snmp']);self.assertFalse(provision.call_args.kwargs['monitoring']);monitoring.assert_called_once_with({'workers':[]});dashboard.assert_called_once_with({'workers':[]})
            install_watcher.assert_called_once_with(str((root/'watch.json').resolve()),private/'workers.json')
            refresh.assert_called_once();self.assertEqual(provision.call_args.args[3:],(3,'sgp1','s-4vcpu-8gb'));restore.assert_called_once_with({'workers':[]},update_watch=True)
            self.assertEqual(json.loads((private/'watch.json').read_text())['sources'][0]['directory'],'/root/hasil')
    def test_package_is_self_contained_and_preserves_edited_json(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);target=root/'CNC Workers';target.mkdir();custom={'count':1};(target/'deploy.json').write_text(json.dumps(custom))
            package.build(app.ROOT,target)
            self.assertEqual(json.loads((target/'deploy.json').read_text()),custom)
            self.assertEqual({p.name for p in target.iterdir()},set(package.ROOT_FILES)|{'infra','README.md','.gitignore'})
            self.assertEqual({p.name for p in (target/'infra').iterdir()},set(package.MODULES))
            self.assertTrue((target/'Deploy.command').stat().st_mode&0o100)
    @unittest.skipUnless(shutil.which('zsh'),'zsh unavailable')
    def test_desktop_launcher_from_another_directory(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);target=root/'CNC Workers';package.build(app.ROOT,target);shortcut=root/'shortcut.command';shortcut.symlink_to(target/'CNC Workers.command')
            result=subprocess.run(['zsh',str(shortcut)],input='0\n',capture_output=True,text=True,cwd='/tmp',timeout=20)
            self.assertEqual(result.returncode,0,result.stderr);self.assertIn('CNC Workers',result.stdout)

if __name__=='__main__':unittest.main()
