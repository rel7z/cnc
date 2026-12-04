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


def wire(cnc_config, repo=None):
    cnc_config=Path(cnc_config).expanduser().resolve()
    cnc=json.loads(cnc_config.read_text())
    profile=SUPPORT/'config.json'
    old=json.loads(profile.read_text()) if profile.exists() else {}
    repo=Path(repo or os.environ.get('INTERNET_MAP_REPO') or old.get('repo') or Path.home()/'Desktop/Internet Map').expanduser().resolve()
    if not (repo/'infra/internet_map_manager.py').is_file():
        raise RuntimeError('Internet Map package missing: '+str(repo))
    entry=module(repo)
    selected=dict(old,repo=str(repo),cnc_repo=cnc['repo'],ssh_config=cnc['ssh_config'],controller=cnc['ssh_alias'],cnc_manager_config=str(cnc_config))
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
    return repo,profile


def run(cnc_config, action='menu', no_browser=False, repo=None):
    repo,profile=wire(cnc_config,repo)
    command=[sys.executable,str(repo/'infra/internet_map_manager.py'),'--config',str(profile)]
    if no_browser:command.append('--no-browser')
    subprocess.run([*command,action],check=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['wire','menu','deploy','connect','doctor','status'],default='menu',nargs='?')
    parser.add_argument('--cnc-config',type=Path,default=Path.home()/'Library/Application Support/CNC Manager/config.json')
    parser.add_argument('--repo',type=Path);parser.add_argument('--no-browser',action='store_true')
    args=parser.parse_args()
    if args.action=='wire':print('Internet Map profile:',wire(args.cnc_config,args.repo)[1])
    else:run(args.cnc_config,args.action,args.no_browser,args.repo)


if __name__=='__main__':main()
