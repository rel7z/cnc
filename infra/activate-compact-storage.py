"""Idempotent post-reader cutover; invoke only after the fleet update is verified.

Existing runs/checkpoints are untouched. The service-user migration validates
all live readers plus the persistent guard before setting the database floor.
"""
import json,os,shlex,subprocess,time
from pathlib import Path


def main():
 if os.geteuid()!=0:raise RuntimeError('Requires root for service coordination')
 root=Path('/opt/internet-map');environment=dict(os.environ)
 for line in Path('/etc/internet-map/control.env').read_text().splitlines():
  if '=' not in line or line.lstrip().startswith('#'):continue
  name,value=line.split('=',1);parsed=shlex.split(value)
  if len(parsed)==1:environment[name]=parsed[0]
 command=['runuser','-u','internet-map','--preserve-environment','--',str(root/'venv/bin/python'),'-m','get_control.receipt_migration','--activate']
 deadline=time.monotonic()+90
 while True:
  result=subprocess.run(command,cwd=root,env=environment,capture_output=True,text=True,timeout=30)
  if not result.returncode:break
  if time.monotonic()>=deadline:raise RuntimeError('Reader readiness or rollback guard did not pass; compact cutover held, legacy data preserved')
  time.sleep(5)
 # The first small canary can run before a sample exists. Large new runs are
 # held until measurement; existing active runs are never paused or reset.
 code="import os,psycopg;db=psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True);db.execute('UPDATE get_capacity_policy SET enabled=true,updated_at=now() WHERE id=1')"
 subprocess.run(command[:command.index('-m')]+['-c',code],cwd=root,env=environment,check=True,timeout=15)
 subprocess.run(['systemctl','enable','--now','internet-map-receipt-backfill'],check=True,timeout=30)
 print(json.dumps({'compact_writer':True,'reader_floor_verified':True,'capacity_forecast_enabled':True,'legacy_backfill':'supervised','existing_work_preserved':True}))

if __name__=='__main__':main()
