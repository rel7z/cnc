import json, subprocess, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
import worker_fleet_do as fleet

class ProvisionTests(unittest.TestCase):
    def test_lost_creation_response_resumes_same_fleet_without_new_charge(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);key=root/'id';Path(str(key)+'.pub').write_text('ssh-ed25519 PUBLIC test')
            class API:
                creates=0;nodes=[]
                def request(self,path,body=None):
                    if path=='/account':return {'account':{'status':'active','droplet_limit':10}}
                    if path.startswith('/sizes'):return {'sizes':[{'slug':'s-4vcpu-8gb','available':True,'regions':['sgp1'],'price_monthly':48}]}
                    if path.startswith('/account/keys'):return {'ssh_keys':[{'id':1,'public_key':'ssh-ed25519 PUBLIC test'}]}
                    if path=='/droplets' and body:
                        self.creates+=1
                        self.nodes=[dict(id=i,name=n,status='active',networks={'v4':[dict(type='public',ip_address='203.0.113.'+str(i+1))]}) for i,n in enumerate(body['names'])]
                        raise RuntimeError('Response lost after provider accepted the fleet')
                    if path.startswith('/droplets'):return {'droplets':self.nodes}
                    raise AssertionError(path)
            api=API();state=root/'state.json'
            with self.assertRaises(RuntimeError):fleet.provision(api,state,key,password_login=False,monitoring=False)
            self.assertTrue(json.loads(state.read_text())['submitted']);self.assertEqual(api.creates,1)
            inventory={'ssh_config':'unused','workers':[{'alias':'worker-'+str(i)} for i in range(10)]}
            with patch.object(fleet,'install_profile',return_value=inventory),patch.object(fleet.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'ready','')):
                resumed=fleet.provision(api,state,key,password_login=False,monitoring=False)
            self.assertEqual(api.creates,1);self.assertEqual(len(resumed['ssh']),10)
            self.assertTrue(all(v=='ready' for v in resumed['ssh'].values()))
    def test_profile_backup_survives_second_install(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);support=root/'support';support.mkdir()
            (support/'workers.json').write_text('{"original":true}')
            state=dict(id='test',nodes=[dict(name='one',id=1,networks={'v4':[dict(type='public',ip_address='203.0.113.1')]})])
            with patch.object(fleet,'SUPPORT',support),patch.object(fleet.Path,'home',return_value=root),patch.object(fleet,'export_termius'):
                fleet.install_profile(state,root/'key');fleet.install_profile(state,root/'key')
            self.assertEqual(json.loads((support/'workers-before-test.json').read_text()),{'original':True})
            self.assertEqual((root/'.ssh/config').read_text().count('Include '),1)

    def test_default_provision_applies_verified_password_after_bootstrap(self):
        import worker_password
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);node={'id':1,'name':'one','status':'active','networks':{'v4':[{'type':'public','ip_address':'203.0.113.1'}]}}
            state=root/'state.json';state.write_text(json.dumps({'id':'fleet','tag':'fixture','count':1,'submitted':True,'nodes':[node]}))
            inventory={'ssh_config':'fixture','workers':[{'alias':'worker-01'}]}
            class API:
                def request(self,*unused):return {'droplets':[node]}
            with patch.object(fleet,'install_profile',return_value=inventory),patch.object(fleet.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'ready','')),patch.object(worker_password,'ensure_password',return_value=root/'private-password.json') as ensure,patch.object(worker_password,'apply_fleet') as apply:
                fleet.provision(API(),state,root/'key',count=1,monitoring=False)
            ensure.assert_called_once();apply.assert_called_once_with(inventory,root/'private-password.json')
    def test_reinstall_preserves_password_auth_for_the_same_nodes(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);support=root/'support';support.mkdir()
            state={'id':'fleet','nodes':[{'id':1,'name':'one','networks':{'v4':[{'type':'public','ip_address':'203.0.113.1'}]}}]}
            old={'fleet_id':'fleet','workers':[{'droplet_id':1}],'password_file':str(root/'private-password.json'),'auth_mode':'password'}
            (support/'workers.json').write_text(json.dumps(old))
            with patch.object(fleet,'SUPPORT',support),patch.object(fleet.Path,'home',return_value=root),patch.object(fleet,'export_termius'):
                current=fleet.install_profile(state,root/'key')
            self.assertEqual(current['password_file'],old['password_file']);self.assertEqual(current['auth_mode'],'password')

    def test_default_provision_installs_monitoring_after_verified_password(self):
        import worker_password,worker_snmp
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);node={'id':1,'name':'one','status':'active','networks':{'v4':[{'type':'public','ip_address':'203.0.113.1'}]}}
            state=root/'state.json';state.write_text(json.dumps({'id':'fleet','tag':'fixture','count':1,'submitted':True,'nodes':[node]}))
            inventory={'ssh_config':'fixture','workers':[{'alias':'worker-01'}]}
            class API:
                def request(self,*unused):return {'droplets':[node]}
            with patch.object(fleet,'install_profile',return_value=inventory),patch.object(fleet.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'ready','')),patch.object(worker_password,'ensure_password',return_value=root/'private-password.json'),patch.object(worker_password,'apply_fleet') as password,patch.object(worker_snmp,'ensure_client') as ensure,patch.object(worker_snmp,'install_fleet') as install:
                fleet.provision(API(),state,root/'key',count=1)
            ensure.assert_called_once();password.assert_called_once();install.assert_called_once()
            self.assertEqual(install.call_args.args[0]['auth_mode'],'password')

if __name__=='__main__':unittest.main()
