"""Wire CNC Manager to the separately maintained Desktop Internet Map package."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]
SUPPORT=Path.home()/'Library/Application Support/Internet Map Manager'


def module(repo):
    spec=importlib.util.spec_from_file_location('cnc_bundled_internet_map',repo/'infra/internet_map_manager.py')
    loaded=importlib.util.module_from_spec(spec);spec.loader.exec_module(loaded)
    return loaded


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
