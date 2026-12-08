"""Deploy the permanent GET service over the CNC REST/task connection, never SSH."""
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shlex
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.error
import urllib.request

ROOT=Path('/var/lib/internet-map-deploy')

BOOTSTRAP=r'''
import hashlib,os,runpy,sys,tarfile,tempfile
from pathlib import Path
archive=Path(sys.argv[1])
if hashlib.sha256(archive.read_bytes()).hexdigest()!=sys.argv[2]:raise RuntimeError('Deployment package checksum mismatch')
root=Path('/var/lib/internet-map-deploy');root.mkdir(mode=0o700,exist_ok=True);root.chmod(0o700)
stage=Path(tempfile.mkdtemp(prefix='install-',dir=root))
with tarfile.open(archive) as package:
 members=package.getmembers()
 if {m.name for m in members}!={'agent','deploy.py','cnc_deploy.py','config.json'} or any(not m.isfile() or m.size>33554432 for m in members):raise RuntimeError('Invalid deployment package')
 package.extractall(stage,filter='data')
sys.argv=[str(stage/'cnc_deploy.py'),'--install',str(stage),str(archive)]
runpy.run_path(str(stage/'cnc_deploy.py'),run_name='__main__')
'''


def request(origin,path,body=None):
    parsed=urllib.parse.urlsplit(origin)
    import ipaddress
    if parsed.username or parsed.password or parsed.path not in ('','/') or parsed.query or parsed.fragment:raise ValueError('Invalid CNC origin')
    if parsed.scheme!='http' or not ipaddress.ip_address(parsed.hostname).is_private:raise ValueError('CNC origin must be a private HTTP IP')
    headers={'Content-Type':'application/json'}
    key=os.environ.get('CNC_REST_API_KEY')
    if key:headers['Authorization']='Bearer '+key
    req=urllib.request.Request(origin.rstrip('/')+'/api/'+path,data=json.dumps(body).encode() if body is not None else None,headers=headers)
    with urllib.request.urlopen(req,timeout=20) as response:return json.load(response)


def configure(origin):
    from .deploy import peer_connection
    workers=request(origin,'workers')
    if not isinstance(workers,list) or not workers:raise RuntimeError('No CNC workers registered')
    (ROOT/'tokens').mkdir(parents=True,mode=0o700,exist_ok=True)
    fleet={'transport':'cnc','cnc_url':origin,'workers':{}}
    with peer_connection() as db:
        for worker in workers:
            if worker.get('status') not in ('online','busy'):continue
            raw=worker['id'];name='get-'+raw
            import re
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',raw):raise ValueError('Unsupported CNC worker identifier')
            address=worker['address'];ip=urllib.parse.urlsplit('//'+address).hostname
            import ipaddress
            if not ipaddress.ip_address(ip).is_private:raise ValueError('CNC worker has no private IP')
            path=ROOT/'tokens'/(name+'.json')
            if path.exists():token=json.loads(path.read_text())['token']
            else:
                token=secrets.token_urlsafe(32);path.write_text(json.dumps({'token':token}));path.chmod(0o600)
            db.execute('INSERT INTO get_workers(id,token_hash) VALUES (%s,%s) ON CONFLICT DO NOTHING',(name,hashlib.sha256(token.encode()).hexdigest()))
            fleet['workers'][name]={'private_ip':ip,'transport':'cnc','cnc_url':origin,'cnc_worker_id':raw}
    path=Path('/etc/internet-map/deploy-fleet.json');path.write_text(json.dumps(fleet,indent=2));path.chmod(0o600)
    print(json.dumps({'configured_workers':len(fleet['workers']),'transport':'cnc-rest'}),flush=True)


def wait_job(origin,ident,seconds=150):
    deadline=time.monotonic()+seconds
    while True:
        job=request(origin,'jobs/'+ident)
        if job['status'] in ('completed','failed','cancelled','completed_with_errors'):
            tasks=request(origin,'jobs/'+ident+'/tasks')
            if isinstance(tasks,dict):tasks=tasks.get('tasks',[])
            if job['status']!='completed' or len(tasks)!=1 or tasks[0].get('status')!='completed':
                raise RuntimeError('CNC deployment job failed: '+ident)
            result=tasks[0].get('result') or {}
            if result.get('exit_code')!=0:raise RuntimeError('CNC task failed: '+ident)
            lines=result.get('stdout','').strip().splitlines()
            return json.loads(lines[-1]) if lines else {}
        if time.monotonic()>deadline:raise RuntimeError('CNC job still pending: '+ident+'; inspect before retrying')
        time.sleep(.2)


class DeploymentPending(Exception):
    def __init__(self,report):
        super().__init__('Waiting for CNC worker capacity')
        self.report=report


def poll_job(origin,ident):
    job=request(origin,'jobs/'+ident)
    if job['status'] not in ('completed','failed','cancelled','completed_with_errors'):return None
    tasks=request(origin,'jobs/'+ident+'/tasks')
    if isinstance(tasks,dict):tasks=tasks.get('tasks',[])
    if job['status']!='completed' or len(tasks)!=1 or tasks[0].get('status')!='completed':
        raise RuntimeError('CNC deployment job failed: '+ident)
    result=tasks[0].get('result') or {}
    if result.get('exit_code')!=0:raise RuntimeError('CNC task failed: '+ident)
    lines=result.get('stdout','').strip().splitlines()
    return json.loads(lines[-1]) if lines else {}


def finish_pending(origin,raw,digest,pending):
    if pending.get('artifact_sha256')!=digest:raise RuntimeError('Pending CNC deployment artifact mismatch')
    report=pending.get('install_report')
    if report is None:
        report=poll_job(origin,pending['cnc_job_id'])
        if report is None:raise DeploymentPending(pending)
        if report.get('sha256')!=digest or report.get('cnc_baseline_preserved') is not True or report.get('agent',{}).get('ActiveState')!='active':raise RuntimeError('CNC worker did not verify the deployed agent')
        pending['install_report']=report
    stable=pending['retained_input'];package_sha=pending['retained_input_sha256']
    if not pending.get('verification_job_id'):
        verify="import hashlib,json;from pathlib import Path;p=Path("+repr(stable)+");print(json.dumps({'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}))"
        check=request(origin,'jobs/targeted',{'name':'Internet Map retained input verification '+raw,'command':'python3 -c '+shlex.quote(verify),'worker_ids':[raw],'timeout_seconds':30})
        pending['verification_job_id']=check['job_id']
        # Persist this ID before polling again, including across runner restarts.
        raise DeploymentPending(pending)
    retained=poll_job(origin,pending['verification_job_id'])
    if retained is None:raise DeploymentPending(pending)
    if retained.get('sha256')!=package_sha:raise RuntimeError('CNC retained input checksum mismatch after completion')
    report.update(transport='cnc-rest',cnc_job_id=pending['cnc_job_id'],verification_job_id=pending['verification_job_id'],retained_input=stable,retained_input_sha256=package_sha)
    return report


def send(worker,host,artifact,digest):
    origin=host['cnc_url'];raw=host['cnc_worker_id']
    if host.get('pending_deployment'):
        pending=dict(host['pending_deployment'])
        try:return finish_pending(origin,raw,digest,pending)
        except urllib.error.HTTPError as error:
            if error.code<500:raise
            raise DeploymentPending(pending) from error
        except (urllib.error.URLError,TimeoutError) as error:
            raise DeploymentPending(pending) from error
    values=dict(line.split('=',1) for line in Path('/etc/internet-map/control.env').read_text().splitlines() if '=' in line)
    token=json.loads((ROOT/'tokens'/(worker+'.json')).read_text())['token']
    config={'token':token,'controller':'http://'+values['GET_PRIVATE_BIND'].strip(chr(34))+':3510','unit':Path('/opt/internet-map/infra/internet-map-get-agent.service').read_text(),'sha256':digest}
    inputs=ROOT/'cnc-inputs';inputs.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='internet-map-'+raw+'-',suffix='.tar.gz',dir=inputs);os.close(fd);archive=Path(name)
    with tarfile.open(archive,'w:gz') as package:
        for source,label in [(artifact,'agent'),(Path('/opt/internet-map/get_control/deploy.py'),'deploy.py'),(Path(__file__),'cnc_deploy.py')]:package.add(source,arcname=label,recursive=False)
        data=json.dumps(config).encode();info=tarfile.TarInfo('config.json');info.size=len(data);info.mode=0o600;package.addfile(info,io.BytesIO(data))
    archive.chmod(0o600);package_sha=hashlib.sha256(archive.read_bytes()).hexdigest()
    command='python3 -c '+shlex.quote(BOOTSTRAP)+" '{input}' "+package_sha
    submitted=request(origin,'jobs/targeted',{'name':'Internet Map deploy '+raw,'command':command,'worker_ids':[raw],'input_file':str(archive),'timeout_seconds':120})
    raise DeploymentPending({'transport':'cnc-rest','artifact_sha256':digest,'cnc_job_id':submitted['job_id'],'retained_input':'/root/'+archive.name,'retained_input_sha256':package_sha})


def install(stage,archive):
    import importlib.util
    import pwd
    config=json.loads((stage/'config.json').read_text())
    try:pwd.getpwnam('internet-map')
    except KeyError:subprocess.run(['useradd','--system','--home-dir','/var/lib/internet-map-get','--shell','/usr/sbin/nologin','internet-map'],check=True)
    app=Path('/opt/internet-map');app.mkdir(parents=True,exist_ok=True);app.chmod(0o755)
    binary_dir=app/'bin';binary_dir.mkdir(exist_ok=True);binary_dir.chmod(0o755)
    Path('/etc/internet-map').mkdir(mode=0o700,exist_ok=True)
    unit=Path('/etc/systemd/system/internet-map-get-agent.service')
    if not unit.exists() or unit.read_text()!=config['unit']:
        unit.write_text(config['unit']);Path('/etc/internet-map/get-agent-restart-required').touch(mode=0o600)
    env=Path('/etc/internet-map/get-agent.env');lines=env.read_text().splitlines() if env.exists() else []
    profile={'GET_INITIAL_CONCURRENCY':'8192','GET_MAX_CONCURRENCY':'8192','GET_PREFETCH':'8192','GET_ADAPTIVE':'false','GOMEMLIMIT':'4GiB'}
    lines=[line for line in lines if not line.startswith(('GET_WORKER_TOKEN=','GET_CONTROLLER_URL=',*[key+'=' for key in profile]))]
    lines += [key+'='+value for key,value in profile.items()]
    env.write_text('\n'.join(lines+['GET_WORKER_TOKEN='+config['token'],'GET_CONTROLLER_URL='+config['controller']])+'\n');env.chmod(0o600)
    subprocess.run(['systemctl','daemon-reload'],check=True)
    subprocess.run(['systemctl','enable','internet-map-get-agent'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    Path('/var/lib/internet-map-get').mkdir(mode=0o700,exist_ok=True)
    spec=importlib.util.spec_from_file_location('get_receiver',stage/'deploy.py');module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    with tempfile.TemporaryFile() as stream:
        stream.write(json.dumps({'sha256':config['sha256'],'size_bytes':(stage/'agent').stat().st_size}).encode()+b'\n')
        with (stage/'agent').open('rb') as source:__import__('shutil').copyfileobj(source,stream)
        stream.seek(0);original_stdin=sys.stdin;sys.stdin=io.TextIOWrapper(stream);os.environ['SSH_ORIGINAL_COMMAND']='install'
        try:report=module.receiver()
        finally:sys.stdin.detach();sys.stdin=original_stdin
    stable=Path('/root')/archive.name
    report['retained_input_sha256']=hashlib.sha256(stable.read_bytes()).hexdigest()
    print(json.dumps(report),flush=True)


if __name__=='__main__':
    if '--install' in sys.argv:install(Path(sys.argv[2]),Path(sys.argv[3]))
    else:configure(sys.argv[1])
