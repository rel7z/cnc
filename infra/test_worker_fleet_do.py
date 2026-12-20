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
            with self.assertRaises(RuntimeError):fleet.provision(api,state,key)
            self.assertTrue(json.loads(state.read_text())['submitted']);self.assertEqual(api.creates,1)
            inventory={'ssh_config':'unused','workers':[{'alias':'worker-'+str(i)} for i in range(10)]}
            with patch.object(fleet,'install_profile',return_value=inventory),patch.object(fleet.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'ready','')):
                resumed=fleet.provision(api,state,key)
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

if __name__=='__main__':unittest.main()
