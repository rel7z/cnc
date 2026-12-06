"""Prepare dedicated Internet Map resources; never manage CNC units or configs."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import pwd
import secrets
import shutil
import subprocess

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--private-bind')
args=parser.parse_args()
if args.private_bind:
 private_bind=args.private_bind
else:
 interfaces=json.loads(subprocess.check_output(['ip','-j','-4','addr','show'],text=True))
 addresses=[a['local'] for interface in interfaces for a in interface.get('addr_info',[]) if a.get('family')=='inet' and ipaddress.ip_address(a['local']).is_private and not ipaddress.ip_address(a['local']).is_loopback]
 addresses.sort(key=lambda value:(not value.startswith('10.'),value))
 if not addresses:raise RuntimeError('No private controller address found')
 private_bind=addresses[0]
if not ipaddress.ip_address(private_bind).is_private or ipaddress.ip_address(private_bind).is_loopback:raise ValueError('Private bind must be a private network IP')
root=Path('/opt/internet-map')
try:pwd.getpwnam('internet-map')
except KeyError:subprocess.run(['useradd','--system','--home-dir','/var/lib/internet-map','--create-home','--shell','/usr/sbin/nologin','internet-map'],check=True)
root.mkdir(parents=True,exist_ok=True)
config=Path('/etc/internet-map');config.mkdir(mode=0o700,exist_ok=True)
config.chmod(0o700)
subprocess.run(['systemctl','start','postgresql'],check=True)
role=subprocess.check_output(['runuser','-u','postgres','--','psql','-Atqc',"SELECT 1 FROM pg_roles WHERE rolname='internet-map'"],text=True).strip()
if not role:subprocess.run(['runuser','-u','postgres','--','createuser','--no-superuser','--no-createdb','--no-createrole','internet-map'],check=True)
database=subprocess.check_output(['runuser','-u','postgres','--','psql','-Atqc',"SELECT 1 FROM pg_database WHERE datname='internet_map_get'"],text=True).strip()
if not database:subprocess.run(['runuser','-u','postgres','--','createdb','--owner=internet-map','internet_map_get'],check=True)
env=config/'control.env'
if not env.exists():
 fd=os.open(env,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
 with os.fdopen(fd,'w') as output:
  output.write('GET_DATABASE_URL="dbname=internet_map_get user=internet-map host=/var/run/postgresql"\n')
  output.write('INTERNET_MAP_V2_KEY='+secrets.token_urlsafe(40)+'\n')
  output.write('GET_PRIVATE_BIND='+private_bind+'\nGET_DATASET_STORAGE=local\nINTERNET_MAP_V2_URL=http://127.0.0.1:3510\nINTERNET_MAP_LEGACY_READ_ONLY=1\n')
values={}
for line in env.read_text().splitlines():
 if '=' in line:
  key,value=line.split('=',1);values[key]=value.strip('"')
if values.get('GET_PRIVATE_BIND')!=private_bind:
 values['GET_PRIVATE_BIND']=private_bind
 temp=env.with_suffix('.partial');lines=[line for line in env.read_text().splitlines() if not line.startswith('GET_PRIVATE_BIND=')];lines.append('GET_PRIVATE_BIND='+private_bind);temp.write_text('\n'.join(lines)+'\n');temp.chmod(0o600);os.replace(temp,env)
ui=config/'ui.env'
fd=os.open(ui,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
with os.fdopen(fd,'w') as output:
 output.write('INTERNET_MAP_V2_KEY='+values['INTERNET_MAP_V2_KEY']+'\n')
 output.write('INTERNET_MAP_V2_URL=http://127.0.0.1:3510\nINTERNET_MAP_LEGACY_READ_ONLY=1\nNODE_ENV=production\n')
# Copy the installed Node runtime bytes into an independent application runtime.
if not (root/'runtime/bin/node').exists():
 candidates=list(Path('/opt/cnc/node-runtime').glob('node-v22*-linux-x64'))
 if not candidates:raise RuntimeError('Provide an independent Node 22 runtime under /opt/internet-map/runtime')
 shutil.copytree(candidates[0],root/'runtime',dirs_exist_ok=True,symlinks=True)
# Preserve npm's real module-relative entrypoint even when upgrading an older copy.
for executable,entry in [('npm','npm-cli.js'),('npx','npx-cli.js')]:
 target=root/'runtime/lib/node_modules/npm/bin'/entry
 link=root/'runtime/bin'/executable
 if target.is_file() and not link.is_symlink():
  if link.exists():link.unlink()
  link.symlink_to('../lib/node_modules/npm/bin/'+entry)
for name in ['internet-map-get-control.service','internet-map-get-ui.service']:
 shutil.copy2(root/'infra'/name,Path('/etc/systemd/system')/name)
subprocess.run(['systemctl','daemon-reload'],check=True)
print(json.dumps({'prepared':True,'application':str(root),'cnc_units_modified':False}))
