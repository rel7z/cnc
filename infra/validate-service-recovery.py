"""Root-only fault test: disposable PostgreSQL and systemd unit, no production DB."""
import json,os,pwd,shutil,subprocess,tempfile,time
from pathlib import Path
from uuid import uuid4


def main():
 if os.geteuid()!=0:raise RuntimeError('Requires root for isolated systemd test')
 root=Path('/opt/internet-map')
 if not (root/'get_control/projection.py').is_file():raise RuntimeError('Installed application is required for the service-user fixture')
 user=pwd.getpwnam('internet-map');directory=Path(tempfile.mkdtemp(prefix='imap-fault-',dir='/var/tmp'))
 os.chown(directory,user.pw_uid,user.pw_gid);directory.chmod(0o700)
 pg=Path('/usr/lib/postgresql/16/bin');unit='imap-fault-'+uuid4().hex[:12]
 python=Path('/opt/internet-map/venv/bin/python')
 def as_user(*args):return subprocess.run(['runuser','-u','internet-map','--',*map(str,args)],check=True,stdout=subprocess.DEVNULL)
 def ctl(*args):return as_user(pg/'pg_ctl','-D',directory/'db',*args)
 def properties():
  output=subprocess.check_output(['systemctl','show',unit,'-p','MainPID','-p','NRestarts','-p','ActiveState'],text=True)
  return dict(line.split('=',1) for line in output.strip().splitlines())
 def wait(predicate,seconds=45):
  until=time.monotonic()+seconds
  while time.monotonic()<until:
   if predicate():return
   time.sleep(.25)
  subprocess.run(['systemctl','show',unit,'-p','Result','-p','ExecMainStatus','-p','MainPID'])
  subprocess.run(['journalctl','-u',unit,'-n','30','--no-pager','-o','cat'])
  raise AssertionError('Isolated recovery deadline exceeded')
 try:
  as_user(pg/'initdb','-D',directory/'db','--no-locale','--encoding=UTF8','-A','trust','-U','internet-map')
  with (directory/'db/postgresql.conf').open('a') as output:
   output.write("\nlisten_addresses=''\nport=55449\nunix_socket_directories='"+str(directory)+"'\nshared_buffers='16MB'\nmax_connections=20\n")
  ctl('-l',directory/'postgres.log','start','-w')
  import psycopg
  dsn='dbname=postgres user=internet-map host='+str(directory)+' port=55449'
  with psycopg.connect(dsn,autocommit=True) as db:
   db.execute((root/'get_control/schema.sql').read_text())
  command=['systemd-run','--unit='+unit,'--property=User=internet-map','--property=Restart=always','--property=RestartSec=1',
   '--property=StartLimitIntervalSec=0','--property=WatchdogSec=5','--property=TimeoutAbortSec=2','--property=NotifyAccess=main',
   '--property=WorkingDirectory='+str(root),'--setenv=PYTHONPATH='+str(root),'--setenv=GET_DATABASE_URL='+dsn,
   '--setenv=GET_SERVICE_HEALTH_ROOT='+str(directory/'health'),str(python),'-m','get_control.projection','--worker','0','--workers','1']
  subprocess.run(command,check=True,stdout=subprocess.DEVNULL)
  health=directory/'health/projector-0.json'
  wait(lambda:health.exists())
  first=properties()['MainPID'];start=time.monotonic()
  ctl('restart','-m','fast','-w')
  wait(lambda:properties()['MainPID'] not in ('0',first) and health.exists() and json.loads(health.read_text())['pid']==int(properties()['MainPID']))
  recovered=round(time.monotonic()-start,2)
  # A live-but-stuck process must also be replaced by systemd.
  pid=properties()['MainPID'];subprocess.run(['kill','-STOP',pid],check=True);start=time.monotonic()
  wait(lambda:properties()['MainPID'] not in ('0',pid) and json.loads(health.read_text())['pid']==int(properties()['MainPID']))
  stuck=round(time.monotonic()-start,2)
  print(json.dumps({'database_restart_recovered_seconds':recovered,'stuck_process_recovered_seconds':stuck,'service':properties()}))
 finally:
  subprocess.run(['systemctl','stop',unit],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
  subprocess.run(['systemctl','reset-failed',unit],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
  if (directory/'db/postmaster.pid').exists():ctl('stop','-m','immediate','-w')
  shutil.rmtree(directory)

if __name__=='__main__':main()
