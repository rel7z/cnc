#!/usr/bin/env python3
"""One-time Google authorization and automatic rclone provisioning for workers."""
import argparse, concurrent.futures, configparser, fcntl, hashlib, http.server, io, json, os, plistlib, secrets, shlex, shutil, subprocess, sys, threading, time, urllib.parse, urllib.request, urllib.error, webbrowser
from pathlib import Path
from worker_fleet import SUPPORT, private_json, profile, options, environment, bounded_command

PROFILE=Path.home()/'Library/Application Support/CNC Manager/drive-oauth-profile.json'
SETTINGS=SUPPORT/'drive.json'
WATCH_SETTINGS=SUPPORT/'drive-watch.json'
SSH_SETTINGS=SUPPORT/'drive-ssh.json'
NETWORK_SETTINGS=SUPPORT/'fleet-network.json'
CALLBACK='http://localhost:8080/api/config/gdrive/callback'
SLICE='''[Unit]
Description=CNC Drive protected resources
[Slice]
CPUWeight=500
IOWeight=500
MemoryAccounting=yes
MemoryMin=64M
MemoryLow=128M
'''
UNIT='''[Unit]
Description=CNC worker independent Google Drive uploader
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0
[Service]
Type=simple
ExecStart=/usr/bin/python3 /opt/cnc-drive/worker_drive_agent.py
Restart=always
RestartSec=5
TimeoutStopSec=660
KillMode=mixed
Slice=cncdrive.slice
UMask=0077
CPUWeight=500
IOWeight=500
Nice=5
IOSchedulingClass=best-effort
IOSchedulingPriority=6
MemoryAccounting=yes
MemoryMin=64M
MemoryLow=128M
MemoryHigh=512M
MemoryMax=1G
OOMScoreAdjust=-500
OOMPolicy=kill
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=read-only
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
RestrictSUIDSGID=yes
RestrictRealtime=yes
LockPersonality=yes
CapabilityBoundingSet=CAP_DAC_READ_SEARCH
AmbientCapabilities=
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
ReadWritePaths=/etc/cnc-drive /var/lib/cnc-drive
[Install]
WantedBy=multi-user.target
'''


def jump_host(inventory):
    saved=json.loads(SSH_SETTINGS.read_text()) if SSH_SETTINGS.exists() else {}
    jump=saved.get('jump_host') if saved.get('fleet_id')==inventory.get('fleet_id') else None
    if jump and jump not in {w['alias'] for w in inventory['workers']}:raise ValueError('Saved Drive jump host is not in this fleet')
    return jump


def jump_socket(inventory, jump):
    digest=hashlib.sha256((inventory.get('fleet_id','')+'\0'+inventory['ssh_config']+'\0'+jump).encode()).hexdigest()[:16]
    return SUPPORT/'ssh-control'/digest


def ssh_base(inventory):
    return [value.replace('ConnectTimeout=8','ConnectTimeout=30') for value in options(inventory)]


def ensure_drive_jump(inventory):
    jump=jump_host(inventory)
    if not jump:return
    path=jump_socket(inventory,jump)
    if path.parent.is_symlink():raise ValueError('Symlink SSH control directory refused')
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700);path.parent.chmod(0o700)
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        base=['ssh',*ssh_base(inventory),'-S',str(path)]
        env=environment(inventory)
        if subprocess.run(base+['-O','check',jump],capture_output=True,timeout=5,env=env).returncode==0:return
        if path.exists():
            if not path.is_socket():raise ValueError('Unsafe SSH control path')
            path.unlink()
        response=subprocess.run(base+['-o','ControlMaster=yes','-o','ControlPersist=300','-N','-f',jump],capture_output=True,timeout=45,env=env,stdin=subprocess.DEVNULL)
        if response.returncode:raise RuntimeError('Jump host connection could not be established')
        if subprocess.run(base+['-O','check',jump],capture_output=True,timeout=5,env=env).returncode:raise RuntimeError('Jump host control connection is not ready')


def drive_options(inventory, worker):
    """Reuse one authenticated jump connection; retain strict target host keys."""
    base=ssh_base(inventory);jump=jump_host(inventory)
    if jump:
        control=['-S',str(jump_socket(inventory,jump)),'-o','ControlMaster=auto','-o','ControlPersist=300']
        if jump!=worker['alias']:
            network=json.loads(NETWORK_SETTINGS.read_text()) if NETWORK_SETTINGS.exists() else {}
            peers=network.get('workers',{}) if network.get('fleet_id')==inventory.get('fleet_id') else {}
            peer=peers.get(worker['alias'],{});gateway=peers.get(jump,{})
            target=[]
            if peer.get('address')==worker.get('address') and peer.get('private_address') and peer.get('vpc_uuid') and peer['vpc_uuid']==gateway.get('vpc_uuid'):
                target=['-o','HostName='+peer['private_address'],'-o','HostKeyAlias='+worker['address']]
            proxy=shlex.join(['ssh',*base,*control,'-W','[%h]:%p',jump])
            return [*base,*target,'-o','ProxyCommand='+proxy]
        return [*base,*control]
    return base


def set_jump_host(inventory, alias):
    if alias!='none' and alias not in {w['alias'] for w in inventory['workers']}:raise ValueError('Choose a worker alias in this fleet, or none')
    private_json(SSH_SETTINGS,{'fleet_id':inventory.get('fleet_id'),'jump_host':None if alias=='none' else alias})
    print('Drive SSH jump host: '+alias,flush=True)


def drive_remote(inventory, worker, command, timeout=30):
    ensure_drive_jump(inventory)
    code,out,error=bounded_command(['ssh',*drive_options(inventory,worker),worker['alias'],command],timeout,environment(inventory))
    if code:raise RuntimeError('Drive SSH exit '+str(code)+': '+(error.strip() or out.strip() or 'command failed')[-2000:])
    return out.strip()


def google_request(url, data=None):
    try:
        with urllib.request.urlopen(urllib.request.Request(url,data=data),timeout=30) as response:return json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError('Google authorization failed (HTTP '+str(error.code)+'); reconnect Google Drive') from None


def refresh(saved):
    token=saved.get('oauth_token',{})
    if not token.get('refresh_token'):raise RuntimeError('Google login required')
    data=urllib.parse.urlencode(dict(client_id=saved['client_id'],client_secret=saved['client_secret'],refresh_token=token['refresh_token'],grant_type='refresh_token')).encode()
    fresh=google_request('https://oauth2.googleapis.com/token',data)
    return dict(token,**fresh,expiry=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(time.time()+fresh.get('expires_in',3600))))


def rclone_config(saved,token):
    # OAuth client_secret is a string option, not an obscured password option.
    # rclone passes it directly to Google. Keep it in the private config only.
    cfg=configparser.ConfigParser(interpolation=None)
    cfg['cnc']={'type':'drive','client_id':saved['client_id'],'client_secret':saved['client_secret'],'scope':'drive','token':json.dumps(token)}
    if saved.get('parent_folder_id'):cfg['cnc']['root_folder_id']=saved['parent_folder_id']
    out=io.StringIO();cfg.write(out);return out.getvalue()


def prepare_folder(saved,inventory,token):
    """Create the shared parent once, then pin its ID for every worker."""
    def api(path,payload=None):
        headers={'Authorization':'Bearer '+token['access_token']}
        if payload is not None:headers['Content-Type']='application/json'
        request=urllib.request.Request('https://www.googleapis.com/drive/v3/'+path,data=json.dumps(payload).encode() if payload is not None else None,headers=headers)
        with urllib.request.urlopen(request,timeout=30) as response:return json.load(response)
    def folder(parent,name):
        query="trashed=false and mimeType='application/vnd.google-apps.folder' and name='"+name.replace("'","\\'")+"' and '"+parent+"' in parents"
        rows=api('files?'+urllib.parse.urlencode({'q':query,'fields':'files(id,createdTime)','pageSize':1000}))['files']
        if rows:return min(rows,key=lambda row:(row.get('createdTime',''),row['id']))['id']
        return api('files',{'name':name,'mimeType':'application/vnd.google-apps.folder','parents':[parent]})['id']
    SUPPORT.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (SUPPORT/'drive-folders.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        base=folder(saved.get('parent_folder_id') or 'root','CNC Workers')
        ident=folder(base,inventory.get('fleet_id','workers'))
        private_json(SUPPORT/'drive-root.json',{'folder_id':ident,'base_id':base,'url':'https://drive.google.com/drive/folders/'+ident})
        return ident


def worker_settings(inventory,worker,folder_id=None):
    fleet=inventory.get('fleet_id','workers')
    settings={'rclone':'/usr/bin/rclone','rclone_config':'/etc/cnc-drive/rclone.conf','state_root':'/var/lib/cnc-drive','destination':'CNC Workers/'+fleet+'/'+worker['alias'],'sources':[{'directory':'/root','include':['wordpress.txt']},{'directory':'/root/outputs','include':['*.txt'],'prefix':'outputs'}]}
    if WATCH_SETTINGS.exists():
        from worker_drive_watch import load
        settings.update(load(WATCH_SETTINGS))
    aliases=sorted(w['alias'] for w in inventory['workers']) if inventory.get('workers') else [worker['alias']]
    settings.update(worker_alias=worker['alias'],workers=aliases)
    if 'combine' in settings:
        if not settings['combine']['publisher']:settings['combine']['publisher']=aliases[0]
        if settings['combine']['publisher'] not in aliases:raise ValueError('Combine publisher is not in this worker fleet')
        if settings['combine']['folder'].split('/')[0] in aliases:raise ValueError('Combined folder must be separate from worker upload folders')
    if folder_id:settings.update(drive_folder_id=folder_id,remote_path=worker['alias'])
    return settings


INSTALL='''import json,sys,os,subprocess,time,shutil,tempfile
from pathlib import Path
p=json.load(sys.stdin)
if not shutil.which('rclone'):
 subprocess.run(['apt-get','-o','Acquire::Retries=3','update','-qq'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
 subprocess.run(['apt-get','-o','DPkg::Lock::Timeout=120','install','-y','-qq','rclone'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
for directory in ['/etc/cnc-drive','/var/lib/cnc-drive','/opt/cnc-drive','/root/outputs']:
 q=Path(directory)
 if q.is_symlink():raise RuntimeError('Symlink installation refused')
 q.mkdir(parents=True,exist_ok=True,mode=0o700)
backup=Path('/etc/cnc-drive/backups')/str(time.time_ns())
for path,content,mode in [('/opt/cnc-drive/worker_drive_agent.py',p['agent'],0o700),('/opt/cnc-drive/worker_drive_combine.py',p['combiner'],0o700),('/etc/systemd/system/cncdrive.slice',p['slice'],0o644),('/etc/systemd/system/cnc-drive.service',p['unit'],0o644),('/etc/cnc-drive/worker.json',json.dumps(p['settings']),0o600)]+([('/etc/cnc-drive/rclone.conf',p['credentials'],0o600)] if p.get('credentials') else []):
 q=Path(path)
 if q.is_symlink():raise RuntimeError('Symlink configuration refused')
 if q.exists():
  if path.endswith('worker.json'):
   old=json.loads(q.read_text())
   if old.get('destination')==p['settings']['destination']:
    for key in ['drive_folder_id','remote_path','worker_alias','workers']:
     if key in p['settings']:old[key]=p['settings'][key]
   if p.get('update_watch'):
    for key in ['sources','combine']:
     if key in p['settings']:old[key]=p['settings'][key]
   content=json.dumps(old)
   if q.read_text()==content:continue
  if q.read_text()==content:continue
  backup.mkdir(parents=True,exist_ok=True,mode=0o700);shutil.copy2(q,backup/q.name)
 fd,name=tempfile.mkstemp(prefix='.install-',dir=q.parent)
 with os.fdopen(fd,'w') as out:out.write(content);out.flush();os.fsync(out.fileno())
 os.chmod(name,mode);os.replace(name,q)
subprocess.run(['systemctl','daemon-reload'],check=True)
subprocess.run(['systemctl','enable','cnc-drive.service'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
subprocess.run(['systemctl','restart','cnc-drive.service'],check=True)
print(json.dumps({'installed':True,'credentials':bool(p.get('credentials')),'service':subprocess.check_output(['systemctl','is-active','cnc-drive.service'],text=True).strip()}))
'''


def deploy(inventory, credentials=None, folder_id=None, update_watch=False):
    ensure_drive_jump(inventory)
    agent=Path(__file__).with_name('worker_drive_agent.py').read_text()
    combiner=Path(__file__).with_name('worker_drive_combine.py').read_text()
    def install(worker):
        payload={'agent':agent,'combiner':combiner,'unit':UNIT,'slice':SLICE,'settings':worker_settings(inventory,worker,folder_id),'credentials':credentials,'update_watch':update_watch}
        command=['ssh',*drive_options(inventory,worker),worker['alias'],'python3 -c '+shlex.quote(INSTALL)]
        try:
            result=subprocess.run(command,input=json.dumps(payload),capture_output=True,text=True,timeout=600,env=environment(inventory))
            if result.returncode:return worker['alias'],{'installed':False,'error':'Worker installation failed (exit '+str(result.returncode)+'); retry setup or check SSH and apt connectivity'}
            return worker['alias'],json.loads(result.stdout)
        except (subprocess.TimeoutExpired,ValueError):return worker['alias'],{'installed':False,'error':'Installation incomplete; retry setup'}
    results={}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        futures=[pool.submit(install,w) for w in inventory['workers']]
        for future in concurrent.futures.as_completed(futures):
            name,result=future.result();results[name]=result;print(name+': '+('service active'+('; Drive configured' if result.get('credentials') else '; waiting for Google login') if result.get('installed') else result['error']),flush=True)
    private_json(SUPPORT/'drive-deployment.json',results)
    if not all(r.get('installed') for r in results.values()):raise RuntimeError('Some Drive services could not be installed; retry setup')
    return results


DUMMY_VERIFY="""import json,os,subprocess,sys,tempfile,time
from pathlib import Path
with tempfile.TemporaryDirectory(prefix='cnc-drive-dummy-') as temporary:
 root=Path(temporary);source=root/'dummy-source';source.mkdir()
 original=source/'dummy.txt';original.write_text('CNC dummy reload verification\\n');os.utime(original,(time.time()-10,)*2)
 state=root/'state';state.mkdir();credentials=root/'dummy.conf';credentials.write_text('dummy local backend, no OAuth')
 started=root/'started';trace=root/'trace';fake=root/'dummy-rclone'
 fake.write_text('#!'+sys.executable+'\\nimport sys,time\\nfrom pathlib import Path\\n'+'target=sys.argv[sys.argv.index("copyto")+2]\\n'+'if target.endswith("/old.txt"):\\n Path('+repr(str(started))+').write_text("started")\\n time.sleep(30)\\n'+'with Path('+repr(str(trace))+').open("a") as output:output.write(target+"\\\\n")\\n')
 fake.chmod(0o700)
 config={'rclone':str(fake),'rclone_config':str(credentials),'state_root':str(state),'destination':'dummy-worker','sources':[{'directory':str(source),'include':['dummy.txt'],'rename':{'dummy.txt':'old.txt'}}]}
 config_path=root/'worker.json';config_path.write_text(json.dumps(config))
 def save():
  staging=root/'next.json';staging.write_text(json.dumps(config));os.replace(staging,config_path)
 def wait_for(predicate):
  deadline=time.monotonic()+10
  while time.monotonic()<deadline:
   if predicate():return
   time.sleep(0.05)
  raise RuntimeError('Dummy reload verification timed out')
 with (root/'dummy.log').open('w') as log:
  process=subprocess.Popen([sys.executable,str(q),'--config',str(config_path)],stdout=log,stderr=log)
  try:
   wait_for(started.exists)
   config['sources'][0]['rename']={'dummy.txt':'new.txt'};save()
   wait_for(lambda:trace.exists() and '/new.txt' in trace.read_text())
   wait_for(lambda:(state/'status.json').exists())
   next_source=root/'dummy-next';next_source.mkdir();next_file=next_source/'next.txt';next_file.write_text('second dummy source');os.utime(next_file,(time.time()-10,)*2)
   config['sources']=[{'directory':str(next_source),'include':['next.txt'],'prefix':'new-prefix','rename':{'next.txt':'final.txt'}}];config['remote_path']='dummy-new-target';save()
   wait_for(lambda:'cnc:dummy-new-target/new-prefix/final.txt' in trace.read_text())
   wait_for(lambda:not list(state.glob('upload-*')))
   if '/old.txt' in trace.read_text() or original.read_text()!='CNC dummy reload verification\\n' or next_file.read_text()!='second dummy source':raise RuntimeError('Dummy source preservation failed')
  finally:
   process.terminate()
   try:process.wait(timeout=5)
   except subprocess.TimeoutExpired:process.kill();process.wait()
"""

# Deliberately separate from INSTALL: no provisioning, credentials, watched-file
# reads, worker jobs, or monitoring changes during an uploader-only patch.
PATCH_AGENT='''import hashlib,json,os,shutil,subprocess,sys,tempfile,time
from pathlib import Path
p=json.load(sys.stdin);q=Path('/opt/cnc-drive/worker_drive_agent.py')
if q.is_symlink() or q.parent.is_symlink() or not q.is_file():raise RuntimeError('Existing uploader required')
data=p['agent'].encode()
if hashlib.sha256(data).hexdigest()!=p['sha256']:raise RuntimeError('Patch checksum mismatch')
backup=Path('/etc/cnc-drive/backups')/('agent-'+str(time.time_ns()))
backup.mkdir(parents=True,mode=0o700);shutil.copy2(q,backup/q.name)
fd,name=tempfile.mkstemp(prefix='.patch-',dir=q.parent)
try:
 with os.fdopen(fd,'wb') as out:out.write(data);out.flush();os.fsync(out.fileno())
 os.chmod(name,0o700);os.replace(name,q)
 exec(compile(p['verify'],'dummy-verification','exec'))
 subprocess.run(['systemctl','restart','cnc-drive.service'],check=True)
 subprocess.run(['systemctl','is-active','--quiet','cnc-drive.service'],check=True)
 actual=hashlib.sha256(q.read_bytes()).hexdigest()
 if actual!=p['sha256']:raise RuntimeError('Installed checksum mismatch')
except BaseException:
 shutil.copy2(backup/q.name,q)
 subprocess.run(['systemctl','restart','cnc-drive.service'],check=False)
 raise
finally:Path(name).unlink(missing_ok=True)
print(json.dumps({'installed':True,'sha256':actual,'backup':str(backup),'dummy_verified':True}))
'''

PATCH_COMBINER='''import hashlib,json,os,shutil,subprocess,sys,tempfile,time
from pathlib import Path
p=json.load(sys.stdin);q=Path('/opt/cnc-drive/worker_drive_combine.py')
if q.is_symlink() or q.parent.is_symlink() or not q.parent.is_dir():raise RuntimeError('Unsafe combiner installation path')
previous=q.exists()
if previous and not q.is_file():raise RuntimeError('Combiner destination is not a file')
data=p['agent'].encode()
if hashlib.sha256(data).hexdigest()!=p['sha256']:raise RuntimeError('Combiner checksum mismatch')
compile(data,str(q),'exec')
backup=Path('/etc/cnc-drive/backups')/('combiner-'+str(time.time_ns()));backup.mkdir(parents=True,mode=0o700)
if previous:shutil.copy2(q,backup/q.name)
(backup/'rollback.json').write_text(json.dumps({'previous_file':previous}));(backup/'rollback.json').chmod(0o600)
fd,name=tempfile.mkstemp(prefix='.combiner-',dir=q.parent)
try:
 with os.fdopen(fd,'wb') as out:out.write(data);out.flush();os.fsync(out.fileno())
 os.chmod(name,0o700);os.replace(name,q)
 subprocess.run(['systemctl','restart','cnc-drive.service'],check=True)
 subprocess.run(['systemctl','is-active','--quiet','cnc-drive.service'],check=True)
 actual=hashlib.sha256(q.read_bytes()).hexdigest()
 if actual!=p['sha256']:raise RuntimeError('Installed combiner checksum mismatch')
except BaseException:
 if previous:shutil.copy2(backup/q.name,q)
 else:q.unlink(missing_ok=True)
 subprocess.run(['systemctl','restart','cnc-drive.service'],check=False)
 raise
finally:Path(name).unlink(missing_ok=True)
print(json.dumps({'combiner_installed':True,'sha256':actual,'backup':str(backup),'syntax_verified':True}))
'''

PATCH_SERVICE='''import hashlib,json,os,shutil,subprocess,sys,tempfile,time
from pathlib import Path
p=json.load(sys.stdin)
allowed={'/opt/cnc-drive/worker_drive_agent.py','/etc/systemd/system/cnc-drive.service','/etc/systemd/system/cncdrive.slice'}
if set(p['files'])!=allowed:raise RuntimeError('Invalid service patch paths')
expected={name:hashlib.sha256(item['content'].encode()).hexdigest() for name,item in p['files'].items()}
if hashlib.sha256(json.dumps(expected,sort_keys=True).encode()).hexdigest()!=p['sha256']:raise RuntimeError('Service payload checksum mismatch')
compile(p['files']['/opt/cnc-drive/worker_drive_agent.py']['content'],'worker_drive_agent.py','exec')
backup=Path('/etc/cnc-drive/backups')/('service-'+str(time.time_ns()));backup.mkdir(parents=True,mode=0o700)
previous={};changed=[]
def verify():
 fields=['ActiveState','SubState','CPUWeight','IOWeight','MemoryMin','MemoryLow','MemoryHigh','MemoryMax','OOMScoreAdjust','NoNewPrivileges','ProtectSystem','ProtectHome','KillMode','Restart','Slice','ControlGroup']
 r=subprocess.run(['systemctl','show','cnc-drive.service','--no-pager','--property='+','.join(fields)],capture_output=True,text=True,check=True)
 values=dict(line.split('=',1) for line in r.stdout.splitlines() if '=' in line)
 required={'ActiveState':'active','SubState':'running','CPUWeight':'500','IOWeight':'500','MemoryMin':str(64*1024*1024),'MemoryLow':str(128*1024*1024),'MemoryHigh':str(512*1024*1024),'MemoryMax':str(1024*1024*1024),'OOMScoreAdjust':'-500','NoNewPrivileges':'yes','ProtectSystem':'strict','ProtectHome':'read-only','KillMode':'mixed','Restart':'always','Slice':'cncdrive.slice'}
 if any(values.get(k)!=v for k,v in required.items()):raise RuntimeError('Service protection verification failed')
 for group in ('cncdrive.slice',values['ControlGroup'].lstrip('/')):
  actual=(Path('/sys/fs/cgroup')/group/'memory.low').read_text().strip()
  if int(actual)!=128*1024*1024:raise RuntimeError('Kernel memory protection not applied')
 subprocess.run(['systemctl','is-enabled','--quiet','cnc-drive.service'],check=True)
 return values
unchanged=all(Path(name).is_file() and not Path(name).is_symlink() and hashlib.sha256(Path(name).read_bytes()).hexdigest()==sha for name,sha in expected.items())
if unchanged:
 try:
  properties=verify()
  print(json.dumps({'service_hardened':True,'sha256':p['sha256'],'unchanged':True,'properties':properties}));sys.exit(0)
 except (OSError,RuntimeError,subprocess.SubprocessError):pass
try:
 for name,item in p['files'].items():
  q=Path(name)
  if q.is_symlink() or q.parent.is_symlink() or not q.parent.is_dir():raise RuntimeError('Unsafe service patch path')
  previous[name]=q.exists()
  if q.exists():shutil.copy2(q,backup/q.name)
  fd,tmp=tempfile.mkstemp(prefix='.protect-',dir=q.parent)
  try:
   with os.fdopen(fd,'w') as out:out.write(item['content']);out.flush();os.fsync(out.fileno())
   os.chmod(tmp,item['mode']);os.replace(tmp,q);changed.append(name)
  finally:Path(tmp).unlink(missing_ok=True)
 (backup/'rollback.json').write_text(json.dumps(previous));(backup/'rollback.json').chmod(0o600)
 subprocess.run(['systemd-analyze','verify','/etc/systemd/system/cncdrive.slice','/etc/systemd/system/cnc-drive.service'],check=True,capture_output=True,text=True)
 subprocess.run(['systemctl','daemon-reload'],check=True)
 subprocess.run(['systemctl','enable','cnc-drive.service'],check=True,capture_output=True)
 subprocess.run(['systemctl','restart','cnc-drive.service'],check=True,timeout=700)
 time.sleep(1)
 properties=verify()
 actual={name:hashlib.sha256(Path(name).read_bytes()).hexdigest() for name in expected}
 if actual!=expected:raise RuntimeError('Installed service checksum mismatch')
except BaseException:
 for name in reversed(changed):
  q=Path(name)
  if previous[name]:shutil.copy2(backup/q.name,q)
  else:q.unlink(missing_ok=True)
 subprocess.run(['systemctl','daemon-reload'],check=False)
 subprocess.run(['systemctl','restart','cnc-drive.service'],check=False,timeout=700)
 raise
print(json.dumps({'service_hardened':True,'sha256':p['sha256'],'backup':str(backup),'properties':properties}))
'''

UPDATE_WATCH='''import hashlib,json,os,shutil,sys,tempfile,time
from pathlib import Path
p=json.load(sys.stdin);q=Path('/etc/cnc-drive/worker.json')
if q.is_symlink() or q.parent.is_symlink():raise RuntimeError('Symlink configuration refused')
old=json.loads(q.read_text());old.update(p['watch'])
if p.get('worker_alias'):old['worker_alias']=p['worker_alias']
if p.get('workers'):old['workers']=p['workers']
content=json.dumps(old).encode()
backup=q.parent/'backups'/('watch-'+str(time.time_ns()))
backup.mkdir(parents=True,mode=0o700);shutil.copy2(q,backup/q.name)
fd,name=tempfile.mkstemp(prefix='.watch-',dir=q.parent)
try:
 with os.fdopen(fd,'wb') as out:out.write(content);out.flush();os.fsync(out.fileno())
 os.chmod(name,0o600);os.replace(name,q)
 saved=json.loads(q.read_text())
 actual=hashlib.sha256(json.dumps({k:saved[k] for k in p['watch']},sort_keys=True).encode()).hexdigest()
 if actual!=p['sha256']:raise RuntimeError('Settings checksum mismatch')
finally:Path(name).unlink(missing_ok=True)
print(json.dumps({'applied':True,'sha256':actual}))
'''

UPDATE_CREDENTIALS='''import configparser,hashlib,io,json,os,shutil,subprocess,sys,tempfile,time
from pathlib import Path
p=json.load(sys.stdin);q=Path('/etc/cnc-drive/rclone.conf')
if q.is_symlink() or q.parent.is_symlink():raise RuntimeError('Symlink credentials refused')
config=configparser.ConfigParser(interpolation=None);config.read(q)
if not config.has_section('cnc'):raise RuntimeError('Existing Drive remote required')
backup=q.parent/'backups'/('credentials-'+str(time.time_ns()))
backup.mkdir(parents=True,mode=0o700);shutil.copy2(q,backup/q.name)
for key,value in p['credentials'].items():config['cnc'][key]=value
output=io.StringIO();config.write(output)
fd,name=tempfile.mkstemp(prefix='.credentials-',dir=q.parent)
try:
 with os.fdopen(fd,'w') as out:out.write(output.getvalue());out.flush();os.fsync(out.fileno())
 os.chmod(name,0o600);os.replace(name,q)
 saved=configparser.ConfigParser(interpolation=None);saved.read(q)
 actual=hashlib.sha256(json.dumps({k:saved['cnc'][k] for k in p['credentials']},sort_keys=True).encode()).hexdigest()
 if actual!=p['sha256']:raise RuntimeError('Credential update verification failed')
 subprocess.run(['systemctl','restart','cnc-drive.service'],check=True)
 subprocess.run(['systemctl','is-active','--quiet','cnc-drive.service'],check=True)
except BaseException:
 shutil.copy2(backup/q.name,q)
 subprocess.run(['systemctl','restart','cnc-drive.service'],check=False)
 raise
finally:Path(name).unlink(missing_ok=True)
print(json.dumps({'credentials_updated':True,'sha256':actual,'backup':str(backup)}))
'''

VERIFY_DRIVE_DUMMY='''import hashlib,importlib.util,json,os,subprocess,sys,tempfile,time
from pathlib import Path
p=json.load(sys.stdin)
module=importlib.util.spec_from_file_location('cnc_dummy_agent','/opt/cnc-drive/worker_drive_agent.py')
agent=importlib.util.module_from_spec(module);module.loader.exec_module(agent)
saved=json.loads(Path('/etc/cnc-drive/worker.json').read_text())
config={k:saved[k] for k in ('rclone','rclone_config','destination','remote_path','drive_folder_id') if k in saved}
with tempfile.TemporaryDirectory(prefix='cnc-drive-dummy-google-',dir='/var/lib/cnc-drive') as temporary:
 root=Path(temporary);source=root/'dummy-source';source.mkdir()
 name=p['name']
 if Path(name).name!=name or not name.startswith('CNC-DUMMY-'):raise ValueError('Invalid dummy filename')
 file=source/name;file.write_text(p['content']);os.utime(file,(time.time()-10,)*2)
 config.update(state_root=str(root/'dummy-state'),sources=[{'directory':str(source),'include':[name],'prefix':'_cnc_dummy_checks'}])
 def run(command,**kwargs):
  for flag in ('--retries','--low-level-retries'):command[command.index(flag)+1]='1'
  kwargs['timeout']=60
  return subprocess.run(command,**kwargs)
 result=agent.cycle(config,run)
 if result['status']!='connected' or len(result['files'])!=1 or result['files'][0]['status']!='verified':raise RuntimeError('Dummy Google upload failed')
 relative=(config.get('remote_path') or config['destination']).rstrip('/')+'/_cnc_dummy_checks/'+name
 command=[config.get('rclone','/usr/bin/rclone'),'--config',config['rclone_config'],'cat','cnc:'+relative,'--retries','1','--low-level-retries','1','--contimeout','15s','--timeout','30s','--log-level','ERROR']
 if config.get('drive_folder_id'):command+=['--drive-root-folder-id',config['drive_folder_id']]
 response=subprocess.run(command,capture_output=True,timeout=60)
 actual=hashlib.sha256(response.stdout).hexdigest()
 if response.returncode or actual!=p['sha256'] or file.read_text()!=p['content']:raise RuntimeError('Dummy Google readback mismatch')
 print(json.dumps({'verified':True,'sha256':actual,'dummy_path':relative,'drive_folder_id':config.get('drive_folder_id'),'bytes':len(response.stdout)}))
'''


def update_existing(inventory, script, payload, success_key):
    ensure_drive_jump(inventory)
    def update(worker):
        try:
            worker_payload=dict(payload)
            if success_key in ('applied','service_verified'):worker_payload.update(worker_alias=worker['alias'],workers=sorted(w['alias'] for w in inventory['workers']))
            response=subprocess.run(['ssh',*drive_options(inventory,worker),worker['alias'],'python3 -c '+shlex.quote(script)],input=json.dumps(worker_payload),capture_output=True,text=True,timeout=780 if success_key=='service_hardened' else 240 if success_key=='service_verified' else 180 if success_key=='verified' else 120,env=environment(inventory))
            if response.returncode:raise RuntimeError('SSH update failed')
            result=json.loads(response.stdout)
            if not result.get(success_key) or result.get('sha256')!=payload['sha256']:raise ValueError('Update verification failed')
            return worker['alias'],result
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):return worker['alias'],{success_key:False}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:results=dict(pool.map(update,inventory['workers']))
    for alias,result in sorted(results.items()):print(alias+': '+('verified' if result.get(success_key) else 'update failed; will retry'),flush=True)
    receipt={'installed':'drive-agent-patch.json','combiner_installed':'drive-combiner-patch.json','service_hardened':'drive-service-protection.json','service_verified':'drive-service-verification.json','applied':'drive-watch-apply.json','credentials_updated':'drive-credentials-repair.json','verified':'drive-dummy-google-proof.json'}[success_key]
    private_json(SUPPORT/receipt,results)
    if not all(r.get(success_key) for r in results.values()):raise RuntimeError('Some workers could not be updated')
    return results


def patch_agent(inventory):
    data=Path(__file__).with_name('worker_drive_agent.py').read_text()
    return update_existing(inventory,PATCH_AGENT,{'agent':data,'sha256':hashlib.sha256(data.encode()).hexdigest(),'verify':DUMMY_VERIFY},'installed')


def patch_combiner(inventory):
    data=Path(__file__).with_name('worker_drive_combine.py').read_text()
    return update_existing(inventory,PATCH_COMBINER,{'agent':data,'sha256':hashlib.sha256(data.encode()).hexdigest()},'combiner_installed')


def protect_service(inventory):
    files={'/opt/cnc-drive/worker_drive_agent.py':{'content':Path(__file__).with_name('worker_drive_agent.py').read_text(),'mode':0o700},'/etc/systemd/system/cnc-drive.service':{'content':UNIT,'mode':0o644},'/etc/systemd/system/cncdrive.slice':{'content':SLICE,'mode':0o644}}
    digests={name:hashlib.sha256(item['content'].encode()).hexdigest() for name,item in files.items()}
    sha=hashlib.sha256(json.dumps(digests,sort_keys=True).encode()).hexdigest()
    return update_existing(inventory,PATCH_SERVICE,{'files':files,'sha256':sha},'service_hardened')


def verify_service(inventory):
    content='CNC service protection: dummy content only.\n'
    payload={'unit':UNIT,'content':content,'sha256':hashlib.sha256(content.encode()).hexdigest()}
    script=Path(__file__).with_name('worker_drive_service_check.py').read_text()
    return update_existing(inventory,script,payload,'service_verified')


def repair_credentials(inventory):
    settings=json.loads(SETTINGS.read_text())
    if not settings.get('enabled'):raise RuntimeError('Drive is not enabled')
    saved=json.loads(Path(settings['profile']).read_text())
    token=refresh(saved)
    credentials={'client_id':saved['client_id'],'client_secret':saved['client_secret'],'token':json.dumps(token)}
    sha=hashlib.sha256(json.dumps(credentials,sort_keys=True).encode()).hexdigest()
    # Merge only OAuth fields. Keep each worker's remote/root folder settings.
    return update_existing(inventory,UPDATE_CREDENTIALS,{'credentials':credentials,'sha256':sha},'credentials_updated')


def verify_drive_dummy(inventory):
    content='CNC Google Drive verification: dummy content only.\n'
    payload={'name':'CNC-DUMMY-'+str(time.time_ns())+'.txt','content':content,'sha256':hashlib.sha256(content.encode()).hexdigest()}
    return update_existing(inventory,VERIFY_DRIVE_DUMMY,payload,'verified')


def apply_watch(inventory, watch):
    from worker_drive_watch import validate
    watch=validate(watch)
    aliases=sorted(w['alias'] for w in inventory['workers'])
    if watch['combine']['publisher'] and watch['combine']['publisher'] not in aliases:raise ValueError('Combine publisher is not in this worker fleet')
    if watch['combine']['folder'].split('/')[0] in aliases:raise ValueError('Combined folder must be separate from worker upload folders')
    if not watch['combine']['publisher']:watch['combine']['publisher']=aliases[0]
    sha=hashlib.sha256(json.dumps(watch,sort_keys=True).encode()).hexdigest()
    result=update_existing(inventory,UPDATE_WATCH,{'watch':watch,'sha256':sha},'applied')
    private_json(WATCH_SETTINGS,watch)
    return result


def watch_settings(inventory, path, apply=None, sleep=time.sleep, inventory_loader=None, skip_initial=False):
    """Poll only the settings JSON; never open any configured source folder."""
    from worker_drive_watch import load
    apply=apply or apply_watch
    last=None;pending=None;retry_at=0
    if skip_initial:
        try:last=json.dumps(load(path),sort_keys=True)
        except (OSError,ValueError):pass
    while True:
        try:
            watch=load(path)
            signature=json.dumps(watch,sort_keys=True)
            if signature!=last:
                # Require the same valid settings on two polls while saving.
                if signature!=pending:pending=signature;retry_at=0
                elif time.monotonic()>=retry_at:
                    try:apply(inventory_loader() if inventory_loader else inventory,watch)
                    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError):
                        retry_at=time.monotonic()+30
                        print('Drive settings: apply incomplete; retrying in 30 seconds',flush=True)
                    else:last=signature;print('Drive settings: applied to all workers',flush=True)
            else:pending=None
        except (OSError,ValueError):pending=None
        sleep(2)


def install_settings_watcher(path, profile_path, preserve_remote=False):
    if sys.platform!='darwin':return
    label='com.cnc.workers-drive-settings'
    target=Path.home()/'Library/LaunchAgents'/(label+'.plist')
    target.parent.mkdir(parents=True,exist_ok=True)
    if target.is_symlink():raise ValueError('Symlink LaunchAgent refused')
    SUPPORT.mkdir(parents=True,exist_ok=True,mode=0o700)
    log=SUPPORT/'drive-settings-watcher.log'
    if log.is_symlink():raise ValueError('Symlink watcher log refused')
    fd=os.open(log,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600);os.fchmod(fd,0o600);os.close(fd)
    definition={'Label':label,'ProgramArguments':[sys.executable,str(Path(__file__).resolve()),'watch','--watch-file',str(Path(path).resolve()),'--profile',str(Path(profile_path).resolve())],'RunAtLoad':True,'KeepAlive':True,'ThrottleInterval':10,'StandardOutPath':str(log),'StandardErrorPath':str(log),'Umask':0o077}
    if preserve_remote:definition['ProgramArguments'].append('--skip-initial-apply')
    data=plistlib.dumps(definition)
    domain='gui/'+str(os.getuid())
    # Reuse an identical running service; a path/interpreter change replaces it.
    if target.exists() and target.read_bytes()==data:
        if subprocess.run(['launchctl','print',domain+'/'+label],capture_output=True).returncode==0:return
    else:
        subprocess.run(['launchctl','bootout',domain+'/'+label],capture_output=True)
        target.write_bytes(data);target.chmod(0o600)
    subprocess.run(['launchctl','bootstrap',domain,str(target)],check=True,capture_output=True)


def restore_if_enabled(inventory, update_watch=False):
    if not SETTINGS.exists():return False
    settings=json.loads(SETTINGS.read_text())
    if not settings.get('enabled'):return False
    saved=json.loads(Path(settings['profile']).read_text())
    folder_id=None
    try:
        token=refresh(saved);folder_id=prepare_folder(saved,inventory,token);credentials=rclone_config(saved,token)
    except RuntimeError:credentials=None
    deploy(inventory,credentials,folder_id,update_watch=update_watch)
    if not credentials:raise RuntimeError('Worker Drive service installed; Google consent required before deployment is Drive-ready')
    return True


def authorize(profile_path,inventory):
    saved=json.loads(Path(profile_path).read_text());state=secrets.token_urlsafe(32)
    event=threading.Event();outcome={}
    params={'client_id':saved['client_id'],'redirect_uri':CALLBACK,'response_type':'code','scope':'https://www.googleapis.com/auth/drive','access_type':'offline','prompt':'consent','state':state}
    if saved.get('preferred_account'):params['login_hint']=saved['preferred_account']
    auth_url='https://accounts.google.com/o/oauth2/v2/auth?'+urllib.parse.urlencode(params)
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            parsed=urllib.parse.urlsplit(self.path);q=urllib.parse.parse_qs(parsed.query)
            if self.headers.get('Host')=='localhost:8080' and parsed.path=='/drive-connect' and not event.is_set():
                self.send_response(302);self.send_header('Location',auth_url);self.send_header('Cache-Control','no-store');self.send_header('Referrer-Policy','no-referrer');self.send_header('Content-Length','0');self.end_headers();return
            if len(self.path)>16384 or event.is_set() or self.headers.get('Host')!='localhost:8080' or parsed.path!='/api/config/gdrive/callback' or not secrets.compare_digest(q.get('state',[''])[0],state):
                self.send_error(400,'Start a fresh CNC Workers Google connection');return
            try:
                if q.get('error') or not q.get('code'):raise RuntimeError('Google authorization was declined')
                body=urllib.parse.urlencode(dict(code=q['code'][0],client_id=saved['client_id'],client_secret=saved['client_secret'],redirect_uri=CALLBACK,grant_type='authorization_code')).encode()
                token=google_request('https://oauth2.googleapis.com/token',body)
                if not token.get('refresh_token'):raise RuntimeError('Google did not return a renewable session')
                token['expiry']=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(time.time()+token.get('expires_in',3600)))
                request=urllib.request.Request('https://www.googleapis.com/drive/v3/about?fields=user(emailAddress)',headers={'Authorization':'Bearer '+token['access_token']})
                with urllib.request.urlopen(request,timeout=30) as response:email=json.load(response)['user']['emailAddress']
                if saved.get('preferred_account') and email.lower()!=saved['preferred_account'].lower():raise RuntimeError('Choose the saved CNC Google account')
                saved['oauth_token']=token;saved['enabled']=True
                private_json(profile_path,saved);outcome['token']=token
                message='Google Drive connected. CNC Workers is installing the session on your workers.';code=200
            except Exception as error:
                message=str(error) if isinstance(error,RuntimeError) else 'Google connection failed; please retry';outcome['error']=message;code=400
            data=message.encode();self.send_response(code);self.send_header('Content-Type','text/plain; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('Referrer-Policy','no-referrer');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);event.set()
    try:server=http.server.ThreadingHTTPServer(('127.0.0.1',8080),Handler)
    except OSError:
        if os.uname().sysname=='Darwin':
            # Reclaim only CNC Manager's obsolete local callback, never an
            # unknown listener or a cloud service. It can be started again.
            subprocess.run(['launchctl','bootout','gui/'+str(os.getuid())+'/com.cnc.dashboard-manager'],capture_output=True)
        for attempt in range(20):
            try:server=http.server.ThreadingHTTPServer(('127.0.0.1',8080),Handler);break
            except OSError:
                if attempt==19:raise RuntimeError('Local port 8080 is occupied; no unrelated listener was stopped') from None
                time.sleep(0.25)
    server.daemon_threads=True
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    # Private handoff file; never print the authorization URL/state or code.
    private_json(SUPPORT/'drive-connect.json',{'url':auth_url,'created_at':time.time()})
    webbrowser.open('http://localhost:8080/drive-connect')
    print('Google connection ready. Complete consent in the browser; waiting up to 15 minutes.',flush=True)
    try:
        if not event.wait(900):raise RuntimeError('Google login timed out; reconnect when ready')
    finally:server.shutdown();server.server_close();(SUPPORT/'drive-connect.json').unlink(missing_ok=True)
    if outcome.get('error'):raise RuntimeError(outcome['error'])
    folder_id=prepare_folder(saved,inventory,outcome['token'])
    deploy(inventory,rclone_config(saved,outcome['token']),folder_id)
    print('Drive credentials installed on every worker.',flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('action',choices=['setup','connect','status','configure','patch','watch','install-watch','repair-credentials','verify-drive-dummy','patch-combiner','set-jump-host','protect-service','verify-service']);parser.add_argument('--skip-initial-apply',action='store_true');parser.add_argument('--jump-host');parser.add_argument('--watch-file',type=Path);parser.add_argument('--apply',action='store_true');parser.add_argument('--profile',type=Path,default=SUPPORT/'workers.json');parser.add_argument('--google-profile',type=Path,default=PROFILE);args=parser.parse_args();inventory=profile(args.profile)
    if args.action=='set-jump-host':
        if not args.jump_host:raise ValueError('Choose --jump-host WORKER_ALIAS, or none')
        set_jump_host(inventory,args.jump_host)
        if args.watch_file:install_settings_watcher(args.watch_file,args.profile,preserve_remote=True)
        return
    if args.action=='patch':patch_agent(inventory);return
    if args.action=='patch-combiner':patch_combiner(inventory);return
    if args.action=='protect-service':protect_service(inventory);return
    if args.action=='verify-service':verify_service(inventory);return
    if args.action=='repair-credentials':repair_credentials(inventory);return
    if args.action=='verify-drive-dummy':verify_drive_dummy(inventory);return
    if args.action in ('watch','install-watch'):
        if not args.watch_file:raise ValueError('Choose a JSON watch file with --watch-file')
        if args.action=='watch':watch_settings(inventory,args.watch_file,inventory_loader=lambda:profile(args.profile),skip_initial=args.skip_initial_apply)
        else:install_settings_watcher(args.watch_file,args.profile)
        return
    if args.action=='configure':
        if not args.watch_file:raise ValueError('Choose a JSON watch file with --watch-file')
        from worker_drive_watch import load
        watch=load(args.watch_file)
        aliases=sorted(w['alias'] for w in inventory['workers'])
        if watch['combine']['publisher'] and watch['combine']['publisher'] not in aliases:raise ValueError('Combine publisher is not in this worker fleet')
        if watch['combine']['folder'].split('/')[0] in aliases:raise ValueError('Combined folder must be separate from worker upload folders')
        print(json.dumps(watch,indent=2))
        if not args.apply:
            print('Validated only. No local defaults or live workers changed. Add --apply to install later.');return
        apply_watch(inventory,watch)
        install_settings_watcher(args.watch_file,args.profile)
        return
    if args.action=='status':
        for worker in inventory['workers']:
            try:print(worker['alias']+': '+drive_remote(inventory,worker,"cat /var/lib/cnc-drive/status.json"))
            except RuntimeError:print(worker['alias']+': service status unavailable')
        return
    private_json(SETTINGS,{'enabled':True,'profile':str(args.google_profile)})
    if args.action=='connect':authorize(args.google_profile,inventory)
    else:restore_if_enabled(inventory)

if __name__=='__main__':
    try:main()
    except (RuntimeError,ValueError,OSError) as error:raise SystemExit('CNC Drive: '+str(error))
