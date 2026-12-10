#!/usr/bin/env python3
"""Desktop/terminal Internet Map Manager. Standard library only."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import webbrowser

SUPPORT=Path.home()/('Library/Application Support/Internet Map Manager' if sys.platform=='darwin' else '.config/internet-map-manager')
DEFAULT_CONFIG=SUPPORT/'config.json'
ALIAS=re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$')


class ManagerError(Exception):pass


def save(path,value):
    path=Path(path);created=not path.parent.exists();path.parent.mkdir(parents=True,exist_ok=True)
    if created or path.parent==SUPPORT:path.parent.chmod(0o700)
    if path.is_symlink():raise ManagerError('Refusing a symlink profile')
    fd,name=tempfile.mkstemp(prefix='.profile-',dir=path.parent)
    try:
        os.fchmod(fd,0o600)
        with os.fdopen(fd,'w') as out:json.dump(value,out,indent=2);out.write('\n');out.flush();os.fsync(out.fileno())
        os.replace(name,path)
    finally:Path(name).unlink(missing_ok=True)


def config(path=DEFAULT_CONFIG):
    result={'repo':str(Path(__file__).resolve().parents[1]),'cnc_repo':str(Path.home()/'Documents/GitHub/cnc'),'ssh_config':str(Path.home()/'.ssh/config'),'controller':'cnc-do-controller','local_port':13501,'api_port':13510,'workers':['cnc-do-worker-'+str(n) for n in range(1,9)],'deployment_mode':'unified'}
    if Path(path).exists():result.update(json.loads(Path(path).read_text()))
    if result.get('deployment_mode') not in ('unified','standalone'):raise ManagerError('Deployment mode must be unified or standalone')
    # Old standalone profiles migrate to the requested combined default.
    result['standalone']=result.get('deployment_mode')=='standalone'
    if not ALIAS.fullmatch(result['controller']):raise ManagerError('Invalid SSH alias')
    if any(type(result[k]) is not int or not 1024<=result[k]<=65535 for k in ('local_port','api_port')):raise ManagerError('Ports must be 1024..65535')
    if result['local_port']==result['api_port']:raise ManagerError('Use different dashboard/API ports')
    if result['standalone'] and not Path(result['ssh_config']).expanduser().is_file():raise ManagerError('SSH config not found')
    return result


def ssh_args(cfg):
    return ['ssh','-F',str(Path(cfg['ssh_config']).expanduser()),'-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8','-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3']


def remote(cfg,source,payload=None,interpreter='python3',capture=True,timeout=60):
    command=[*ssh_args(cfg),cfg['controller'],interpreter+' -c '+shlex.quote(source)]
    value=json.dumps(payload).encode() if payload is not None else None
    result=subprocess.run(command,input=value,stdout=subprocess.PIPE if capture else None,stderr=subprocess.PIPE if capture else None,timeout=timeout)
    if result.returncode:raise ManagerError('Controller command failed'+(': '+result.stderr.decode(errors='replace')[-500:] if capture else ''))
    return result.stdout.decode() if capture else ''


API=r'''
import json,sys,urllib.request
from pathlib import Path
v=dict(line.split('=',1) for line in Path('/etc/internet-map/control.env').read_text().splitlines() if '=' in line)
b=json.load(sys.stdin)
p=b['path']
if not p.startswith('/api/v2/') or '..' in p:raise ValueError('Invalid API path')
h={'Authorization':'Bearer '+v['INTERNET_MAP_V2_KEY'].strip(chr(34)),'Content-Type':'application/json'}
data=json.dumps(b['body']).encode() if b.get('body') is not None else None
if b.get('artifact'):
 data=Path('/opt/internet-map/bin/get-agent').read_bytes();h['Content-Type']='application/octet-stream'
req=urllib.request.Request('http://127.0.0.1:3510'+p,data=data,headers=h,method=b.get('method','GET'))
with urllib.request.urlopen(req,timeout=30) as response:print(response.read().decode())
'''


def api(cfg,path,body=None,artifact=False):
    return json.loads(remote(cfg,API,{'path':'/api/v2/'+path,'body':body,'artifact':artifact,'method':'POST' if body is not None or artifact else 'GET'},timeout=45))


def doctor(cfg):
    source=r'''
import ipaddress,json,subprocess,urllib.request
from pathlib import Path
interfaces=json.loads(subprocess.check_output(['ip','-j','-4','addr','show'],text=True))
ips=[a['local'] for i in interfaces for a in i.get('addr_info',[]) if a.get('family')=='inet' and ipaddress.ip_address(a['local']).is_private and not ipaddress.ip_address(a['local']).is_loopback]
ips.sort(key=lambda x:(not x.startswith('10.'),x))
result={'controller_private_ip':ips[0] if ips else None,'engine_installed':Path('/etc/internet-map/control.env').exists()}
for unit in ['internet-map-get-control','internet-map-get-ui','internet-map-campaign-scheduler','internet-map-deploy']:
 p=subprocess.run(['systemctl','is-active',unit],capture_output=True,text=True);result[unit]=p.stdout.strip()
if ips:
 origin='http://'+ips[0]+':8080';result['cnc_origin']=origin
 try:
  with urllib.request.urlopen(origin+'/api/workers',timeout=5) as response:workers=json.load(response)
  result['cnc_online_workers']=sum(w.get('status') in ('online','busy') for w in workers)
  with urllib.request.urlopen(origin+'/api/jobs/targeted-capabilities',timeout=5) as response:result['cnc_targeted_api']=json.load(response)
 except Exception:result['cnc_targeted_api']=None
print(json.dumps(result))
'''
    return json.loads(remote(cfg,source))


def package_paths(repo,cnc):
    files={}
    def include(path,name):
        if path.is_symlink() or not path.is_file():return
        files[name]=path
    for folder in ['get_control','get_engine','infra']:
        for p in (repo/folder).iterdir():
            if p.suffix in ('.py','.go','.sql','.mod','.sum','.service','.timer'):include(p,str(p.relative_to(repo)))
    include(repo/'s3_datasets.py','s3_datasets.py')
    for name in ['test_get_v2.py','test_wordpress_export_v2.py','test_cnc_deploy.py','test_crtsh.py','test_ctbulk.py','test_s3_datasets.py','test_s3_source.py','test_blocks.py','test_snapshots.py','test_plugins.py','test_plugin_search.py','test_campaign.py','test_collection.py','test_wordpress_live.py','test_commoncrawl_manifest.py','test_wordpress_backup.py','test_schema_revision.py','test_pipeline.py','test_control_isolation.py','test_service_reconnect.py','test_postgres_tuning.py','test_storage_retention.py','test_release_dedupe.py','test_receipt_ledger.py','test_unified_deploy.py','test_internet_map_manager.py','test_standalone_deploy.py','test_pipeline_v4.py','test_progress_recovery.py','test_continuous_scheduler.py']:include(repo/'tests'/name,'tests/'+name)
    for base,dirs,names in os.walk(repo/'web'):
        dirs[:]=[d for d in dirs if not d.startswith('.') and d not in ('node_modules','archive','__pycache__') and not (Path(base)/d).is_symlink()]
        for name in names:
            p=Path(base)/name
            if name.startswith('.env') or name.endswith(('.log','.tsbuildinfo')):continue
            if p.suffix in ('.ts','.tsx','.css','.json','.js','.mjs','.svg','.png','.jpg','.ico','.woff','.woff2'):include(p,str(p.relative_to(repo)))
    # The CNC protected subtree is pruned before traversal; no tool program is packaged.
    if cnc:
        for module in ['cnc-api','processor','cnc-backend/enum']:
            for base,dirs,names in os.walk(cnc/module):
                dirs[:]=[d for d in dirs if d not in ('tools','node_modules','.git','bin','build','dist','vendor') and not (Path(base)/d).is_symlink()]
                for name in names:
                    p=Path(base)/name
                    if p.is_symlink() or p.suffix not in ('.go','.mod','.sum') or name.endswith('_test.go') and name!='rest_targeted_test.go':continue
                    include(p,'cnc-source/'+str(p.relative_to(cnc)))
                    if p.suffix=='.go':
                        for line in p.read_text().splitlines():
                            if not line.startswith('//go:embed '):continue
                            for pattern in shlex.split(line[len('//go:embed '):]):
                                if '..' in Path(pattern).parts or 'tools' in Path(pattern).parts:raise ManagerError('Refusing a tool-subtree embed')
                                for embedded in p.parent.glob(pattern):
                                    if embedded.is_dir():
                                        for item in embedded.rglob('*'):include(item,'cnc-source/'+str(item.relative_to(cnc)))
                                    else:include(embedded,'cnc-source/'+str(embedded.relative_to(cnc)))
    return files


def make_package(repo,cnc,destination,standalone=False):
    files=package_paths(repo,cnc)
    if 'infra/install-get-controller.py' not in files:raise ManagerError('Installer source missing')
    if not standalone and 'cnc-source/cnc-api/rest_targeted.go' not in files:raise ManagerError('CNC targeted REST extension source missing')
    with destination.open('wb') as raw,gzip.GzipFile(filename='',fileobj=raw,mode='wb',mtime=0) as gz,tarfile.open(fileobj=gz,mode='w') as package:
        for name,path in sorted(files.items()):
            info=package.gettarinfo(str(path),arcname=name);info.uid=info.gid=0;info.uname=info.gname='';info.mode=0o644;info.mtime=0
            with path.open('rb') as source:package.addfile(info,source)
    return hashlib.sha256(destination.read_bytes()).hexdigest(),len(files)


def deploy_workers(cfg):
    result=remote(cfg,r'''
import ipaddress,json,subprocess,urllib.request
from pathlib import Path
v=dict(line.split('=',1) for line in Path('/etc/internet-map/control.env').read_text().splitlines() if '=' in line)
origin='http://'+v['GET_PRIVATE_BIND'].strip(chr(34))+':8080'
subprocess.run(['/opt/internet-map/venv/bin/python','-m','get_control.cnc_deploy',origin],cwd='/opt/internet-map',check=True,stdout=subprocess.DEVNULL)
subprocess.run(['systemctl','enable','--now','internet-map-deploy'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
subprocess.run(['systemctl','restart','internet-map-deploy'],check=True)
print(json.dumps({'configured':True,'transport':'cnc-rest'}))
''',timeout=45)
    print(result.strip())
    # Wait for the durable runner to publish the configured host allowlist.
    deadline=time.monotonic()+20
    while True:
        hosts=api(cfg,'deployments/hosts')['items']
        if hosts:break
        if time.monotonic()>deadline:raise ManagerError('Deployment runner did not publish hosts')
        time.sleep(.5)
    artifact=api(cfg,'artifacts/upload',artifact=True)
    worker_ids=sorted(h['worker_id'] for h in hosts if h['enabled'])
    marker=Path(cfg['fleet_state_dir'])/'map-worker-deployment.json' if cfg.get('fleet_state_dir') else None
    identity=[cfg.get('_map_release_sha'),artifact['sha256'],worker_ids]
    previous=json.loads(marker.read_text()) if marker and marker.exists() else {}
    if previous.get('identity')!=identity or previous.get('state') in ('failed','cancelled'):previous={'identity':identity,'request_id':str(uuid.uuid4())}
    if marker:save(marker,previous)
    job=api(cfg,'deployments',{'sha256':artifact['sha256'],'worker_ids':worker_ids,'parallelism':2,'request_id':previous['request_id']})
    print('Deployment accepted:',job['id'],'— controller continues if this terminal closes.',flush=True)
    while True:
        status=api(cfg,'deployments/'+job['id'])
        print(' | '.join(w['worker_id']+': '+w['state'] for w in status['workers']),flush=True)
        if status['state'] not in ('queued','running'):
            if marker:save(marker,dict(previous,state=status['state'],deployment_id=job['id']))
            if status['state']!='completed':raise ManagerError(json.dumps(status))
            print('All workers verified; transport CNC REST; CNC service baselines preserved.');return status
        time.sleep(2)


def deploy_map(cfg,controller_only=False):
    repo=Path(cfg['repo']).expanduser();cnc=Path(cfg['cnc_repo']).expanduser()
    with tempfile.TemporaryDirectory(prefix='internet-map-release-') as temp:
        archive=Path(temp)/'release.tar.gz';digest,count=make_package(repo,None if cfg.get('standalone') else cnc,archive,standalone=cfg.get('standalone',False))
        target='/var/tmp/internet-map-'+digest[:20]+'.tar.gz'
        print('Uploading',count,'source files; release',digest[:20],flush=True)
        subprocess.run(['scp',*ssh_args(cfg)[1:],str(archive),cfg['controller']+':'+target],check=True,timeout=180)
        # Run under systemd so closing the laptop cannot interrupt controller installation.
        source=r'''
import hashlib,json,subprocess,sys,tarfile
from pathlib import Path
b=json.load(sys.stdin);archive=Path(b['archive'])
if hashlib.sha256(archive.read_bytes()).hexdigest()!=b['sha256']:raise RuntimeError('Archive checksum mismatch')
with tarfile.open(archive) as package:code=package.extractfile('infra/install-get-controller.py').read()
directory=Path('/var/tmp/internet-map-install-'+b['sha256'][:20]);directory.mkdir(mode=0o700,exist_ok=True)
script=directory/'install-get-controller.py';script.write_bytes(code);script.chmod(0o700)
with tarfile.open(archive) as package:
 for name in ['install-durable-pipeline.py','release_components.py']:
  (directory/name).write_bytes(package.extractfile('infra/'+name).read())
launcher=directory/'launch.py'
launcher.write_text('import subprocess,sys,importlib.util,fcntl\nfrom pathlib import Path\n'+
 "lock=Path('/run/lock/internet-map-release.lock').open('a')\nfcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"+
 'archive='+repr(str(archive))+'\nsha='+repr(b['sha256'])+'\nstandalone='+repr(bool(b.get('standalone')))+'\n'+
 'base='+repr(str(script))+'\n'+
 "if not Path('/etc/internet-map/control.env').exists(): subprocess.run([sys.executable,base,*(['--standalone'] if standalone else []),'--archive',archive,'--sha256',sha],check=True)\n"+
 "if Path('/opt/internet-map/get_control').exists():\n subprocess.run([sys.executable,str(Path(__file__).with_name('install-durable-pipeline.py')),'--archive',archive,'--sha256',sha],check=True)\nif not standalone:\n spec=importlib.util.spec_from_file_location('base_installer',base);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)\n module.ensure_cnc_api(Path('/opt/internet-map/releases')/('durable-'+sha[:20]))\n")
launcher.chmod(0o700)
unit='internet-map-install-'+b['sha256'][:20]
state=dict(line.split('=',1) for line in subprocess.check_output(['systemctl','show',unit,'-p','LoadState','-p','ActiveState','-p','Result'],text=True).splitlines() if '=' in line)
receipt=Path('/opt/internet-map/get_control').resolve().parent/'receipt.json'
try:
 metadata=json.loads(receipt.read_text());installed=metadata.get('release')==b['sha256'] and metadata.get('enabled') is True
except (OSError,ValueError):installed=False
if installed and state.get('ActiveState') not in ('active','activating'):
 for name in ['internet-map-get-control','internet-map-get-ui','internet-map-ingest','internet-map-campaign-scheduler','internet-map-result-archive',*['internet-map-projector@'+str(i) for i in range(4)]]:
  fields=dict(line.split('=',1) for line in subprocess.check_output(['systemctl','show',name,'-p','LoadState','-p','ActiveState'],text=True).splitlines() if '=' in line)
  if fields.get('LoadState')=='loaded' and fields.get('ActiveState') in ('inactive','failed'):
   subprocess.run(['systemctl','start',name],check=True,timeout=45)
 print(json.dumps({'unit':None,'installed':True}));sys.exit(0)
if state.get('LoadState')=='loaded' and (state.get('ActiveState') in ('active','activating') or installed and state.get('Result')=='success' and state.get('ActiveState')=='inactive'):
 print(json.dumps({'unit':unit}));sys.exit(0)
if state.get('LoadState')=='loaded':unit+='-'+b['nonce']
subprocess.run(['systemd-run','--unit='+unit,'--property=Nice=10','--property=MemoryMax=2G','--property=CPUQuota=200%','python3',str(launcher)],check=True,stdout=subprocess.DEVNULL)
print(json.dumps({'unit':unit}))
'''
        unit=json.loads(remote(cfg,source,{'archive':target,'sha256':digest,'nonce':uuid.uuid4().hex[:6],'standalone':cfg.get('standalone',False)}))['unit']
        print('Server installation job: '+unit if unit else 'Expected controller release is already committed; installation skipped',flush=True);last=''
        while unit:
            state=json.loads(remote(cfg,"""
import json,subprocess,sys
b=json.load(sys.stdin);unit=b['unit']
r=subprocess.check_output(['systemctl','show',unit,'-p','ActiveState','-p','Result','-p','ExecMainStatus'],text=True)
v=dict(line.split('=',1) for line in r.splitlines() if '=' in line)
p=__import__('pathlib').Path('/opt/internet-map/get_control').resolve().parent/'receipt.json'
try:v['release']=json.loads(p.read_text()).get('release')
except (OSError,ValueError):v['release']=None
v['log']=subprocess.check_output(['journalctl','-u',unit,'-n','6','--no-pager','-o','cat'],text=True)
print(json.dumps(v))
""",{'unit':unit}))
            if state['log']!=last:print(state['log'].strip(),flush=True);last=state['log']
            if state['ActiveState'] in ('inactive','failed'):
                if state.get('Result')!='success' or state.get('ExecMainStatus')!='0':raise ManagerError('Controller installation failed; inspect '+unit)
                if state.get('release')!=digest:raise ManagerError('Installer finished without the expected installed-release receipt; retry deployment safely')
                break
            time.sleep(3)
    if not controller_only and not cfg.get("standalone"):deploy_workers(cfg)


def deploy(cfg,controller_only=False):
    if cfg.get('standalone'):
        return deploy_map(cfg,controller_only)
    if controller_only:raise ManagerError('--controller-only requires explicit --standalone; combined deploy verifies the full fleet')
    import importlib.util
    path=Path(cfg['repo']).expanduser()/'infra/unified_deploy.py'
    spec=importlib.util.spec_from_file_location('unified_deploy',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    try:return module.execute(sys.modules.get(__name__) or __import__('types').SimpleNamespace(**globals()),cfg,deploy_map)
    except module.DeployError as error:raise ManagerError(str(error)) from None


def tunnel(cfg,stop=False):
    SUPPORT.mkdir(parents=True,exist_ok=True);SUPPORT.chmod(0o700);control=str(SUPPORT/'dashboard.sock')
    check=subprocess.run([*ssh_args(cfg),'-S',control,'-O','check',cfg['controller']],capture_output=True)
    if stop:
        if check.returncode==0:subprocess.run([*ssh_args(cfg),'-S',control,'-O','exit',cfg['controller']],check=True)
        return
    if check.returncode==0:return
    for port in [cfg['local_port'],cfg['api_port']]:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
            try:sock.bind(('127.0.0.1',port))
            except OSError:raise ManagerError('Local port '+str(port)+' is occupied; choose another port in setup')
    subprocess.run([*ssh_args(cfg),'-M','-S',control,'-o','ControlPersist=yes','-o','ExitOnForwardFailure=yes','-fNT','-L',f"127.0.0.1:{cfg['local_port']}:127.0.0.1:3501",'-L',f"127.0.0.1:{cfg['api_port']}:127.0.0.1:3510",cfg['controller']],check=True)


def connect(cfg,no_browser=False):
    if not doctor(cfg)['engine_installed']:raise ManagerError('Engine is not installed. Choose Deploy first.')
    tunnel(cfg);url='http://127.0.0.1:'+str(cfg['local_port'])
    with urllib.request.urlopen(url+'/api/v2/datasets',timeout=15) as response:
        if not isinstance(json.load(response).get('items'),list):raise ManagerError('Unexpected dashboard response')
    print('Internet Map:',url)
    if not no_browser:webbrowser.open(url)


def benchmark(cfg,dataset=None,mode='quick',run_id=None):
    if dataset is None:
        datasets=[d for d in api(cfg,'datasets')['items'] if d['state']=='ready' and d['unique_domains']>=3000000]
        if not datasets:raise ManagerError('Import a corpus of at least 3 million unique domains in the dashboard first.')
        for i,d in enumerate(datasets,1):print(i,d['name'],d['unique_domains'])
        dataset=datasets[int(input('Dataset number [1]: ') or '1')-1]['id']
    uuid.UUID(dataset)
    if run_id:uuid.UUID(run_id)
    result=remote(cfg,r'''
import json,shlex,subprocess,sys,time
b=json.load(sys.stdin);command=['/opt/internet-map/venv/bin/python','/opt/internet-map/infra/run-production-benchmark.py','--dataset',b['dataset'],'--mode',b['mode']]
if b.get('run_id'):command+=['--run',b['run_id']]
command+=['--warmup','15','--duration','45','--confirm-if-target'] if b['mode']=='quick' else ['--warmup','60','--duration','300']
unit='internet-map-benchmark-'+str(time.time_ns())
subprocess.run(['systemd-run','--unit='+unit,'--property=Nice=10','--property=MemoryMax=256M','--property=WorkingDirectory=/opt/internet-map',*command],check=True,stdout=subprocess.DEVNULL)
print(json.dumps({'unit':unit,'mode':b['mode'],'reports':'/api/v2/benchmarks','target_verified':False}))
''',{'dataset':dataset,'mode':mode,'run_id':run_id})
    print(result.strip());print('Quick results are preliminary. 5k/s requires two full five-minute confirmation windows.')


def acquire(cfg,count=20000000,benchmark_after=True):
    result=api(cfg,'acquisitions',{'count':count,'benchmark':benchmark_after})
    print(json.dumps(result,indent=2));print('Source acquisition continues on the controller. Track progress in Dataset.')


def setup(cfg,path):
    for field,label in [('controller','Controller SSH alias'),('ssh_config','SSH config file'),('repo','Internet Map repository'),('cnc_repo','CNC repository')]:cfg[field]=input(label+' ['+cfg[field]+']: ').strip() or cfg[field]
    for field in ('local_port','api_port'):cfg[field]=int(input(field+' ['+str(cfg[field])+']: ') or cfg[field])
    save(path,cfg);config(path);print('Saved:',path)


def cnc_shortcut(cfg,no_browser=False):
    entry=Path(cfg['cnc_repo']).expanduser()/'infra/cnc_manager.py'
    if not entry.is_file():raise ManagerError('CNC Manager source is missing')
    command=[sys.executable,str(entry)]
    if cfg.get('cnc_manager_config'):command+=['--config',cfg['cnc_manager_config']]
    if no_browser:command.append('--no-browser')
    subprocess.run(command,check=True)


def menu(cfg,path,no_browser=False):
    while True:
        print('\nINTERNET MAP MANAGER\n1 Open dashboard\n2 Deploy/update CNC + Internet Map (one fleet)\n3 Worker status / metrics\n4 Quick benchmark + automatic 5k confirmation\n5 Deployment history\n9 Acquire fresh Common Crawl sample + benchmark\n6 Diagnose connection\n7 Settings\n8 Stop managed tunnel\n10 CNC Manager ↔ Internet Map\n0 Exit')
        choice=input('Choose: ').strip()
        try:
            if choice=='0':return
            if choice=='1':connect(cfg,no_browser)
            elif choice=='2':deploy(cfg)
            elif choice=='3':print(json.dumps({'workers':api(cfg,'workers'),'metrics':api(cfg,'metrics')},indent=2))
            elif choice=='4':benchmark(cfg)
            elif choice=='5':print(json.dumps(api(cfg,'deployments'),indent=2))
            elif choice=='6':print(json.dumps(doctor(cfg),indent=2))
            elif choice=='7':setup(cfg,path);cfg=config(path)
            elif choice=='8':tunnel(cfg,True)
            elif choice=='9':acquire(cfg)
            elif choice=='10':cnc_shortcut(cfg,no_browser)
        except (ManagerError,OSError,ValueError,subprocess.SubprocessError) as error:print('Internet Map:',error)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',nargs='?',choices=['menu','setup','plan','doctor','deploy','deploy-workers','connect','status','deployments','benchmark','stop','acquire','acquire-ct','cnc'],default='menu')
    parser.add_argument('--config',type=Path,default=DEFAULT_CONFIG);parser.add_argument('--no-browser',action='store_true');parser.add_argument('--controller-only',action='store_true')
    parser.add_argument('--standalone',action='store_true',help='Explicitly deploy Internet Map without CNC')
    parser.add_argument('--fleet-state',type=Path,help='Existing DigitalOcean fleet directory containing token and inventory')
    parser.add_argument('--count',type=int,default=20000000);parser.add_argument('--no-benchmark',action='store_true')
    parser.add_argument('--log-url',action='append',help='Official RFC 6962 log URL; repeat to select sources')
    parser.add_argument('--dataset');parser.add_argument('--run',dest='run_id');parser.add_argument('--mode',choices=['quick','confirm'],default='quick')
    args=parser.parse_args();cfg=config(args.config);cfg['_config_path']=str(args.config.expanduser().resolve())
    if args.standalone:cfg.update(standalone=True,deployment_mode='standalone')
    if args.fleet_state:cfg['fleet_state_dir']=str(args.fleet_state.expanduser().resolve())
    if args.action=='cnc':cnc_shortcut(cfg,args.no_browser)
    elif args.action=='setup':setup(cfg,args.config)
    elif args.action=='plan':
        files=package_paths(Path(cfg['repo']),None if cfg.get('standalone') else Path(cfg['cnc_repo']));print(json.dumps({'controller':cfg['controller'],'transport':'cnc-rest','source_files':len(files),'creates_paid_servers':not cfg.get('standalone',False),'worker_ssh':not cfg.get('standalone',False),'deployment_mode':cfg.get('deployment_mode','unified')},indent=2))
    elif args.action=='doctor':print(json.dumps(doctor(cfg),indent=2))
    elif args.action=='deploy':deploy(cfg,args.controller_only)
    elif args.action=='deploy-workers':deploy_workers(cfg)
    elif args.action=='connect':connect(cfg,args.no_browser)
    elif args.action=='status':print(json.dumps({'workers':api(cfg,'workers'),'metrics':api(cfg,'metrics')},indent=2))
    elif args.action=='deployments':print(json.dumps(api(cfg,'deployments'),indent=2))
    elif args.action=='benchmark':benchmark(cfg,args.dataset,args.mode,args.run_id)
    elif args.action=='stop':tunnel(cfg,True)
    elif args.action=='acquire':acquire(cfg,args.count,not args.no_benchmark)
    elif args.action=='acquire-ct':print(json.dumps(api(cfg,'datasets/ctbulk',{'target_domains':args.count,'logs':args.log_url}),indent=2))
    else:menu(cfg,args.config,args.no_browser)


if __name__=='__main__':
    try:main()
    except (ManagerError,OSError,ValueError,subprocess.SubprocessError) as error:print('Internet Map Manager:',error,file=sys.stderr);sys.exit(1)
    except (KeyboardInterrupt,EOFError):print('\nStopped. Accepted server jobs continue independently.');sys.exit(130)
