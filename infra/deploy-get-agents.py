"""Deploy independent GET agents over existing SSH aliases; never control CNC."""
import argparse
import concurrent.futures
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile


SSH_OPTIONS=['-o','BatchMode=yes','-o','ConnectTimeout=10','-o','ServerAliveInterval=10','-o','ServerAliveCountMax=3']

def shell_quote(value):return shlex.quote(str(value))
def ssh(host,command,input=None):
    return subprocess.check_output(['ssh',*SSH_OPTIONS,host,command],input=input,text=True,timeout=60)

def remote_python(host,source,input=None):
    return ssh(host,'python3 -c '+shell_quote(source),input)

def deploy(host,controller,binary,unit):
    if not re.fullmatch(r'[A-Za-z0-9_-]+',host):raise ValueError('Expected an SSH alias')
    name='get-'+host
    baseline=ssh(host,'systemctl show cnc-worker -p ActiveState -p MainPID -p NRestarts')
    existing=json.loads(remote_python(host,"""import json
from pathlib import Path
p=Path('/etc/internet-map/get-agent.env')
values={}
if p.exists():
 for line in p.read_text().splitlines():
  if '=' in line:
   key,value=line.split('=',1);values[key]=value
print(json.dumps({'token':values.get('GET_WORKER_TOKEN')}))
"""))
    registration="""import json,sys,urllib.request,hashlib
from pathlib import Path
values={}
for line in Path('/etc/internet-map/control.env').read_text().splitlines():
 if '=' in line:
  key,value=line.split('=',1);values[key]=value.strip('"')
body=json.load(sys.stdin)
if body.get('token'):
 import psycopg,os,pwd
 user=pwd.getpwnam('internet-map');os.setgroups([]);os.setgid(user.pw_gid);os.setuid(user.pw_uid)
 with psycopg.connect(values['GET_DATABASE_URL'],autocommit=True) as db:
  row=db.execute('SELECT id FROM get_workers WHERE id=%s AND token_hash=%s AND NOT revoked',(body['name'],hashlib.sha256(body['token'].encode()).hexdigest())).fetchone()
  if not row:raise RuntimeError('Existing agent credential does not match controller; unchanged')
 token=body['token']
else:
 request=urllib.request.Request('http://127.0.0.1:3510/api/v2/workers',data=json.dumps({'name':body['name']}).encode(),headers={'Content-Type':'application/json','Authorization':'Bearer '+values['INTERNET_MAP_V2_KEY']})
 with urllib.request.urlopen(request,timeout=20) as response:token=json.load(response)['token']
print(json.dumps({'token':token,'url':'http://'+values['GET_PRIVATE_BIND']+':3510'}))
"""
    registered=json.loads(ssh(controller,'/opt/internet-map/venv/bin/python -c '+shell_quote(registration),json.dumps({'name':name,'token':existing['token']})))
    prepare="""import pwd,subprocess
from pathlib import Path
try:pwd.getpwnam('internet-map')
except KeyError:subprocess.run(['useradd','--system','--home-dir','/var/lib/internet-map-get','--shell','/usr/sbin/nologin','internet-map'],check=True)
Path('/opt/internet-map/bin').mkdir(parents=True,exist_ok=True)
Path('/etc/internet-map').mkdir(mode=0o700,exist_ok=True)
"""
    remote_python(host,prepare)
    subprocess.run(['scp','-q',*SSH_OPTIONS,str(binary),host+':/opt/internet-map/bin/get-agent.new'],check=True,timeout=60)
    subprocess.run(['scp','-q',*SSH_OPTIONS,str(unit),host+':/etc/systemd/system/internet-map-get-agent.service'],check=True,timeout=60)
    configure="""import json,os,sys
from pathlib import Path
v=json.load(sys.stdin)
p=Path('/etc/internet-map/get-agent.env')
retained=[line for line in p.read_text().splitlines() if not line.startswith(('GET_WORKER_TOKEN=','GET_CONTROLLER_URL='))] if p.exists() else []
fd=os.open(p,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
with os.fdopen(fd,'w') as output:output.write('GET_WORKER_TOKEN='+v['token']+chr(10)+'GET_CONTROLLER_URL='+v['url']+chr(10)+chr(10).join(retained)+chr(10))
p.chmod(0o600)
new=Path('/opt/internet-map/bin/get-agent.new');new.chmod(0o755)
old=Path('/opt/internet-map/bin/get-agent')
if old.exists():
 import shutil
 shutil.copy2(old,old.with_name('get-agent.previous'))
os.replace(new,old)
"""
    remote_python(host,configure,json.dumps(registered))
    result=ssh(host,'systemctl daemon-reload; systemctl enable internet-map-get-agent; systemctl restart internet-map-get-agent; systemctl is-active internet-map-get-agent; sha256sum /opt/internet-map/bin/get-agent; systemctl show cnc-worker -p ActiveState -p MainPID -p NRestarts')
    digest=hashlib.sha256(binary.read_bytes()).hexdigest()
    if digest not in result:raise RuntimeError('Agent checksum mismatch')
    if baseline not in result:raise RuntimeError('CNC baseline changed; investigate before continuing')
    return {'host':host,'worker_id':name,'agent_active':result.startswith('active\n'),'binary_sha256':digest,'cnc_baseline_preserved':True}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--controller',default='cnc-do-controller')
    parser.add_argument('--binary',type=Path,required=True)
    parser.add_argument('--workers',nargs='+',required=True)
    parser.add_argument('--parallel',type=int,default=2)
    parser.add_argument('--ssh-config',type=Path)
    args=parser.parse_args()
    if args.ssh_config:SSH_OPTIONS.extend(['-F',str(args.ssh_config)])
    unit=Path(__file__).with_name('internet-map-get-agent.service')
    # Freeze the artifact once; a concurrent local rebuild cannot mix fleet versions.
    with tempfile.TemporaryDirectory(prefix='internet-map-deploy-') as directory:
        frozen=Path(directory)/'get-agent'
        frozen.write_bytes(args.binary.read_bytes())
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.parallel) as pool:
            futures={pool.submit(deploy,host,args.controller,frozen,unit):host for host in args.workers}
            failed=[]
            for future in concurrent.futures.as_completed(futures):
                try:print(json.dumps(future.result()),flush=True)
                except Exception as error:
                    host=futures[future];failed.append(host)
                    print(json.dumps({'host':host,'deployment_error':type(error).__name__}),flush=True)
            if failed:raise SystemExit('Deployment incomplete for: '+', '.join(failed))


if __name__=='__main__':main()
