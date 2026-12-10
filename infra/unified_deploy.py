"""Resumable one-fleet CNC + Internet Map deployment; no private tool access."""
import hashlib,importlib.util,json,os,subprocess,sys,time,urllib.error,urllib.request
from pathlib import Path
from datetime import datetime,timezone

class DeployError(RuntimeError):pass


def load(path,name):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def private_json(path,value):
    path=Path(path)
    if path.is_symlink():raise DeployError('Symlink deployment state refused')
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    import tempfile
    fd,temp=tempfile.mkstemp(prefix='.unified-',dir=path.parent)
    try:
        os.fchmod(fd,0o600)
        with os.fdopen(fd,'w') as output:json.dump(value,output,indent=2);output.flush();os.fsync(output.fileno())
        os.replace(temp,path)
        directory=os.open(path.parent,os.O_RDONLY)
        try:os.fsync(directory)
        finally:os.close(directory)
    finally:Path(temp).unlink(missing_ok=True)


from contextlib import contextmanager
@contextmanager
def deployment_lock(state):
    import fcntl
    state.mkdir(parents=True,exist_ok=True,mode=0o700)
    path=state/'.unified-deploy.lock'
    if path.is_symlink():raise DeployError('Symlink lock refused')
    descriptor=os.open(path,os.O_RDWR|os.O_CREAT|getattr(os,'O_NOFOLLOW',0),0o600)
    try:
        try:fcntl.flock(descriptor,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise DeployError('This fleet already has a Manager deployment running') from None
        yield
    finally:os.close(descriptor)


class Journal:
    def __init__(self,path,identity):
        self.path=Path(path);self.identity=identity
        if self.path.is_symlink():raise DeployError('Symlink journal refused')
        previous=json.loads(self.path.read_text()) if self.path.exists() else {}
        self.value=previous if previous.get('identity')==identity else {'identity':identity,'phases':{}}
        if previous and previous.get('identity')!=identity:
            private_json(self.path.with_name('unified-before-'+str(time.time_ns())+'.json'),previous)
    def mark(self,name,status,**fields):
        self.value['phases'][name]={'status':status,'updated_at':datetime.now(timezone.utc).isoformat(),**fields}
        private_json(self.path,self.value)
    def phase(self,name,apply,verify):
        previous=self.value['phases'].get(name,{})
        if previous.get('status')=='completed' and verify():return previous.get('result')
        self.mark(name,'running')
        try:
            result=apply()
            if not verify():raise DeployError(name+' verification failed')
            self.mark(name,'completed',result=result);return result
        except Exception as error:
            # Exception text can contain HTTP headers or subprocess output.
            self.mark(name,'failed',reason=type(error).__name__);raise


def state_directory(cfg):
    explicit=cfg.get('fleet_state_dir')
    if explicit:return Path(explicit).expanduser().resolve()
    cnc=Path(cfg['cnc_repo']).expanduser()
    connection=Path(cfg.get('cnc_manager_config',Path.home()/'Library/Application Support/CNC Manager/config.json')).expanduser()
    candidates=[]
    if connection.is_file():
        data=json.loads(connection.read_text());candidate=Path(data.get('ssh_config','')).expanduser().parent
        if (candidate/'state.json').is_file():candidates.append(candidate.resolve())
    rebuild=Path.home()/'Library/Application Support/CNC Manager/worker-rebuild-profile.json'
    if rebuild.is_file():
        data=json.loads(rebuild.read_text())
        if data.get('state_dir'):candidates.append(Path(data['state_dir']).expanduser().resolve())
    candidates=list(dict.fromkeys(p for p in candidates if (p/'token').is_file()))
    if len(candidates)==1:return candidates[0]
    if len(candidates)>1:
        # Resolve the selected SSH alias locally (no connection) rather than
        # choosing an old rebuild profile that happens to still exist.
        result=subprocess.run(['ssh','-G','-F',str(Path(cfg['ssh_config']).expanduser()),cfg['controller']],capture_output=True,text=True,timeout=10)
        hostname=next((line.split(None,1)[1] for line in result.stdout.splitlines() if line.startswith('hostname ')),None)
        matched=[]
        for candidate in candidates:
            inventory=candidate/'state.json'
            if inventory.is_file() and json.loads(inventory.read_text()).get('nodes',{}).get('controller',{}).get('public_ip')==hostname:matched.append(candidate)
        if len(matched)==1:return matched[0]
        raise DeployError('Multiple saved fleets; specify --fleet-state to select one')
    return cnc/'.digitalocean/unified'


class Backend:
    def __init__(self,manager,cfg,state,map_deploy):
        self.manager=manager;self.cfg=cfg;self.state=state;self.map_deploy=map_deploy
        self.cnc=Path(cfg['cnc_repo']).expanduser().resolve()
        self.connection=Path(cfg.get('cnc_manager_config',Path.home()/'Library/Application Support/CNC Manager/config.json')).expanduser()
    def provider(self,path):
        token=self.state/'token'
        if token.is_symlink() or not token.is_file():raise DeployError('Save an active DigitalOcean token in fleet-state/token (mode 0600), then retry')
        request=urllib.request.Request('https://api.digitalocean.com/v2/'+path,headers={'Authorization':'Bearer '+token.read_text().strip()})
        try:
            with urllib.request.urlopen(request,timeout=20) as response:return json.load(response)
        except urllib.error.HTTPError as error:raise DeployError('DigitalOcean HTTP '+str(error.code)+'; no deploy changes made') from None
        except (urllib.error.URLError,TimeoutError):raise DeployError('DigitalOcean API unavailable; no deploy changes made') from None
    def inventory(self):
        path=self.state/'state.json'
        if path.is_symlink():raise DeployError('Symlink inventory refused')
        return json.loads(path.read_text()).get('nodes',{}) if path.is_file() else {}
    def preflight(self):
        account=self.provider('account')['account']
        if account['status']!='active':raise DeployError('DigitalOcean account status: '+str(account.get('status'))+'; provider must restore access before deployment')
        nodes=self.inventory();roles={'controller',*('worker-'+str(i) for i in range(1,9))}
        if set(nodes)-roles:raise DeployError('Fleet inventory does not match one controller and eight workers')
        droplets=[];page=1
        while True:
            batch=self.provider('droplets?per_page=200&page='+str(page));droplets+=batch['droplets']
            if not batch.get('links',{}).get('pages',{}).get('next'):break
            page+=1
        actual={d['id']:d for d in droplets}
        if any(n['id'] not in actual for n in nodes.values()):raise DeployError('A saved server is missing from this account; explicit recovery/rebuild required')
        if any(actual[n['id']].get('locked') for n in nodes.values()):raise DeployError('A fleet server is locked by DigitalOcean')
        missing=len(roles-set(nodes))
        # Count matching cluster nodes that provisioning can reconcile after a
        # response was lost before the local inventory checkpoint was written.
        cluster=json.loads((self.state/'state.json').read_text()).get('cluster') if (self.state/'state.json').is_file() else 'cnc-'+self.state.name
        reusable=sum(1 for role in roles-set(nodes) if any(d['name']=='cnc-do-'+role and cluster in d.get('tags',[]) for d in droplets))
        if len(droplets)+missing-reusable>account['droplet_limit']:raise DeployError('Quota cannot fit one controller and eight workers; no servers created')
        sizes=self.provider('sizes?per_page=200')['sizes'];region=self.cfg.get('fleet_region','sgp1')
        size=next((s for s in sizes if s['slug']=='s-4vcpu-8gb' and s.get('available') and region in s.get('regions',[])),None)
        if not size or size['price_monthly']>48:raise DeployError('Approved 8 GB plan unavailable or price exceeds baseline')
        return {'account_uuid':account['uuid'],'region':region,'workers':8}
    def setup(self):
        return load(self.cnc/'infra/digitalocean/setup.py','cnc_unified_setup').Setup(self.state,8,self.cfg.get('fleet_region','sgp1'),self.connection)
    def use_inventory(self):
        nodes=self.inventory()
        if set(nodes)!={'controller',*('worker-'+str(i) for i in range(1,9))}:raise DeployError('Eight-worker inventory incomplete')
        self.cfg.update(controller=nodes['controller']['name'],workers=[nodes['worker-'+str(i)]['name'] for i in range(1,9)],ssh_config=str(self.state/'ssh_config'),standalone=False,deployment_mode='unified',fleet_state_dir=str(self.state),cnc_manager_config=str(self.connection))
        return nodes
    def cnc_ok(self):
        try:
            nodes=self.use_inventory()
            result=json.loads(self.manager.remote(self.cfg,CNC_STATUS,{'workers':[nodes['worker-'+str(i)]['name'] for i in range(1,9)]},timeout=20))
            return result.get('ready') is True
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError,self.manager.ManagerError):return False
    def bootstrap(self):
        nodes=self.inventory()
        if len(nodes)<9 or not (self.state/'ssh_config').is_file():
            self.setup().execute();self.use_inventory();return {'workers':8,'controller':self.cfg['controller']}
        self.use_inventory()
        try:inspection=json.loads(self.manager.remote(self.cfg,CNC_STATUS,{'workers':self.cfg['workers']},timeout=20))
        except Exception as error:raise DeployError('Controller inspection failed ('+type(error).__name__+'); initial installer was not invoked') from None
        if inspection.get('state')=='absent':self.setup().execute()
        elif inspection.get('state')!='healthy':
            # Starting a stopped service preserves its durable queue. Never
            # replace an existing installation because one endpoint timed out.
            controller=dict(self.cfg)
            self.manager.remote(controller,START_EXISTING,{'units':['cnc-server','cnc-ui']})
            for name in self.cfg['workers']:
                self.manager.remote(dict(self.cfg,controller=name),START_EXISTING,{'units':['cnc-worker']})
            deadline=time.monotonic()+60
            while not self.cnc_ok():
                if time.monotonic()>=deadline:raise DeployError('Installed CNC remains degraded; preserved files/jobs, bootstrap refused')
                time.sleep(2)
        self.use_inventory();return {'workers':8,'controller':self.cfg['controller']}
    def artifact_hashes(self):
        self.use_inventory()
        expected=self.manager.remote(self.cfg,"import hashlib,json;from pathlib import Path;print(json.dumps({'sha':hashlib.sha256(Path('/opt/cnc/cnc-worker-linux').read_bytes()).hexdigest()}))")
        expected=json.loads(expected)['sha'];actual={}
        code="import hashlib,json,subprocess;from pathlib import Path;p=subprocess.check_output(['systemctl','show','cnc-worker','-p','MainPID','--value'],text=True).strip();c=json.loads(Path('/opt/cnc/config.json').read_text());print(json.dumps({'workspace':c.get('spread_workspace_root'),'sha':hashlib.sha256((Path('/proc')/p/'exe').read_bytes()).hexdigest()}))"
        from concurrent.futures import ThreadPoolExecutor
        def inspect(name):return name,json.loads(self.manager.remote(dict(self.cfg,controller=name),code,timeout=20))
        with ThreadPoolExecutor(max_workers=4) as pool:actual.update(pool.map(inspect,self.cfg['workers']))
        return expected,actual
    def worker_artifacts_ok(self):
        try:
            expected,actual=self.artifact_hashes()
            return all(a['sha']==expected and a['workspace']=='/root' for a in actual.values())
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError,self.manager.ManagerError):return False
    def reconcile_workers(self):
        expected,actual=self.artifact_hashes()
        updater=load(self.cnc/'infra/digitalocean/update-workers.py','cnc_unified_worker_update')
        controller=self.inventory()['controller']
        payload={'sha256':expected,'url':'http://'+controller['private_ip']+':8080/download/cnc-worker-linux'}
        changed=[]
        for name,metadata in actual.items():
            if metadata['sha']==expected and metadata['workspace']=='/root':continue
            updater.ssh(self.state/'ssh_config',name,updater.ROLL,payload);changed.append(name)
        return {'updated_workers':changed}
    def handoff(self):
        self.use_inventory()
        connection=json.loads(self.connection.read_text()) if self.connection.is_file() else {}
        nodes=self.inventory();credentials=self.state/'dashboard-access.json'
        if not credentials.is_file():raise DeployError('Saved fleet dashboard credentials are missing; login recovery required')
        previous=dict(connection)
        connection.update(provider='digitalocean',repo=str(self.cnc),ssh_alias=nodes['controller']['name'],ssh_config=str(self.state/'ssh_config'),
            credentials_file=str(credentials),remote_port=3000,local_port=connection.get('local_port',8120),
            drive_oauth_auto_restore=True,drive_oauth_managed=True,drive_callback_url='http://localhost:8080/api/config/gdrive/callback')
        changed=previous!=connection
        if changed:
            if previous:private_json(self.state/('manager-before-unified-'+str(time.time_ns())+'.json'),previous)
            private_json(self.connection,connection)
        if changed and sys.platform=='darwin':
            core=load(self.cnc/'infra/cnc_manager.py','cnc_unified_profile_manager')
            core.install(connection,self.connection,no_browser=True)
        if self.cfg.get('_config_path'):self.manager.save(Path(self.cfg['_config_path']),{k:v for k,v in self.cfg.items() if not k.startswith('_')})
        return {'profiles_selected':True}
    def map_ok(self):
        try:
            health=self.manager.doctor(self.cfg)
            if self.manager.api(self.cfg,'health').get('status')!='ready':return False
            version=json.loads(self.manager.remote(self.cfg,"import json,urllib.request;from pathlib import Path;p=(Path('/opt/internet-map/get_control').resolve().parent/'receipt.json');response=urllib.request.urlopen('http://127.0.0.1:3501/',timeout=5);print(json.dumps({'release':json.loads(p.read_text()).get('release') if p.exists() else None,'ui_status':response.status}))"))
            if version.get('release')!=self.cfg.get('_map_release_sha') or version.get('ui_status')!=200:return False
            return all(health.get(unit)=='active' for unit in ['internet-map-get-control','internet-map-get-ui','internet-map-campaign-scheduler'])
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError,self.manager.ManagerError):return False
    def workers_ok(self):
        try:
            from datetime import datetime,timezone
            expected={'get-'+name for name in self.cfg['workers']}
            workers=self.manager.api(self.cfg,'workers')['items'];now=datetime.now(timezone.utc)
            good={w['id'] for w in workers if not w.get('revoked') and w.get('heartbeat_at') and (now-datetime.fromisoformat(w['heartbeat_at'].replace('Z','+00:00'))).total_seconds()<30}
            return expected<=good
        except (OSError,ValueError,KeyError,RuntimeError,subprocess.SubprocessError,self.manager.ManagerError):return False
    def map_controller(self):
        self.map_deploy(self.cfg,controller_only=True);return {'controller_installed':True}
    def map_workers(self):
        result=self.manager.deploy_workers(self.cfg)
        deadline=time.monotonic()+60
        while not self.workers_ok():
            if time.monotonic()>=deadline:raise DeployError('Internet Map worker heartbeats not verified')
            time.sleep(2)
        return {'deployment_id':result['id'],'workers':8}
    def storage_ok(self):
        try:
            code="import subprocess,json;command=['runuser','-u','internet-map','--','/opt/internet-map/venv/bin/python','-c',\"import psycopg,json;db=psycopg.connect('dbname=internet_map_get user=internet-map host=/var/run/postgresql',autocommit=True);print(json.dumps(db.execute('SELECT writer,minimum_reader,enabled FROM get_receipt_control CROSS JOIN get_capacity_policy').fetchone()))\"];print(subprocess.check_output(command,text=True).strip())"
            writer,floor,enabled=json.loads(self.manager.remote(self.cfg,code,timeout=20))
            return writer=='compact' and floor>=2 and enabled
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError,self.manager.ManagerError):return False
    def activate_storage(self):
        code="import subprocess;subprocess.run(['python3','/opt/internet-map/infra/activate-compact-storage.py'],check=True,timeout=180)"
        self.manager.remote(self.cfg,code,timeout=200)
        if not self.storage_ok():raise DeployError('Storage cutover not verified; legacy metadata retained')
        return {'compact_writer':True,'capacity_forecast':True}
    def durable_inputs(self):
        setup=self.setup();setup.nodes=self.inventory();setup.durable_proof()
        return {'stable_root_inputs_verified':True}
    def inputs_ok(self):
        try:
            proof=json.loads(self.manager.remote(self.cfg,INPUT_PROOF))
            if set(proof)!=set(self.cfg['workers']):return False
            from concurrent.futures import ThreadPoolExecutor
            def inspect(name):
                code="import hashlib,json;from pathlib import Path;print(json.dumps({'sha':hashlib.sha256(Path('/root/cnc-setup-proof.txt').read_bytes()).hexdigest()}))"
                return json.loads(self.manager.remote(dict(self.cfg,controller=name),code,timeout=20))['sha']==proof[name]
            with ThreadPoolExecutor(max_workers=4) as pool:return all(pool.map(inspect,proof))
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError,self.manager.ManagerError):return False
    def drive(self):
        core=load(self.cnc/'infra/cnc_manager.py','cnc_unified_manager');helper=core.drive_helper()
        profile=core.SUPPORT/'drive-oauth-profile.json'
        if not profile.is_file():return {'authorized':False,'requires_google_consent':True}
        helper.sync_controller(self.connection,profile,enable=True)
        call=helper.controller_client(self.connection)
        ready=bool(call('/api/config/gdrive/auth-status').get('authorized')) and bool(call('/api/config/gdrive')['gdrive']['enabled'])
        return {'authorized':ready,'requires_google_consent':not ready}


START_EXISTING=r'''
import json,sys,subprocess
b=json.load(sys.stdin)
for unit in b['units']:
 if unit not in ('cnc-server','cnc-ui','cnc-worker'):raise ValueError('Unsupported recovery unit')
 state=subprocess.check_output(['systemctl','show',unit,'-p','ActiveState','--value'],text=True).strip()
 if state in ('inactive','failed'):
  subprocess.run(['systemctl','reset-failed',unit],check=True)
  subprocess.run(['systemctl','start',unit],check=True,timeout=45)
print(json.dumps({'started_missing_services':True}))
'''

INPUT_PROOF=r'''
import json,urllib.request
from pathlib import Path
cfg=json.loads(Path('/opt/cnc/config.json').read_text());job=json.loads(Path('/opt/cnc-deploy/durable-setup-job.json').read_text())['job_id']
with urllib.request.urlopen('http://'+cfg['http_addr']+'/api/jobs/'+job+'/tasks',timeout=15) as response:tasks=json.load(response)
if any(t['status']!='completed' or t.get('result',{}).get('exit_code')!=0 for t in tasks):raise RuntimeError('Proof job is not completed')
print(json.dumps({t['assigned_to']:t['result']['stdout'].split()[0] for t in tasks}))
'''

CNC_STATUS=r'''
import json,sys,urllib.request,subprocess
from pathlib import Path
b=json.load(sys.stdin)
if not Path('/opt/cnc/config.json').exists() and not Path('/opt/cnc/cnc-server').exists():
 print(json.dumps({'state':'absent','ready':False}));sys.exit(0)
result={'state':'degraded','ready':False}
try:
 cfg=json.loads(Path('/opt/cnc/config.json').read_text());base='http://'+cfg['http_addr']
 with urllib.request.urlopen(base+'/api/workers',timeout=8) as response:workers=json.load(response)
 expected=set(b['workers']);online={w['id'] for w in workers if w.get('status') in ('online','busy')}
 units=all(subprocess.run(['systemctl','is-active','--quiet',u]).returncode==0 for u in ['cnc-server','cnc-ui'])
 with urllib.request.urlopen('http://127.0.0.1:3000/login',timeout=8) as response:ui=response.status==200
 result['offline_workers']=sorted(expected-online)
 result['ready']=units and ui and expected<=online and Path('/opt/cnc/cnc-worker-linux').is_file()
 if result['ready']:result['state']='healthy'
except Exception as error:result['reason']=type(error).__name__
print(json.dumps(result))
'''


def execute(manager,cfg,map_deploy,backend=None):
    state=state_directory(cfg);backend=backend or Backend(manager,cfg,state,map_deploy)
    provider=backend.preflight()  # No local journal/cloud mutation before this.
    with deployment_lock(state):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            digest,_=manager.make_package(Path(cfg['repo']),Path(cfg['cnc_repo']),Path(directory)/'release.tar.gz')
        identity=hashlib.sha256(json.dumps([provider['account_uuid'],str(state),digest],separators=(',',':')).encode()).hexdigest()
        cfg['_map_release_sha']=digest
        journal=Journal(state/'unified-deployment.json',identity)
        journal.phase('cnc',backend.bootstrap,backend.cnc_ok)
        backend.handoff()
        journal.phase('cnc_worker_artifacts',backend.reconcile_workers,backend.worker_artifacts_ok)
        journal.phase('internet_map_controller',backend.map_controller,backend.map_ok)
        # A changed release invalidates the journal, so its worker artifact is
        # reconciled even if old agent heartbeats are still healthy.
        journal.phase('internet_map_workers',backend.map_workers,backend.workers_ok)
        journal.phase('compact_storage',backend.activate_storage,backend.storage_ok)
        journal.phase('durable_inputs',backend.durable_inputs,backend.inputs_ok)
        result=backend.drive()
        journal.mark('drive','completed' if result['authorized'] else 'action_required',**result)
        checks={'cnc':backend.cnc_ok(),'internet_map':backend.map_ok(),'workers':backend.workers_ok(),'storage':backend.storage_ok()}
        if not all(checks.values()):
            journal.value['status']='verification_failed';private_json(journal.path,journal.value)
            raise DeployError('Final verification failed: '+', '.join(name for name,ok in checks.items() if not ok))
        journal.value['status']='ready' if result['authorized'] else 'requires_google_consent'
        private_json(journal.path,journal.value)
        report={'status':journal.value['status'],'controller':cfg['controller'],'workers':8,'drive':result,'checkpoint':str(journal.path)}
        print(json.dumps(report),flush=True);return report
