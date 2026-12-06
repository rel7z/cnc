"""Bootstrap existing SSH workers for subsequent controller-only API deployments."""
import argparse
import concurrent.futures
import json
from pathlib import Path
import shlex
import subprocess

PRIVATE_IP = """
import ipaddress,json,subprocess
interfaces=json.loads(subprocess.check_output(['ip','-j','-4','addr','show'],text=True))
addresses=[a['local'] for i in interfaces for a in i.get('addr_info',[]) if a.get('family')=='inet' and ipaddress.ip_address(a['local']).is_private and not ipaddress.ip_address(a['local']).is_loopback]
addresses.sort(key=lambda v:(not v.startswith('10.'),v))
if not addresses:raise RuntimeError('No private network address')
private_ip=addresses[0]
"""


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ssh-config',type=Path,required=True)
    parser.add_argument('--controller',default='cnc-do-controller')
    parser.add_argument('--workers',nargs='+',default=['cnc-do-worker-'+str(n) for n in range(1,9)])
    args=parser.parse_args()
    options=['-F',str(args.ssh_config),'-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=10']
    def ssh(host,command,data=None):return subprocess.check_output(['ssh',*options,host,command],input=data,text=True,timeout=90)
    def python(host,source,data=None,interpreter='python3'):return ssh(host,interpreter+' -c '+shlex.quote(source),data)
    controller=json.loads(python(args.controller,PRIVATE_IP+"""
from pathlib import Path
root=Path('/var/lib/internet-map-deploy');root.mkdir(mode=0o700,exist_ok=True);root.chmod(0o700)
key=root/'id_ed25519'
if not key.exists():subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-f',str(key)],check=True)
print(json.dumps({'public_key':key.with_suffix('.pub').read_text().strip(),'private_ip':private_ip}))
"""))
    repo=Path(__file__).resolve().parents[1];receiver=repo/'get_control/deploy.py'
    unit=(repo/'infra/internet-map-get-agent.service').read_text()
    def configure(alias):
        before=ssh(alias,'systemctl show cnc-worker -p ActiveState -p MainPID -p NRestarts')
        existing=json.loads(python(alias,"""
import json
from pathlib import Path
p=Path('/etc/internet-map/get-agent.env');v={}
if p.exists():
 for line in p.read_text().splitlines():
  if '=' in line:
   k,value=line.split('=',1);v[k]=value
print(json.dumps({'token':v.get('GET_WORKER_TOKEN')}))
"""))
        registered=json.loads(python(args.controller,"""
import hashlib,json,os,pwd,sys,urllib.request
from pathlib import Path
v=dict(line.split('=',1) for line in Path('/etc/internet-map/control.env').read_text().splitlines() if '=' in line)
b=json.load(sys.stdin);token=b.get('token')
if token:
 import psycopg
 u=pwd.getpwnam('internet-map');os.setgroups([]);os.setgid(u.pw_gid);os.setuid(u.pw_uid)
 with psycopg.connect(v['GET_DATABASE_URL'].strip(chr(34)),autocommit=True) as db:
  found=db.execute('SELECT 1 FROM get_workers WHERE id=%s AND token_hash=%s AND NOT revoked',(b['name'],hashlib.sha256(token.encode()).hexdigest())).fetchone()
 if not found:raise RuntimeError('Existing worker token does not match; refusing silent credential replacement')
else:
 req=urllib.request.Request('http://127.0.0.1:3510/api/v2/workers',data=json.dumps({'name':b['name']}).encode(),headers={'Authorization':'Bearer '+v['INTERNET_MAP_V2_KEY'].strip(chr(34)),'Content-Type':'application/json'})
 with urllib.request.urlopen(req,timeout=20) as response:token=json.load(response)['token']
print(json.dumps({'token':token}))
""",json.dumps({'name':'get-'+alias,'token':existing['token']}),'/opt/internet-map/venv/bin/python'))
        python(alias,"""
from pathlib import Path
Path('/opt/internet-map/bin').mkdir(parents=True,exist_ok=True)
Path('/etc/internet-map').mkdir(mode=0o700,exist_ok=True)
""")
        subprocess.run(['scp','-q',*options,str(receiver),alias+':/opt/internet-map/bin/get-deploy-receiver.py'],check=True,timeout=90)
        result=json.loads(python(alias,PRIVATE_IP+"""
import os,pwd,sys
from pathlib import Path
v=json.load(sys.stdin)
try:pwd.getpwnam('internet-map')
except KeyError:subprocess.run(['useradd','--system','--home-dir','/var/lib/internet-map-get','--shell','/usr/sbin/nologin','internet-map'],check=True)
p=Path('/root/.ssh');p.mkdir(mode=0o700,exist_ok=True);p=p/'authorized_keys'
key=v['public_key'];old=p.read_text() if p.exists() else ''
lines=[line for line in old.splitlines() if key.split()[1] not in line]
lines.append('from="'+v['controller_private_ip']+'",restrict,command="/usr/bin/python3 /opt/internet-map/bin/get-deploy-receiver.py --receiver" '+key)
temp=p.with_suffix('.get-deploy-partial');temp.write_text(chr(10).join(lines)+chr(10));temp.chmod(0o600);os.replace(temp,p)
Path('/opt/internet-map/bin/get-deploy-receiver.py').chmod(0o755)
p=Path('/etc/internet-map/get-agent.env');lines=p.read_text().splitlines() if p.exists() else []
lines=[line for line in lines if not line.startswith(('GET_WORKER_TOKEN=','GET_CONTROLLER_URL='))]
lines+=['GET_WORKER_TOKEN='+v['token'],'GET_CONTROLLER_URL=http://'+v['controller_private_ip']+':3510']
p.write_text(chr(10).join(lines)+chr(10));p.chmod(0o600)
p=Path('/etc/systemd/system/internet-map-get-agent.service')
if not p.exists() or p.read_text()!=v['unit']:
 p.write_text(v['unit']);p.chmod(0o644)
 Path('/etc/internet-map/get-agent-restart-required').touch(mode=0o600)
subprocess.run(['systemctl','daemon-reload'],check=True)
subprocess.run(['systemctl','enable','internet-map-get-agent'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
print(json.dumps({'private_ip':private_ip,'host_key':Path('/etc/ssh/ssh_host_ed25519_key.pub').read_text().strip()}))
""",json.dumps({'public_key':controller['public_key'],'controller_private_ip':controller['private_ip'],'token':registered['token'],'unit':unit})))
        after=ssh(alias,'systemctl show cnc-worker -p ActiveState -p MainPID -p NRestarts')
        if before!=after:raise RuntimeError('CNC baseline changed during bootstrap')
        return 'get-'+alias,result
    hosts={};failed=[]
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        pending={pool.submit(configure,alias):alias for alias in args.workers}
        for future in concurrent.futures.as_completed(pending):
            try:
                worker,host=future.result();hosts[worker]=host;print('Receiver configured: '+worker,flush=True)
            except Exception as error:failed.append(pending[future]);print('Receiver failed: '+pending[future]+' '+type(error).__name__,flush=True)
    if failed:raise SystemExit('Incomplete bootstrap: '+str(failed))
    fleet={'workers':{worker:{'private_ip':h['private_ip']} for worker,h in hosts.items()}}
    known=''.join(h['private_ip']+' '+h['host_key']+'\n' for h in hosts.values())
    python(args.controller,"""
import json,sys
from pathlib import Path
v=json.load(sys.stdin)
p=Path('/etc/internet-map/deploy-fleet.json');p.write_text(json.dumps(v['fleet'],indent=2));p.chmod(0o600)
p=Path('/var/lib/internet-map-deploy/known_hosts');p.write_text(v['known']);p.chmod(0o600)
print('Controller private fleet configured')
""",json.dumps({'fleet':fleet,'known':known}))


if __name__=='__main__':main()
