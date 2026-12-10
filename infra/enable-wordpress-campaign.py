"""Start the standalone public WordPress campaign and durable local TXT export."""
import argparse,os,shutil,subprocess
from pathlib import Path
from uuid import UUID
p=argparse.ArgumentParser(description=__doc__);p.add_argument('--target',type=int,default=10000000);p.add_argument('--adopt-dataset',type=UUID);p.add_argument('--all-workers',action='store_true');p.add_argument('--collect-before-scan',type=int,default=0);p.add_argument('--cnc',action='store_true');p.add_argument('--min-workers',type=int,default=1);a=p.parse_args()
if os.geteuid()!=0:raise RuntimeError('Run as root')
if not 1<=a.target<=100000000:raise ValueError('Invalid target')
if not 1<=a.min_workers<=1000 or not 0<=a.collect_before_scan<=1000000000:raise ValueError('Invalid campaign bounds')
root=Path('/opt/internet-map');units=Path('/etc/systemd/system')
for name in ['internet-map-wordpress-campaign.service','internet-map-campaign-scheduler.service','internet-map-wordpress-export.service','internet-map-wordpress-export.timer','internet-map-wordpress-backup.service','internet-map-wordpress-backup.timer']:
 shutil.copy2(root/'infra'/name,units/name)
folder=units/'internet-map-wordpress-campaign.service.d';folder.mkdir(exist_ok=True)
command='/opt/internet-map/venv/bin/python -m get_control.campaign --worker get-internet-map-local --target '+str(a.target)+' --canary-size 1000 --batch-size 50000'
if a.all_workers:command=command.replace('--worker get-internet-map-local','--worker all')+' --allow-worker-change'
if a.all_workers:command+=' --min-workers '+str(a.min_workers)
if a.collect_before_scan:command+=' --collect-before-scan '+str(a.collect_before_scan)
if a.adopt_dataset:command+=' --adopt-dataset '+str(a.adopt_dataset)
(folder/'standalone.conf').write_text('[Service]\nExecStart=\nExecStart='+command+'\n')
folder=units/'internet-map-wordpress-export.service.d';folder.mkdir(exist_ok=True)
(folder/'standalone.conf').write_text(('[Service]\nExecStart=\nExecStart=/opt/internet-map/venv/bin/python -m get_control.wordpress_export --live --destination /var/lib/internet-map/wordpress.txt --state /var/lib/internet-map/wordpress-export.json\nReadWritePaths=\nReadWritePaths=/var/lib/internet-map /run/lock\n').replace('/var/lib/internet-map/wordpress.txt','/opt/cnc/merged/wordpress.txt' if a.cnc else '/var/lib/internet-map/wordpress.txt').replace('ReadWritePaths=/var/lib/internet-map /run/lock','ReadWritePaths=/opt/cnc/merged /var/lib/internet-map /run/lock' if a.cnc else 'ReadWritePaths=/var/lib/internet-map /run/lock'))
if a.cnc and a.all_workers:
 subprocess.run(['/opt/internet-map/venv/bin/python',str(root/'infra/deploy-collection-workers.py')],cwd=root,check=True)
 subprocess.run(['runuser','-u','internet-map','--','/opt/internet-map/venv/bin/python','-c',"import os,psycopg;from get_control import collection,campaign;db=psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True);db.execute('UPDATE get_collection_config SET enabled=true');db.execute(\"UPDATE get_wp_campaign SET next_discovery='epoch' WHERE id=1 AND NOT EXISTS(SELECT 1 FROM get_collection_jobs WHERE kind='parquet')\");campaign.discover(db);collection.enqueue(db)"],cwd=root,env=dict(os.environ,**{k:v.strip(chr(34)) for k,v in (line.split('=',1) for line in (Path('/etc/internet-map/control.env').read_text().splitlines()) if '=' in line and not line.startswith('#'))}),check=True)
subprocess.run(['systemctl','daemon-reload'],check=True)
subprocess.run(['systemctl','enable','--now','internet-map-wordpress-export.timer','internet-map-wordpress-backup.timer','internet-map-wordpress-campaign','internet-map-campaign-scheduler'],check=True)
print('WordPress campaign enabled; results: '+('/opt/cnc/merged/wordpress.txt' if a.cnc else '/var/lib/internet-map/wordpress.txt'))
