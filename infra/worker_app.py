#!/usr/bin/env python3
"""Self-contained Desktop entry point for CNC Workers."""
import argparse, getpass, json, os, re, shutil, subprocess, sys, time, types, urllib.request
from pathlib import Path
from worker_fleet import SUPPORT, private_json
from worker_drive_watch import load as load_watch

ROOT=Path(__file__).resolve().parent.parent


def deployment(path):
    path=Path(path).resolve();data=json.loads(path.read_text())
    if set(data)-{'count','region','size','fleet','drive','watch_file','monitoring'}:raise ValueError('Unknown deploy.json setting')
    count=data.get('count',10)
    if isinstance(count,bool) or not isinstance(count,int) or not 1<=count<=10:raise ValueError('count must be 1..10')
    for key,default in [('region','sgp1'),('size','s-4vcpu-8gb'),('fleet','current')]:
        data.setdefault(key,default)
        if not isinstance(data[key],str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,79}',data[key]):raise ValueError('Invalid '+key)
    data.setdefault('monitoring',True)
    if not isinstance(data['monitoring'],bool):raise ValueError('monitoring must be true or false')
    data.setdefault('drive',True)
    if not isinstance(data['drive'],bool):raise ValueError('drive must be true or false')
    watch_name=data.get('watch_file','cnc-drive-settings.json')
    if not isinstance(watch_name,str) or not watch_name:raise ValueError('watch_file must name a JSON settings file')
    watch=(path.parent/watch_name).resolve()
    spec=load_watch(watch)
    aliases=['cnc-worker-'+str(i).zfill(2) for i in range(1,count+1)]
    if spec['combine']['publisher'] and spec['combine']['publisher'] not in aliases:raise ValueError('Combine publisher is not among the requested workers')
    if spec['combine']['folder'].split('/')[0] in aliases:raise ValueError('Combined folder must be separate from worker folders')
    state=SUPPORT/'digitalocean-current-fleet.json' if data['fleet']=='current' else SUPPORT/'fleet-states'/(data['fleet']+'.json')
    if state.exists():
        old=json.loads(state.read_text())
        if any(old.get(k)!=data[k] for k in ['count','region','size']):raise ValueError('Saved fleet differs from deploy.json. Keep its settings, or choose an explicit new fleet name. Existing servers will not be deleted.')
    return dict(data,count=count,watch_file=str(watch),state_file=str(state),existing_fleet=state.exists()),spec


def ssh_key():
    manager=Path.home()/'Library/Application Support/CNC Manager/ssh/id_ed25519'
    own=SUPPORT/'ssh/id_ed25519'
    key=manager if manager.is_file() and Path(str(manager)+'.pub').is_file() else own
    if not key.exists():
        key.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        subprocess.run(['ssh-keygen','-q','-t','ed25519','-N','','-C','CNC Workers','-f',str(key)],check=True)
    if not Path(str(key)+'.pub').is_file():raise ValueError('Public SSH key is missing: '+str(key)+'.pub')
    return key


def ensure_token():
    path=SUPPORT/'digitalocean-token'
    if not path.exists():
        token=os.environ.get('DIGITALOCEAN_TOKEN') or getpass.getpass('DigitalOcean API token (saved privately, outside Git): ')
        if not token.strip():raise ValueError('DigitalOcean token is required')
        path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,'w') as out:out.write(token.strip())
    return path


def deploy(path,dry_run=False):
    plan,watch=deployment(path)
    print(json.dumps(plan,indent=2),flush=True)
    if dry_run:
        print('Preview only: no credentials changed, no cloud requests, no workers restarted.');return
    import worker_drive as drive
    import worker_fleet_do as cloud
    from worker_fleet import profile
    if plan['drive']:
        if not shutil.which('rclone'):
            brew=shutil.which('brew')
            if not brew:raise ValueError('Install rclone, then run Deploy again')
            subprocess.run([brew,'install','rclone'],check=True)
        saved_settings=json.loads(drive.SETTINGS.read_text()) if drive.SETTINGS.exists() else {}
        google=Path(saved_settings.get('profile',str(drive.PROFILE)))
        if not google.is_file():raise ValueError('Google profile is missing. Import your saved private Google profile once before deploying.')
        saved=json.loads(google.read_text())
        drive.refresh(saved)  # Check authorization before creating charged VPSs.
        private_json(drive.SETTINGS,{'enabled':True,'profile':str(google)})
        private_json(drive.WATCH_SETTINGS,watch)
    if plan['monitoring']:
        from worker_snmp import ensure_client
        ensure_client()
    token=ensure_token();key=ssh_key()
    state=cloud.provision(cloud.DigitalOcean(token),Path(plan['state_file']),key,plan['count'],plan['region'],plan['size'],monitoring=False)
    if plan['drive']:
        drive.restore_if_enabled(profile(SUPPORT/'workers.json'),update_watch=True)
        drive.protect_service(profile(SUPPORT/'workers.json'))
        drive.verify_drive_dummy(profile(SUPPORT/'workers.json'))
        drive.install_settings_watcher(plan['watch_file'],SUPPORT/'workers.json')
    if plan['monitoring']:
        from worker_snmp import install_fleet
        install_fleet(profile(SUPPORT/'workers.json'))
        monitoring_ready(profile(SUPPORT/'workers.json'))
    print('Ready: '+str(len(state['nodes']))+' workers. Termius/SecureCRT exports are in Downloads/CNC Workers.',flush=True)


def monitoring_ready(inventory):
    from worker_traffic import install_agent,healthy
    install_agent(types.SimpleNamespace(profile=SUPPORT/'workers.json',port=8765))
    expected={w['alias']:w['address'] for w in inventory['workers']}
    deadline=time.monotonic()+40
    while time.monotonic()<deadline:
        state=healthy()
        if state:
            try:
                with urllib.request.urlopen(state['url']+'api/traffic',timeout=3) as response:data=json.load(response)
                current={w['alias']:w['address'] for w in data['workers']}
                if current==expected and data['aggregate']['online']==len(expected):return
            except (OSError,ValueError,KeyError):pass
        time.sleep(1)
    raise RuntimeError('Workers installed; dashboard has not verified all live SNMP counters yet')


def call(script,*args):
    return subprocess.run([sys.executable,str(ROOT/'infra'/script),*args],cwd=ROOT).returncode


def menu():
    while True:
        print('\nCNC Workers\n1) Deploy/update using deploy.json + cnc-drive-settings.json\n2) Apply folder/combine JSON to current workers\n3) Preview JSON settings\n4) Worker SSH status\n5) Drive status\n6) Split/copy a file\n7) Termius + SecureCRT CSV\n8) Connect Google Drive\n9) Traffic dashboard (Mac UI)\n10) Install/repair SNMP monitoring service\n0) Exit')
        try:choice=input('Choice: ').strip()
        except EOFError:return
        try:
            if choice=='0':return
            if choice=='1':deploy(ROOT/'deploy.json')
            elif choice=='2':call('worker_drive.py','configure','--watch-file',str(ROOT/'cnc-drive-settings.json'),'--apply')
            elif choice=='3':deploy(ROOT/'deploy.json',True)
            elif choice=='4':call('worker_fleet.py','status')
            elif choice=='5':call('worker_drive.py','status')
            elif choice=='6':
                filename=input('File path: ').strip();split=input('Split equally? [y/N]: ').strip().lower()=='y'
                call('worker_fleet.py','send',filename,*(['--split'] if split else []))
            elif choice=='7':call('worker_fleet.py','termius')
            elif choice=='8':call('worker_drive.py','connect')
            elif choice=='9':call('worker_traffic.py','start')
            elif choice=='10':call('worker_snmp.py')
        except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as error:print('CNC Workers: '+str(error))


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('action',choices=['menu','deploy','preview'],default='menu',nargs='?');parser.add_argument('--config',type=Path,default=ROOT/'deploy.json');parser.add_argument('--dry-run',action='store_true');args=parser.parse_args()
    if args.action=='menu':menu()
    else:deploy(args.config,args.dry_run or args.action=='preview')

if __name__=='__main__':
    try:main()
    except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as error:raise SystemExit('CNC Workers: '+str(error))
