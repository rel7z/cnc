import contextlib, io, json, os, shutil, subprocess, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch
import worker_drive as drive
import worker_drive_agent as agent
import worker_drive_combine as combine
import worker_drive_watch as watch

class WatchTests(unittest.TestCase):
    def test_multiple_folders_exclusions_and_rename(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);a=root/'a';b=root/'b';a.mkdir();b.mkdir()
            (a/'x.txt').write_text('one');(a/'skip.tmp.txt').write_text('skip');(b/'y.txt').write_text('two')
            spec=watch.validate({'sources':[{'directory':str(a),'include':['*.txt'],'exclude':['*.tmp.txt'],'rename':{'x.txt':'apalah.txt'}},{'directory':str(b),'include':['*.txt'],'prefix':'other'}]})
            self.assertEqual([r for _,r in agent.candidates(spec)],['apalah.txt','other/y.txt'])
    def test_collision_is_detected_before_any_upload(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'a').mkdir();(root/'b').mkdir()
            for name in ['a','b']:(root/name/'x.txt').write_text(name)
            cfg={'sources':[{'directory':str(root/'a'),'include':['*.txt']},{'directory':str(root/'b'),'include':['*.txt']}]}
            with self.assertRaisesRegex(ValueError,'same Drive name'):list(agent.candidates(cfg))
    def test_rejects_unsafe_output_and_malformed_settings(self):
        for directory in ['relative','/root/../etc']:
            with self.assertRaises(ValueError):watch.validate({'sources':[{'directory':directory}]})
        for item in [{'prefix':'../outside'},{'rename':{'x.txt':'../x.txt'}},{'include':['sub/*.txt']}]:
            with self.assertRaises(ValueError):watch.validate({'sources':[dict(directory='/root/outputs',**item)]})
        with self.assertRaises(ValueError):watch.validate({'sources':[{'directory':'/root'}],'combine':{'enabled':True,'deduplicate':'yes'}})
    def test_configure_dry_run_never_connects_or_saves(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);config=root/'watch.json';config.write_text(json.dumps({'sources':[{'directory':'/root/hasil'}]}))
            args=['worker_drive.py','configure','--watch-file',str(config)]
            with patch('sys.argv',args),patch.object(drive,'profile',return_value={'workers':[{'alias':'cnc-worker-01'}]}),patch.object(drive,'private_json') as save,patch.object(drive,'restore_if_enabled') as restore,contextlib.redirect_stdout(io.StringIO()):drive.main()
            save.assert_not_called();restore.assert_not_called()

class CombineTests(unittest.TestCase):
    def test_preserves_all_lines_and_missing_final_newline(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);a=root/'a';b=root/'b';a.write_bytes(b'one\r\ntwo');b.write_bytes(b'two\nthree\n');target=root/'combined.txt'
            self.assertEqual(combine.combine_files([a,b],target),4)
            self.assertEqual(target.read_bytes(),b'one\ntwo\ntwo\nthree\n')
    def test_optional_dedup_is_disk_backed_and_deterministic(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);a=root/'a';b=root/'b';a.write_bytes(b'one\ntwo\n');b.write_bytes(b'two\nthree');target=root/'combined.txt'
            self.assertEqual(combine.combine_files([a,b],target,True),3);self.assertEqual(target.read_bytes(),b'one\ntwo\nthree\n')
            self.assertFalse(target.with_suffix('.txt.dedup.sqlite').exists())
    def test_nonpublisher_never_touches_drive(self):
        cfg={'worker_alias':'worker-02','combine':{'enabled':True,'publisher':'worker-01'}}
        with patch.object(combine.subprocess,'run') as run:
            self.assertEqual(combine.cycle(cfg)['status'],'another_worker_publishes');run.assert_not_called()
    def config(self,root):
        storage=root/'drive';storage.mkdir()
        for worker in ['worker-01','worker-02']:(storage/worker/'outputs').mkdir(parents=True)
        (storage/'worker-01/outputs/x.txt').write_text('one\ntwo')
        (storage/'worker-02/outputs/x.txt').write_text('two\nthree\n')
        conf=root/'rclone.conf';conf.write_text('[cnc]\ntype = alias\nremote = '+str(storage)+'\n')
        cfg={'rclone':shutil.which('rclone'),'rclone_config':str(conf),'state_root':str(root/'state'),'worker_alias':'worker-01','workers':['worker-01','worker-02'],'combine':{'enabled':True,'publisher':'worker-01','folder':'Combined','include':['*.txt'],'deduplicate':True}}
        return storage,cfg
    @unittest.skipUnless(shutil.which('rclone'),'rclone unavailable')
    def test_real_rclone_local_backend_merge_retry_and_remote_deletion(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);storage,cfg=self.config(root)
            result=combine.cycle(cfg);self.assertEqual(result['status'],'combined')
            output=storage/'Combined/x.txt';self.assertEqual(output.read_text(),'one\ntwo\nthree\n')
            output.unlink();combine.cycle(cfg);self.assertEqual(output.read_text(),'one\ntwo\nthree\n')
            (storage/'worker-02/outputs/x.txt').write_text('four\n');combine.cycle(cfg)
            self.assertEqual(output.read_text(),'one\ntwo\nfour\n')
            self.assertTrue((storage/'worker-01/outputs/x.txt').is_file())
    @unittest.skipUnless(shutil.which('rclone'),'rclone unavailable')
    def test_failed_worker_fetch_preserves_previous_combined_file(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);storage,cfg=self.config(root);(storage/'Combined').mkdir();(storage/'Combined/x.txt').write_text('previous\n')
            calls=[]
            def fail(args,**kwargs):
                calls.append(args)
                if 'cnc:worker-02' in args:return subprocess.CompletedProcess(args,1,'','fixture failure')
                return subprocess.run(args,**kwargs)
            with self.assertRaises(RuntimeError):combine.cycle(cfg,fail)
            self.assertFalse(any('copyto' in call for call in calls));self.assertEqual((storage/'Combined/x.txt').read_text(),'previous\n')

    @unittest.skipUnless(shutil.which('rclone'),'rclone unavailable')
    def test_empty_inputs_still_create_lowercase_combine_folder(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);storage,cfg=self.config(root)
            cfg['combine'].update(folder='combine',include=['missing-dummy.txt'])
            result=combine.cycle(cfg)
            self.assertEqual(result['status'],'combined');self.assertEqual(result['files'],[])
            self.assertTrue((storage/'combine').is_dir())

if __name__=='__main__':unittest.main()
