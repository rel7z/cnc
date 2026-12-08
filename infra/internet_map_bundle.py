"""Wire CNC Manager to the separately maintained Desktop Internet Map package."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import re
import shlex
import sys
import time
import plistlib
import fcntl
import urllib.request
import urllib.error

ROOT=Path(__file__).resolve().parents[1]
SUPPORT=Path.home()/'Library/Application Support/Internet Map Manager'


def module(repo):
    spec=importlib.util.spec_from_file_location('cnc_bundled_internet_map',repo/'infra/internet_map_manager.py')
    loaded=importlib.util.module_from_spec(spec);spec.loader.exec_module(loaded)
    return loaded


def sync_links(cnc, internet_map):
    alias=cnc['ssh_alias']
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}',alias):raise ValueError('Invalid controller alias')
    ports=[int(cnc['local_port']),int(internet_map['local_port'])]
    if any(not 1024<=port<=65535 for port in ports):raise ValueError('Invalid dashboard port')
    links={'CNC_DASHBOARD_URL':'http://localhost:'+str(ports[0])+'/dashboard','CNC_INTERNET_MAP_URL':'http://127.0.0.1:'+str(ports[1])+'/'}
    source=r"""
import json,sys,subprocess
from pathlib import Path
links=json.load(sys.stdin);text=''.join(k+'='+v+'\n' for k,v in sorted(links.items()))
path=Path('/etc/cnc-app-links.env');changed=not path.exists() or path.read_text()!=text
path.write_text(text);path.chmod(0o600)
for unit in ['cnc-ui','internet-map-get-ui']:
 directory=Path('/etc/systemd/system')/(unit+'.service.d');directory.mkdir(exist_ok=True)
 override=directory/'20-app-links.conf';body='[Service]\nEnvironmentFile=/etc/cnc-app-links.env\nTimeoutStopSec=10s\n'
 if not override.exists() or override.read_text()!=body:override.write_text(body);changed=True
subprocess.run(['systemctl','daemon-reload'],check=True)
if changed:
 for unit in ['cnc-ui','internet-map-get-ui']:
  if subprocess.run(['systemctl','is-active','--quiet',unit]).returncode==0:subprocess.run(['systemctl','restart',unit],check=True)
"""
    result=subprocess.run(['ssh','-F',str(Path(cnc['ssh_config']).expanduser()),'-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8',alias,'python3 -c '+shlex.quote(source)],input=json.dumps(links),text=True,capture_output=True,timeout=45)
    if result.returncode:raise RuntimeError('Could not update server dashboard links over SSH')



def repair_once(cnc_config):
    SUPPORT.mkdir(parents=True,exist_ok=True)
    with (SUPPORT/'tunnel-repair.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return 'repair-in-progress'
        return _repair_once(cnc_config)


def _repair_once(cnc_config):
    """Repair only the owned local tunnel, never cloud services or authentication."""
    profile=SUPPORT/'config.json'
    if not profile.is_file():return 'not-configured'
    cfg=json.loads(profile.read_text())
    cnc={} if cfg.get('standalone') else json.loads(Path(cnc_config).read_text())
    if not cfg.get('standalone') and any(cfg.get(a)!=cnc.get(b) for a,b in [('controller','ssh_alias'),('ssh_config','ssh_config')]):
        return 'controller-mismatch'
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url='http://127.0.0.1:'+str(int(cfg['local_port']))+'/api/v2/datasets'
    try:
        with opener.open(url,timeout=3) as response:
            data=json.load(response)
            if isinstance(data.get('items'),list):return 'healthy'
        return 'unexpected-response'
    except urllib.error.HTTPError:
        # A responding server may need sign-in; reconnecting cannot repair auth.
        return 'server-responding'
    except (OSError,ValueError):pass
    entry=module(Path(cfg['repo']))
    entry.tunnel(cfg,stop=True)
    entry.tunnel(cfg)
    with opener.open(url,timeout=5) as response:
        if not isinstance(json.load(response).get('items'),list):raise RuntimeError('Unexpected Internet Map response')
    return 'recovered'


def watch(cnc_config):
    previous=None
    while True:
        try:status=repair_once(cnc_config)
        except Exception as error:status='unavailable: '+type(error).__name__
        if status!=previous and status!='healthy':print('Internet Map '+status,flush=True)
        previous=status
        time.sleep(30)


def install_watchdog(cnc_config):
    """Keep the separate app tunnel available across disconnects and Mac login."""
    if sys.platform!='darwin':return
    agent=Path.home()/'Library/LaunchAgents/com.cnc.internet-map-tunnel.plist'
    agent.parent.mkdir(parents=True,exist_ok=True)
    value={'Label':'com.cnc.internet-map-tunnel','ProgramArguments':[sys.executable,str(Path(__file__).resolve()),'watch','--cnc-config',str(Path(cnc_config).resolve())],
        'RunAtLoad':True,'KeepAlive':True,'ThrottleInterval':10,
        'StandardOutPath':str(SUPPORT/'tunnel-watchdog.log'),'StandardErrorPath':str(SUPPORT/'tunnel-watchdog.log')}
    body=plistlib.dumps(value)
    changed=not agent.exists() or agent.read_bytes()!=body
    agent.write_bytes(body);agent.chmod(0o600)
    domain='gui/'+str(os.getuid());label=domain+'/com.cnc.internet-map-tunnel'
    if changed:subprocess.run(['launchctl','bootout',domain,str(agent)],capture_output=True)
    if subprocess.run(['launchctl','print',label],capture_output=True).returncode:
        subprocess.run(['launchctl','bootstrap',domain,str(agent)],check=True,capture_output=True)


def wire(cnc_config, repo=None):
    cnc_config=Path(cnc_config).expanduser().resolve()
    cnc=json.loads(cnc_config.read_text())
    profile=SUPPORT/'config.json'
    old=json.loads(profile.read_text()) if profile.exists() else {}
    repo=Path(repo or os.environ.get('INTERNET_MAP_REPO') or old.get('repo') or Path.home()/'Desktop/Internet Map').expanduser().resolve()
    if not (repo/'infra/internet_map_manager.py').is_file():
        raise RuntimeError('Internet Map package missing: '+str(repo))
    entry=module(repo)
    selected=dict(old,standalone=False,repo=str(repo),cnc_repo=cnc['repo'],ssh_config=cnc['ssh_config'],controller=cnc['ssh_alias'],cnc_manager_config=str(cnc_config))
    state_path=Path(cnc['ssh_config']).parent/'state.json'
    if state_path.is_file():
        nodes=json.loads(state_path.read_text()).get('nodes',{})
        selected['workers']=[n['name'] for role,n in sorted(nodes.items()) if role.startswith('worker-')]
    selected.setdefault('local_port',13501);selected.setdefault('api_port',13510)
    if old and any(old.get(k)!=selected.get(k) for k in ('ssh_config','controller')):
        try:entry.tunnel(old,stop=True)
        except (OSError,RuntimeError,subprocess.SubprocessError):pass
    if profile.exists() and not profile.with_suffix('.before-cnc.json').exists():
        entry.save(profile.with_suffix('.before-cnc.json'),old)
    entry.save(profile,selected)
    sync_links(cnc,selected)
    install_watchdog(cnc_config)
    return repo,profile


def run(cnc_config, action='menu', no_browser=False, repo=None):
    profile=SUPPORT/'config.json'
    saved=json.loads(profile.read_text()) if profile.exists() else {}
    if saved.get('standalone') and repo is None:
        repo=Path(saved['repo'])
        install_watchdog(cnc_config)
    else:
        repo,profile=wire(cnc_config,repo)
    command=[sys.executable,str(repo/'infra/internet_map_manager.py'),'--config',str(profile)]
    if no_browser:command.append('--no-browser')
    subprocess.run([*command,action],check=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['wire','menu','deploy','connect','doctor','status','watch','repair'],default='menu',nargs='?')
    parser.add_argument('--cnc-config',type=Path,default=Path.home()/'Library/Application Support/CNC Manager/config.json')
    parser.add_argument('--repo',type=Path);parser.add_argument('--no-browser',action='store_true')
    args=parser.parse_args()
    if args.action=='watch':watch(args.cnc_config);return
    if args.action=='repair':print(repair_once(args.cnc_config));return
    if args.action=='wire':print('Internet Map profile:',wire(args.cnc_config,args.repo)[1])
    else:run(args.cnc_config,args.action,args.no_browser,args.repo)


if __name__=='__main__':main()
