#!/usr/bin/env python3
"""Build the standalone app using an explicit source allowlist only."""
import argparse, hashlib, json, os, shutil
from pathlib import Path

MODULES=('package_workers.py','worker_app_readme.md','worker_app.py','worker_traffic.py','worker_traffic.html','worker_traffic_sample.py','worker_snmp.py','test_worker_traffic.py','worker_password.py','test_worker_password.py','worker_fleet.py','worker_askpass.py','worker_fleet_do.py','en_micro_source.py','worker_drive.py','worker_drive_agent.py','worker_drive_service_check.py','worker_drive_watch.py','worker_drive_combine.py','test_worker_app.py','test_worker_fleet.py','test_worker_fleet_do.py','test_en_micro_source.py','test_worker_drive.py','test_worker_drive_combine.py')
ROOT_FILES=('CNC Workers.command','Deploy.command','Apply-Settings.command','Traffic.command','deploy.json','cnc-drive-settings.json')
IGNORE='__pycache__/\n*.py[cod]\n.DS_Store\n.env\n*.pem\n*.key\nrclone.conf\ndrive-oauth-profile.json\ndigitalocean-token\nworkers.json\nworker-password.json\nsnmp-private.json\nsnmp-client/\ntraffic-monitor.json\ntermius_import.csv\ncnc-workers.csv\nid_ed25519*\nid_rsa*\n*.sqlite*\n*.db*\n*.log\nclient_secret*.json\ndrive-connect.json\nstate/\n'

def build(source,destination):
    source=Path(source).resolve();destination=Path(destination).expanduser()
    if destination.is_symlink():raise ValueError('Package destination cannot be a symlink')
    destination.mkdir(parents=True,exist_ok=True)
    (destination/'infra').mkdir(exist_ok=True)
    copied={}
    for relative in list(ROOT_FILES)+['infra/'+name for name in MODULES]:
        origin=source/relative;target=destination/relative
        if origin.is_symlink() or not origin.is_file():raise ValueError('Missing or symlink package source: '+relative)
        if target.is_symlink():raise ValueError('Package target is a symlink: '+relative)
        if relative in ('deploy.json','cnc-drive-settings.json') and target.exists():continue
        shutil.copy2(origin,target);copied[relative]=hashlib.sha256(target.read_bytes()).hexdigest()
    shutil.copy2(source/'infra/worker_app_readme.md',destination/'README.md')
    (destination/'.gitignore').write_text(IGNORE)
    for name in ROOT_FILES:
        if name.endswith('.command'):(destination/name).chmod(0o755)
    return copied

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('destination',type=Path);a=p.parse_args()
    result=build(Path(__file__).resolve().parent.parent,a.destination)
    print('Standalone package ready: '+str(a.destination)+'; '+str(len(result))+' source files copied.')
