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
    def fixture(self,folder):
        root=Path(folder);repo=root/'Internet Map';(repo/'infra').mkdir(parents=True)
        (repo/'infra/internet_map_manager.py').write_text('import json\nfrom pathlib import Path\ndef save(path,value):\n path.parent.mkdir(parents=True,exist_ok=True);path.write_text(json.dumps(value));path.chmod(0o600)\ndef tunnel(cfg,stop=False): pass\n')
        state=root/'deployment';state.mkdir();(state/'ssh_config').write_text('Host controller\n HostName 203.0.113.1\n')
        (state/'state.json').write_text(json.dumps({'nodes':{'worker-'+str(n):{'name':'cnc-do-worker-'+str(n)} for n in range(1,8)}}))
        cnc=root/'cnc.json';cnc.write_text(json.dumps({'repo':str(root/'cnc'),'ssh_config':str(state/'ssh_config'),'ssh_alias':'controller'}))
        return root,repo,cnc

    def test_profile_uses_same_controller_and_seven_workers(self):
        with tempfile.TemporaryDirectory() as folder:
            root,repo,cnc=self.fixture(folder)
            with patch.object(bundle,'SUPPORT',root/'support'):
                _,profile=bundle.wire(cnc,repo)
                data=json.loads(profile.read_text())
                self.assertEqual(data['controller'],'controller');self.assertEqual(len(data['workers']),7)
                self.assertEqual(data['cnc_manager_config'],str(cnc.resolve()));self.assertEqual(profile.stat().st_mode & 0o777,0o600)

    def test_shortcut_calls_existing_manager_with_pinned_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            root,repo,cnc=self.fixture(folder)
            with patch.object(bundle,'SUPPORT',root/'support'),patch.object(bundle.subprocess,'run') as run:
                bundle.run(cnc,'menu',True,repo)
                command=run.call_args.args[0]
                self.assertEqual(command[-1],'menu');self.assertIn('--no-browser',command)
                self.assertIn(str((repo/'infra/internet_map_manager.py').resolve()),command)


if __name__=='__main__':unittest.main()
