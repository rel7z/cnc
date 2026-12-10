import importlib.util,json,tempfile,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch,Mock

spec=importlib.util.spec_from_file_location('unified',Path(__file__).parents[1]/'infra/unified_deploy.py')
u=importlib.util.module_from_spec(spec);spec.loader.exec_module(u)

class FakeBackend:
 def __init__(self,fail=None,authorized=True):self.calls=[];self.done=set();self.fail=fail;self.authorized=authorized
 def action(self,name):
  self.calls.append(name)
  if self.fail==name:raise RuntimeError('simulated interruption')
  self.done.add(name);return {'phase':name}
 def preflight(self):
  self.calls.append('preflight')
  if self.fail=='preflight':raise u.DeployError('DigitalOcean HTTP 401')
  return {'account_uuid':'dummy-account'}
 def cnc_ok(self):return 'cnc' in self.done
 def worker_artifacts_ok(self):return 'artifacts' in self.done
 def map_ok(self):return 'map' in self.done
 def workers_ok(self):return 'workers' in self.done
 def bootstrap(self):return self.action('cnc')
 def reconcile_workers(self):return self.action('artifacts')
 def storage_ok(self):return 'storage' in self.done
 def activate_storage(self):return self.action('storage')
 def handoff(self):return self.action('handoff')
 def map_controller(self):return self.action('map')
 def map_workers(self):return self.action('workers')
 def durable_inputs(self):return self.action('inputs')
 def inputs_ok(self):return 'inputs' in self.done
 def drive(self):self.calls.append('drive');return {'authorized':self.authorized,'requires_google_consent':not self.authorized}

class UnifiedTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
  self.cfg={'repo':str(self.root),'cnc_repo':str(self.root),'controller':'dummy','fleet_state_dir':str(self.root/'fleet')}
  self.manager=SimpleNamespace(make_package=Mock(return_value=('a'*64,10)))
 def tearDown(self):self.temp.cleanup()
 def run_deploy(self,backend):return u.execute(self.manager,self.cfg,Mock(),backend)
 def test_full_fresh_order_and_ready(self):
  backend=FakeBackend();report=self.run_deploy(backend)
  self.assertEqual(backend.calls,['preflight','cnc','handoff','artifacts','map','workers','storage','inputs','drive'])
  self.assertEqual(report['status'],'ready');self.assertEqual(report['workers'],8)
  self.assertEqual((self.root/'fleet/unified-deployment.json').stat().st_mode&0o777,0o600)
 def test_401_stops_before_journal_packaging_or_bootstrap(self):
  backend=FakeBackend('preflight')
  with self.assertRaises(u.DeployError):self.run_deploy(backend)
  self.assertFalse((self.root/'fleet').exists());self.manager.make_package.assert_not_called()
  self.assertEqual(backend.calls,['preflight'])
 def test_resume_failed_map_preserves_completed_cnc(self):
  backend=FakeBackend('map')
  with self.assertRaises(RuntimeError):self.run_deploy(backend)
  before=json.loads((self.root/'fleet/unified-deployment.json').read_text())
  self.assertEqual(before['phases']['cnc']['status'],'completed')
  self.assertEqual(before['phases']['internet_map_controller']['status'],'failed')
  backend.fail=None;backend.calls=[];self.run_deploy(backend)
  self.assertNotIn('cnc',backend.calls);self.assertNotIn('artifacts',backend.calls)
  self.assertIn('map',backend.calls)
 def test_unchanged_redeploy_only_rechecks_and_restores_drive(self):
  backend=FakeBackend();self.run_deploy(backend);backend.calls=[];self.run_deploy(backend)
  self.assertEqual(backend.calls,['preflight','handoff','drive'])
 def test_changed_release_reconciles_components(self):
  backend=FakeBackend();self.run_deploy(backend);backend.calls=[]
  self.manager.make_package.return_value=('b'*64,10);self.run_deploy(backend)
  self.assertIn('map',backend.calls);self.assertIn('workers',backend.calls)
  self.assertEqual(len(list((self.root/'fleet').glob('unified-before-*.json'))),1)
 def test_unhealthy_completed_phase_is_not_trusted(self):
  backend=FakeBackend();self.run_deploy(backend);backend.calls=[];backend.done.remove('workers')
  self.run_deploy(backend);self.assertIn('workers',backend.calls)
 def test_drive_consent_does_not_report_ready_or_repeat_install(self):
  backend=FakeBackend(authorized=False);report=self.run_deploy(backend)
  self.assertEqual(report['status'],'requires_google_consent')
  backend.calls=[];backend.authorized=True;self.assertEqual(self.run_deploy(backend)['status'],'ready')
  self.assertEqual(backend.calls,['preflight','handoff','drive'])
 def test_failed_journal_does_not_store_exception_secret(self):
  journal=u.Journal(self.root/'state.json','test')
  def fail():raise RuntimeError('SECRET-CREDENTIAL')
  with self.assertRaises(RuntimeError):journal.phase('map',fail,lambda:False)
  self.assertNotIn('SECRET',journal.path.read_text())
 def test_private_state_rejects_symlinks(self):
  target=self.root/'outside';target.write_text('original');link=self.root/'state';link.symlink_to(target)
  with self.assertRaises(u.DeployError):u.private_json(link,{})
  self.assertEqual(target.read_text(),'original')
 def backend(self):return u.Backend(self.manager,self.cfg,self.root/'fleet',Mock())
 def test_quota_failure_does_not_bootstrap(self):
  backend=self.backend();backend.provider=Mock(side_effect=[{'account':{'uuid':'a','status':'active','droplet_limit':8}},{'droplets':[]}])
  with self.assertRaisesRegex(u.DeployError,'Quota'):backend.preflight()
  self.assertFalse((self.root/'fleet').exists())
 def test_wrong_account_missing_saved_node_is_rejected(self):
  state=self.root/'fleet';state.mkdir();(state/'state.json').write_text(json.dumps({'nodes':{'controller':{'id':123}}}))
  backend=self.backend();backend.provider=Mock(side_effect=[{'account':{'uuid':'a','status':'active','droplet_limit':10}},{'droplets':[]}])
  with self.assertRaisesRegex(u.DeployError,'missing'):backend.preflight()
 def test_locked_server_is_not_rebuilt(self):
  state=self.root/'fleet';state.mkdir();(state/'state.json').write_text(json.dumps({'nodes':{'controller':{'id':123}}}))
  backend=self.backend();backend.provider=Mock(side_effect=[{'account':{'uuid':'a','status':'active','droplet_limit':10}},{'droplets':[{'id':123,'locked':True}]}])
  with self.assertRaisesRegex(u.DeployError,'locked'):backend.preflight()


class DeploymentLockTests(unittest.TestCase):
 def test_second_manager_cannot_mutate_same_fleet(self):
  with tempfile.TemporaryDirectory() as directory:
   state=Path(directory)
   with u.deployment_lock(state):
    with self.assertRaisesRegex(u.DeployError,'already'):
     with u.deployment_lock(state):pass
   with u.deployment_lock(state):pass

class AccountStatusTests(unittest.TestCase):
 def test_locked_account_stops_before_inventory_or_quota(self):
  manager=SimpleNamespace()
  with tempfile.TemporaryDirectory() as directory:
   backend=u.Backend(manager,{'cnc_repo':directory},Path(directory),Mock())
   backend.provider=Mock(return_value={'account':{'status':'locked'}})
   with self.assertRaisesRegex(u.DeployError,'locked'):backend.preflight()
   backend.provider.assert_called_once_with('account')

class FleetSelectionTests(unittest.TestCase):
 def test_uses_selected_controller_instead_of_stale_rebuild_fleet(self):
  with tempfile.TemporaryDirectory() as directory:
   home=Path(directory);support=home/'Library/Application Support/CNC Manager';support.mkdir(parents=True)
   current=home/'current';old=home/'old'
   for state,ip in [(current,'203.0.113.1'),(old,'203.0.113.2')]:
    state.mkdir();(state/'token').write_text('dummy');(state/'state.json').write_text(json.dumps({'nodes':{'controller':{'public_ip':ip}}}))
   (support/'config.json').write_text(json.dumps({'ssh_config':str(current/'ssh_config')}))
   (support/'worker-rebuild-profile.json').write_text(json.dumps({'state_dir':str(old)}))
   with patch.object(u.Path,'home',return_value=home),patch.object(u.subprocess,'run',return_value=SimpleNamespace(stdout='hostname 203.0.113.1\n')):
    self.assertEqual(u.state_directory({'cnc_repo':str(home),'ssh_config':str(home/'ssh'),'controller':'selected'}),current.resolve())

if __name__=='__main__':unittest.main()

class BootstrapSafetyTests(unittest.TestCase):
 def test_unreachable_installed_fleet_never_calls_initial_installer(self):
  with tempfile.TemporaryDirectory() as directory:
   state=Path(directory);(state/'ssh_config').touch()
   nodes={'controller':{'name':'controller'},**{'worker-'+str(i):{'name':'worker-'+str(i)} for i in range(1,9)}}
   (state/'state.json').write_text(json.dumps({'nodes':nodes}))
   manager=SimpleNamespace(remote=Mock(side_effect=OSError('unreachable')))
   backend=u.Backend(manager,{'cnc_repo':directory},state,Mock());backend.setup=Mock()
   with self.assertRaisesRegex(u.DeployError,'initial installer was not invoked'):backend.bootstrap()
   backend.setup.assert_not_called()
