"""Local-only wiring tests, with fake profiles and no cloud or program access."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

spec=importlib.util.spec_from_file_location('map_bundle',Path(__file__).with_name('internet_map_bundle.py'))
bundle=importlib.util.module_from_spec(spec);spec.loader.exec_module(bundle)


class BundleTests(unittest.TestCase):
    def setUp(self):
        patcher=patch.object(bundle,'install_watchdog');patcher.start();self.addCleanup(patcher.stop)

    def test_repair_skips_different_controller(self):
        with tempfile.TemporaryDirectory() as folder:
            root,repo,cnc=self.fixture(folder)
            support=root/'support';support.mkdir();(support/'config.json').write_text(json.dumps({'controller':'other','ssh_config':'other'}))
            with patch.object(bundle,'SUPPORT',support),patch.object(bundle,'module') as load:
                self.assertEqual(bundle.repair_once(cnc),'controller-mismatch')
                load.assert_not_called()

    def test_standalone_repair_does_not_require_cnc_profile(self):
        import io
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);support=root/'support';support.mkdir()
            (support/'config.json').write_text(json.dumps({'standalone':True,'local_port':13501}))
            opener=MagicMock();opener.open.return_value=io.BytesIO(b'{"items":[]}')
            with patch.object(bundle,'SUPPORT',support),patch.object(bundle.urllib.request,'build_opener',return_value=opener):
                self.assertEqual(bundle.repair_once(root/'missing-cnc.json'),'healthy')

    def test_repair_reconnects_owned_tunnel_and_checks_response(self):
        import io
        from unittest.mock import MagicMock
        with tempfile.TemporaryDirectory() as folder:
            root,repo,cnc=self.fixture(folder)
            support=root/'support';support.mkdir()
            cfg=json.loads(cnc.read_text());cfg.update(controller=cfg['ssh_alias'],local_port=13501,repo=str(repo))
            (support/'config.json').write_text(json.dumps(cfg))
            opener=MagicMock();opener.open.side_effect=[OSError('disconnected'),io.BytesIO(b'{"items":[]}')]
            with patch.object(bundle,'SUPPORT',support),patch.object(bundle.urllib.request,'build_opener',return_value=opener),patch.object(bundle,'module') as load:
                self.assertEqual(bundle.repair_once(cnc),'recovered')
                self.assertEqual(load.return_value.tunnel.call_count,2)
                self.assertEqual(load.return_value.tunnel.call_args_list[0].kwargs,{'stop':True})

    def fixture(self,folder):
        root=Path(folder);repo=root/'Internet Map';(repo/'infra').mkdir(parents=True)
        (repo/'infra/internet_map_manager.py').write_text('import json\nfrom pathlib import Path\ndef save(path,value):\n path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(value));path.chmod(0o600)\ndef tunnel(cfg,stop=False): pass\n')
        state=root/'deployment';state.mkdir();(state/'ssh_config').write_text('Host controller\n HostName 203.0.113.1\n')
        (state/'state.json').write_text(json.dumps({'nodes':{'worker-'+str(n):{'name':'cnc-do-worker-'+str(n)} for n in range(1,8)}}))
        cnc=root/'cnc.json';cnc.write_text(json.dumps({'repo':str(root/'cnc'),'ssh_config':str(state/'ssh_config'),'ssh_alias':'controller','local_port':8120}))
        return root,repo,cnc

    def test_profile_uses_same_controller_and_seven_workers(self):
        with tempfile.TemporaryDirectory() as folder:
            root,repo,cnc=self.fixture(folder)
            with patch.object(bundle,'SUPPORT',root/'support'),patch.object(bundle,'sync_links'):
                _,profile=bundle.wire(cnc,repo)
                data=json.loads(profile.read_text())
                self.assertEqual(data['controller'],'controller');self.assertEqual(len(data['workers']),7)
                self.assertEqual(data['cnc_manager_config'],str(cnc.resolve()));self.assertEqual(profile.stat().st_mode & 0o777,0o600)

    def test_shortcut_calls_existing_manager_with_pinned_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            root,repo,cnc=self.fixture(folder)
            with patch.object(bundle,'SUPPORT',root/'support'),patch.object(bundle,'sync_links'),patch.object(bundle.subprocess,'run') as run:
                bundle.run(cnc,'menu',True,repo)
                command=run.call_args.args[0]
                self.assertEqual(command[-1],'menu');self.assertIn('--no-browser',command)
                self.assertIn(str((repo/'infra/internet_map_manager.py').resolve()),command)

    def test_shortcut_preserves_explicit_standalone_controller(self):
        with tempfile.TemporaryDirectory() as folder:
            root,repo,cnc=self.fixture(folder);support=root/'support';support.mkdir()
            profile=support/'config.json';profile.write_text(json.dumps({'standalone':True,'repo':str(repo),'controller':'map-controller'}))
            with patch.object(bundle,'SUPPORT',support),patch.object(bundle,'wire') as wire,patch.object(bundle.subprocess,'run') as run:
                bundle.run(cnc,'menu',True)
                wire.assert_not_called();self.assertIn(str(profile),run.call_args.args[0])

    def test_server_links_follow_profile_ports(self):
        from types import SimpleNamespace
        cnc={'ssh_alias':'controller','ssh_config':'/private/ssh_config','local_port':8127}
        with patch.object(bundle.subprocess,'run',return_value=SimpleNamespace(returncode=0)) as run:
            bundle.sync_links(cnc,{'local_port':13509})
            links=json.loads(run.call_args.kwargs['input'])
            self.assertEqual(links['CNC_DASHBOARD_URL'],'http://localhost:8127/dashboard')
            self.assertEqual(links['CNC_INTERNET_MAP_URL'],'http://127.0.0.1:13509/')

    def test_invalid_controller_is_rejected_before_ssh(self):
        with patch.object(bundle.subprocess,'run') as run,self.assertRaises(ValueError):
            bundle.sync_links({'ssh_alias':'-oBad','local_port':8120},{'local_port':13501})
        run.assert_not_called()


if __name__=='__main__':unittest.main()
