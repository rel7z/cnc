#!/usr/bin/env python3
"""Install read-only encrypted SNMPv3 metrics on the owned worker fleet."""
import argparse,concurrent.futures,json,os,re,secrets,shlex,shutil,subprocess,tempfile,time,uuid
from pathlib import Path
from worker_fleet import SUPPORT,private_json,profile,selected,options,environment

SECRET=SUPPORT/'snmp-private.json'
CLIENT=SUPPORT/'snmp-client'
OID='.1.3.6.1.4.1.8072.1.3.2.3.1.2.10.99.110.99.84.114.97.102.102.105.99'


def secret():
    if not SECRET.exists():private_json(SECRET,{'username':'cnc_monitor','auth':secrets.token_urlsafe(30),'privacy':secrets.token_urlsafe(30),'generation':uuid.uuid4().hex})
    data=json.loads(SECRET.read_text())
    for key in ['username','auth','privacy','generation']:
        if not isinstance(data.get(key),str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,100}',data[key]):raise ValueError('Invalid private SNMP settings')
    return data


def client_config():
    data=secret();CLIENT.mkdir(parents=True,exist_ok=True,mode=0o700)
    path=CLIENT/'snmp.conf';body='\n'.join(['defVersion 3','defSecurityName '+data['username'],'defSecurityLevel authPriv','defAuthType SHA-256','defPrivType AES','defAuthPassphrase '+data['auth'],'defPrivPassphrase '+data['privacy']])+'\n'
    if path.is_symlink():raise ValueError('Symlink SNMP client configuration refused')
    fd,name=tempfile.mkstemp(prefix='.snmp-',dir=CLIENT)
    try:
        with os.fdopen(fd,'w') as out:out.write(body);out.flush();os.fsync(out.fileno())
        os.chmod(name,0o600);os.replace(name,path)
    finally:Path(name).unlink(missing_ok=True)
    return data


def binary():
    for value in ['/opt/homebrew/opt/net-snmp/bin/snmpget','/usr/local/opt/net-snmp/bin/snmpget',shutil.which('snmpget')]:
        if value and Path(value).is_file():return value
    raise RuntimeError('Install net-snmp on the Mac to read worker traffic')


def ensure_client():
    try:binary()
    except RuntimeError:
        brew=shutil.which('brew')
        if not brew:raise RuntimeError('Install net-snmp before deploying monitoring')
        subprocess.run([brew,'install','net-snmp'],check=True)
    client_config()


_TRANSPORT={}


def query(worker):
    env=dict(os.environ,SNMPCONFPATH=str(CLIENT),MIBS='')
    protocols=['tcp','udp'] if _TRANSPORT.get(worker['address'])=='tcp' else ['udp','tcp']
    reason='SNMP unavailable'
    for protocol in protocols:
        args=[binary(),'-v','3','-l','authPriv','-a','SHA-256','-x','AES','-t','2','-r','1','-Oqvx',protocol+':'+worker['address']+':161',OID]
        try:result=subprocess.run(args,capture_output=True,text=True,timeout=7,env=env)
        except subprocess.TimeoutExpired:reason='SNMP timeout';continue
        if result.returncode:
            text=result.stderr.lower()
            if any(t in text for t in ['authentication','unknown user','decryption']):raise RuntimeError('SNMP authentication failed')
            reason='SNMP timeout' if 'timeout' in text else 'SNMP unavailable'
            continue
        try:sample=json.loads(bytes.fromhex(result.stdout.strip().strip('"')).decode())
        except (ValueError,UnicodeError):raise RuntimeError('Invalid SNMP metrics response') from None
        _TRANSPORT[worker['address']]=protocol
        return sample
    _TRANSPORT.pop(worker['address'],None)
    raise RuntimeError(reason)


INSTALL=r'''import json,os,pwd,shutil,subprocess,tempfile,time
from pathlib import Path
import sys
p=json.load(sys.stdin);s=p['secret']
for key in ['username','auth','privacy','generation']:
 if not isinstance(s.get(key),str) or not s[key] or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-' for c in s[key]):raise ValueError('Invalid SNMP setting')
if not shutil.which('snmpd'):
 env=dict(os.environ,DEBIAN_FRONTEND='noninteractive')
 subprocess.run(['apt-get','-o','Acquire::Retries=3','update','-qq'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env=env)
 subprocess.run(['apt-get','-o','DPkg::Lock::Timeout=120','install','-y','-qq','snmpd'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,env=env)
root=Path('/var/lib/cnc-monitor');root.mkdir(mode=0o700,parents=True,exist_ok=True)
marker=root/'installed.json';previous=json.loads(marker.read_text()) if marker.exists() else {}
backup=root/'backups'/str(time.time_ns())
def install(path,body,mode=0o600):
 path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
 if path.is_symlink():raise RuntimeError('Symlink config refused')
 if path.exists() and path.read_text()==body:return
 if path.exists():
  saved=backup/str(path).lstrip('/');saved.parent.mkdir(mode=0o700,parents=True,exist_ok=True);shutil.copy2(path,saved)
 fd,name=tempfile.mkstemp(prefix='.snmp-',dir=path.parent)
 with os.fdopen(fd,'w') as out:out.write(body);out.flush();os.fsync(out.fileno())
 os.chmod(name,mode);os.replace(name,path)
install('/opt/cnc-monitor/traffic_sample.py',p['sample'],0o755)
config='agentaddress udp:0.0.0.0:161,tcp:0.0.0.0:161\nview cncTraffic included .1.3.6.1.2.1.1.3\nview cncTraffic included .1.3.6.1.2.1.31.1.1\nview cncTraffic included '+p['oid']+'\nrouser '+s['username']+' priv -V cncTraffic\nextend -cacheTime 1 cncTraffic /usr/bin/python3 /opt/cnc-monitor/traffic_sample.py\n'
# One managed SNMP service, encrypted read-only access; no v1/v2 communities.
subprocess.run(['systemctl','stop','snmpd'],check=True)
install('/etc/snmp/snmpd.conf',config,0o644)
if previous.get('generation')!=s['generation']:
 persistent=Path('/var/lib/snmp/snmpd.conf');body=persistent.read_text() if persistent.exists() else ''
 body='\n'.join(line for line in body.splitlines() if not (line.lstrip().startswith(('usmUser','createUser')) and '"'+s['username']+'"' in line))+'\n'
 body+='createUser '+s['username']+' SHA-256 '+s['auth']+' AES '+s['privacy']+'\n'
 install(persistent,body);user=pwd.getpwnam('Debian-snmp');os.chown(persistent,user.pw_uid,user.pw_gid)
install('/etc/systemd/system/snmpd.service.d/cnc.conf','[Unit]\nStartLimitIntervalSec=0\nWants=network-online.target\nAfter=network-online.target\n[Service]\nRestart=always\nRestartSec=5\nCPUWeight=200\nMemoryMax=256M\nOOMScoreAdjust=-250\nOOMPolicy=kill\n',0o644)
subprocess.run(['systemctl','daemon-reload'],check=True)
subprocess.run(['systemctl','enable','snmpd'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
subprocess.run(['systemctl','restart','snmpd'],check=True)
if shutil.which('ufw'):
 status=subprocess.run(['ufw','status'],capture_output=True,text=True)
 if 'Status: active' in status.stdout:
  for port in ['161/udp','161/tcp']:subprocess.run(['ufw','allow',port],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
info={'generation':s['generation'],'installed':True,'service':subprocess.check_output(['systemctl','is-active','snmpd'],text=True).strip()}
install(marker,json.dumps(info));print(json.dumps(info))
'''


def install_fleet(inventory,workers=None):
    settings=client_config();sample=Path(__file__).with_name('worker_traffic_sample.py').read_text();workers=workers or inventory['workers']
    def install(worker):
        payload={'secret':settings,'sample':sample,'oid':OID}
        args=['ssh',*options(inventory),worker['alias'],'python3 -c '+shlex.quote(INSTALL)]
        result=subprocess.run(args,input=json.dumps(payload),capture_output=True,text=True,timeout=600,env=environment(inventory))
        if result.returncode:return worker['alias'],{'installed':False,'error':'SNMP installation failed (exit '+str(result.returncode)+')'}
        for attempt in range(3):
            try:
                data=query(worker)
                if data.get('error'):raise RuntimeError('SNMP sampler failed')
                return worker['alias'],{'installed':True,'verified':True,'interface':data['interface'],'service':'active'}
            except (OSError,RuntimeError,subprocess.TimeoutExpired):
                if attempt<2:time.sleep(2)
        return worker['alias'],{'installed':True,'verified':False,'error':'SNMPv3 reply missing; check UDP 161 or provider firewall'}
    results={}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        futures=[pool.submit(install,w) for w in workers]
        for future in concurrent.futures.as_completed(futures):
            try:name,result=future.result()
            except Exception as error:raise RuntimeError('SNMP installation interrupted: '+type(error).__name__) from None
            results[name]=result;print(name+': '+('SNMPv3 verified' if result.get('verified') else result['error']),flush=True)
            private_json(SUPPORT/'snmp-proof.json',results)
    if not all(r.get('verified') for r in results.values()):raise RuntimeError('SNMP rollout incomplete; traffic UI must not claim every worker connected')
    return results

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--workers');args=parser.parse_args();inventory=profile(SUPPORT/'workers.json')
    install_fleet(inventory,selected(inventory,args.workers))
