import configparser, contextlib, hashlib, io, json, os, shlex, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
import worker_drive as drive
import worker_drive_agent as agent

class DriveTests(unittest.TestCase):
    def setUp(self):
        # Never let worker_settings consult the owner's real defaults.
        self.private=tempfile.TemporaryDirectory();self.addCleanup(self.private.cleanup)
        patcher=patch.object(drive,'WATCH_SETTINGS',Path(self.private.name)/'watch.json');patcher.start();self.addCleanup(patcher.stop)
        ssh=patch.object(drive,'SSH_SETTINGS',Path(self.private.name)/'drive-ssh.json');ssh.start();self.addCleanup(ssh.stop)

    def test_drive_jump_routes_target_but_not_jump_host_and_keeps_host_checks(self):
        inventory={'fleet_id':'dummy-fleet','ssh_config':'/dummy path/ssh_config','workers':[{'alias':'worker-01'},{'alias':'worker-02'}]}
        with contextlib.redirect_stdout(io.StringIO()):drive.set_jump_host(inventory,'worker-02')
        target=drive.drive_options(inventory,inventory['workers'][0])
        proxy=next(x.partition('=')[2] for x in target if x.startswith('ProxyCommand='))
        command=shlex.split(proxy)
        self.assertEqual(command[command.index('-F')+1],'/dummy path/ssh_config')
        self.assertEqual(command[-3:],['-W','[%h]:%p','worker-02'])
        self.assertIn('StrictHostKeyChecking=yes',command);self.assertIn('StrictHostKeyChecking=yes',target)
        self.assertIn('ConnectTimeout=30',target)
        self.assertFalse(any(x.startswith('ProxyCommand=') for x in drive.drive_options(inventory,inventory['workers'][1])))
        newer=dict(inventory,fleet_id='another-fleet')
        self.assertFalse(any(x.startswith('ProxyCommand=') for x in drive.drive_options(newer,newer['workers'][0])))

    def test_drive_jump_can_be_disabled_and_rejects_unknown_worker(self):
        inventory={'fleet_id':'dummy-fleet','ssh_config':'/dummy/config','workers':[{'alias':'worker-01'}]}
        with self.assertRaises(ValueError):drive.set_jump_host(inventory,'unknown')
        with contextlib.redirect_stdout(io.StringIO()):drive.set_jump_host(inventory,'none')
        self.assertFalse(any(x.startswith('ProxyCommand=') for x in drive.drive_options(inventory,inventory['workers'][0])))

    def test_watcher_route_reload_preserves_remote_edits_until_next_json_save(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'watch.json';spec={'sources':[{'directory':str(Path(d)/'unopened'),'include':['*.txt']}]}
            path.write_text(json.dumps(spec));calls=[];polls=[0]
            def sleep(seconds):
                polls[0]+=1
                if polls[0]==1:
                    spec['sources'][0]['include']=['next-*.txt'];path.write_text(json.dumps(spec))
                if polls[0]==3:raise StopIteration()
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(StopIteration):drive.watch_settings({},path,lambda inventory,watch:calls.append(watch),sleep,skip_initial=True)
            self.assertEqual(len(calls),1)
            self.assertEqual(calls[0]['sources'][0]['include'],['next-*.txt'])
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

    def test_live_reload_interrupts_upload_and_idle_using_only_dummy_sources(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);cfg=self.fixture(root)
            source=root/'files/wordpress.txt';trace=root/'trace';started=root/'started'
            fake=root/'fake-rclone'
            fake.write_text('#!'+sys.executable+'\nimport sys,time\nfrom pathlib import Path\n'
                +'target=sys.argv[sys.argv.index("copyto")+2]\n'
                +'if target.endswith("/old.txt"):\n Path('+repr(str(started))+').write_text("started")\n time.sleep(30)\n'
                +'with Path('+repr(str(trace))+').open("a") as out:out.write(target+"\\n")\n')
            fake.chmod(0o700);cfg['rclone']=str(fake)
            cfg['sources'][0]['rename']={'wordpress.txt':'old.txt'}
            path=root/'worker.json';agent.atomic_json(path,cfg)
            def wait_for(predicate):
                deadline=time.monotonic()+8
                while time.monotonic()<deadline:
                    if predicate():return
                    time.sleep(0.05)
                self.fail('Dummy uploader did not observe configuration change')
            with (root/'log').open('w') as log:
                process=subprocess.Popen([sys.executable,agent.__file__,'--config',str(path)],stdout=log,stderr=log)
                try:
                    wait_for(started.exists)
                    cfg['sources'][0]['rename']={'wordpress.txt':'new.txt'}
                    agent.atomic_json(path,cfg)
                    wait_for(lambda:trace.exists() and '/new.txt' in trace.read_text())
                    wait_for(lambda:(root/'state/status.json').exists())
                    # Change the watched directory, include/exclude, destination,
                    # prefix and name during the normal 60-second idle.
                    next_dir=root/'next-dummy';next_dir.mkdir()
                    next_file=next_dir/'next.txt';next_file.write_text('dummy second source\n');os.utime(next_file,(time.time()-10,)*2)
                    cfg.update(remote_path='new-worker',drive_folder_id='DUMMY_FOLDER')
                    cfg['sources']=[{'directory':str(next_dir),'include':['*.txt'],'exclude':['skip.txt'],'prefix':'new-prefix','rename':{'next.txt':'final.txt'}}]
                    agent.atomic_json(path,cfg)
                    wait_for(lambda:'cnc:new-worker/new-prefix/final.txt' in trace.read_text())
                    wait_for(lambda:not list((root/'state').glob('upload-*')))
                    self.assertNotIn('/old.txt',trace.read_text())
                    self.assertEqual(source.read_text(),'https://example.com/\n')
                    self.assertEqual(next_file.read_text(),'dummy second source\n')
                finally:
                    process.terminate();process.wait(timeout=8)

    def test_deployment_dummy_verifier_uses_temporary_sources(self):
        exec(compile(drive.DUMMY_VERIFY,'dummy-verification','exec'),{'q':Path(agent.__file__)})

    def test_partial_json_keeps_last_good_configuration(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'worker.json';cfg={'sources':[]}
            path.write_text('{')
            self.assertFalse(agent.configuration_changed(path,cfg))
            path.write_text(json.dumps(cfg));self.assertFalse(agent.configuration_changed(path,cfg))
            path.write_text(json.dumps({'sources':[{'directory':'/dummy'}]}));self.assertTrue(agent.configuration_changed(path,cfg))

    def test_watch_retry_and_stable_save_without_opening_sources(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'watch.json'
            # This directory deliberately does not exist; only JSON is opened.
            path.write_text(json.dumps({'sources':[{'directory':str(Path(d)/'never-opened'),'include':['*.txt']}]}))
            clock=[0];calls=[]
            def apply(inventory,watch):
                calls.append(clock[0])
                if len(calls)==1:raise RuntimeError('offline dummy worker')
            def sleep(seconds):
                if len(calls)==2:raise StopIteration()
                clock[0]+=seconds
            with patch.object(drive.time,'monotonic',side_effect=lambda:clock[0]),contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(StopIteration):drive.watch_settings({},path,apply,sleep)
            self.assertEqual(calls,[2,32])

    def test_code_only_patch_retains_rollback_and_verifies_installed_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);program=root/'opt/worker_drive_agent.py';program.parent.mkdir();program.write_text('old source')
            script=drive.PATCH_AGENT.replace('/opt/cnc-drive/worker_drive_agent.py',str(program)).replace('/etc/cnc-drive/backups',str(root/'backups'))
            payload={'agent':'new source','sha256':hashlib.sha256(b'new source').hexdigest(),'verify':'pass'}
            with patch.object(sys,'stdin',io.StringIO(json.dumps(payload))),patch.object(subprocess,'run') as run,contextlib.redirect_stdout(io.StringIO()) as out:
                exec(compile(script,'dummy-install','exec'),{})
            proof=json.loads(out.getvalue());self.assertEqual(proof['sha256'],payload['sha256'])
            self.assertEqual(program.read_text(),'new source')
            self.assertEqual((Path(proof['backup'])/program.name).read_text(),'old source')
            self.assertEqual(run.call_args_list[0].args[0],['systemctl','restart','cnc-drive.service'])

    def test_code_patch_rolls_back_if_restart_fails(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);program=root/'opt/worker_drive_agent.py';program.parent.mkdir();program.write_text('old source')
            script=drive.PATCH_AGENT.replace('/opt/cnc-drive/worker_drive_agent.py',str(program)).replace('/etc/cnc-drive/backups',str(root/'backups'))
            payload={'agent':'new source','sha256':hashlib.sha256(b'new source').hexdigest(),'verify':'pass'}
            with patch.object(sys,'stdin',io.StringIO(json.dumps(payload))),patch.object(subprocess,'run',side_effect=[subprocess.CalledProcessError(1,'restart'),None]):
                with self.assertRaises(subprocess.CalledProcessError):exec(compile(script,'dummy-install','exec'),{})
            self.assertEqual(program.read_text(),'old source')

    def test_combiner_patch_can_install_missing_module_without_provisioning(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);program=root/'opt/worker_drive_combine.py';program.parent.mkdir()
            script=drive.PATCH_COMBINER.replace('/opt/cnc-drive/worker_drive_combine.py',str(program)).replace('/etc/cnc-drive/backups',str(root/'backups'))
            data='def cycle(config): return {"status":"dummy"}\n'
            payload={'agent':data,'sha256':hashlib.sha256(data.encode()).hexdigest()}
            with patch.object(sys,'stdin',io.StringIO(json.dumps(payload))),patch.object(subprocess,'run') as run,contextlib.redirect_stdout(io.StringIO()) as out:
                exec(compile(script,'dummy-combiner-install','exec'),{})
            result=json.loads(out.getvalue());self.assertTrue(result['combiner_installed'])
            self.assertEqual(program.read_text(),data)
            self.assertFalse(json.loads((Path(result['backup'])/'rollback.json').read_text())['previous_file'])
            self.assertEqual(run.call_args_list[0].args[0],['systemctl','restart','cnc-drive.service'])

    def test_settings_apply_preserves_credentials_and_unrelated_config(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);path=root/'worker.json'
            original={'destination':'dummy-target','drive_folder_id':'DUMMY','rclone_config':'/dummy/credentials','unrelated':42}
            path.write_text(json.dumps(original))
            watch={'sources':[{'directory':str(root/'unopened-dummy'),'include':['*.txt']}],'combine':{'enabled':False}}
            payload={'watch':watch,'sha256':hashlib.sha256(json.dumps(watch,sort_keys=True).encode()).hexdigest(),'worker_alias':'dummy-worker-01','workers':['dummy-worker-01','dummy-worker-02']}
            script=drive.UPDATE_WATCH.replace('/etc/cnc-drive/worker.json',str(path))
            with patch.object(sys,'stdin',io.StringIO(json.dumps(payload))),contextlib.redirect_stdout(io.StringIO()) as out:exec(compile(script,'dummy-settings','exec'),{})
            self.assertTrue(json.loads(out.getvalue())['applied'])
            self.assertEqual(json.loads(path.read_text()),dict(original,**watch,worker_alias='dummy-worker-01',workers=['dummy-worker-01','dummy-worker-02']))
            self.assertEqual(json.loads(next((root/'backups').glob('*/worker.json')).read_text()),original)

    def test_oauth_client_secret_is_written_as_rclone_string_option(self):
        saved={'client_id':'dummy-client','client_secret':'dummy-raw-secret%with-symbols','parent_folder_id':'DUMMY_ROOT'}
        token={'access_token':'dummy-access','refresh_token':'dummy-refresh','expiry':'2000-01-01T00:00:00Z'}
        with patch.object(subprocess,'run') as run:
            text=drive.rclone_config(saved,token)
        run.assert_not_called()
        parsed=configparser.ConfigParser(interpolation=None);parsed.read_string(text)
        self.assertEqual(parsed['cnc']['client_secret'],saved['client_secret'])
        self.assertEqual(parsed['cnc']['root_folder_id'],'DUMMY_ROOT')
        self.assertEqual(json.loads(parsed['cnc']['token']),token)

    def test_credential_repair_retains_remote_settings_and_private_backup(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);path=root/'rclone.conf'
            path.write_text('[cnc]\ntype = drive\nroot_folder_id = DUMMY_ROOT\nteam_drive = DUMMY_TEAM\nclient_id = old-client\nclient_secret = wrong-format\ntoken = {}\n\n[other]\ntype = local\n')
            original=path.read_text()
            credentials={'client_id':'dummy-client','client_secret':'dummy-secret','token':json.dumps({'access_token':'dummy-access'})}
            payload={'credentials':credentials,'sha256':hashlib.sha256(json.dumps(credentials,sort_keys=True).encode()).hexdigest()}
            script=drive.UPDATE_CREDENTIALS.replace('/etc/cnc-drive/rclone.conf',str(path))
            with patch.object(sys,'stdin',io.StringIO(json.dumps(payload))),patch.object(subprocess,'run'),contextlib.redirect_stdout(io.StringIO()) as out:
                exec(compile(script,'dummy-credentials','exec'),{})
            proof=json.loads(out.getvalue());self.assertTrue(proof['credentials_updated'])
            parsed=configparser.ConfigParser(interpolation=None);parsed.read(path)
            self.assertEqual(parsed['cnc']['root_folder_id'],'DUMMY_ROOT');self.assertEqual(parsed['cnc']['team_drive'],'DUMMY_TEAM')
            self.assertEqual(parsed['other']['type'],'local')
            for k,v in credentials.items():self.assertEqual(parsed['cnc'][k],v)
            self.assertEqual((Path(proof['backup'])/path.name).read_text(),original)
            self.assertEqual(path.stat().st_mode&0o777,0o600)
            self.assertNotIn('dummy-secret',out.getvalue())

if __name__=='__main__':unittest.main()
