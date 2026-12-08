"""Idempotent PostgreSQL capacity profile for the dedicated8GiB Map controller."""
import argparse,json,os,subprocess,time,fcntl
from pathlib import Path

PROFILE="""# Internet Map durable ingest/projection capacity profile
shared_buffers = '2GB'
effective_cache_size = '5GB'
work_mem = '4MB'
maintenance_work_mem = '256MB'
wal_buffers = '32MB'
max_wal_size = '4GB'
min_wal_size = '1GB'
checkpoint_timeout = '15min'
checkpoint_completion_target = 0.9
autovacuum_naptime = '10s'
"""

def sql(statement):return subprocess.check_output(['runuser','-u','postgres','--','psql','-XAt','-d','postgres','-c',statement],text=True).strip()

def main():
 p=argparse.ArgumentParser();p.add_argument('--apply',action='store_true');a=p.parse_args()
 if os.geteuid()!=0:raise RuntimeError('Run as root on the dedicated Map controller')
 guard=open('/run/lock/internet-map-postgres-tuning.lock','a')
 fcntl.flock(guard,fcntl.LOCK_EX)
 databases=sql("SELECT datname FROM pg_database WHERE NOT datistemplate AND datname NOT IN ('postgres','internet_map_get','get_wp_validation','get_integration_test')")
 if databases:raise RuntimeError('Unexpected databases; do not restart a shared PostgreSQL cluster')
 config=Path(sql('SHOW config_file'));version=config.parent.parent.name;cluster=config.parent.name
 if not str(config).startswith('/etc/postgresql/') or not version.isdigit():raise RuntimeError('Unexpected PostgreSQL configuration layout')
 mem=dict(line.split(':',1) for line in Path('/proc/meminfo').read_text().splitlines())
 if int(mem['MemTotal'].split()[0])<7*1024*1024:raise RuntimeError('Profile requires at least7GiB RAM')
 settings={'shared_buffers':sql('SHOW shared_buffers'),'max_wal_size':sql('SHOW max_wal_size')}
 print(json.dumps({'current':settings,'apply':a.apply}),flush=True)
 if not a.apply:return
 folder=config.parent/'conf.d';folder.mkdir(exist_ok=True);path=folder/'internet-map-pipeline.conf'
 if "include_dir = 'conf.d'" not in config.read_text() and "include_dir 'conf.d'" not in config.read_text():raise RuntimeError('Expected active conf.d include')
 old=path.read_bytes() if path.exists() else None
 if old==PROFILE.encode() and settings['shared_buffers']=='2GB' and sql("SELECT count(*) FROM pg_settings WHERE pending_restart")=='0':print('{"changed":false}');return
 path.write_text(PROFILE);path.chmod(0o644)
 unit='postgresql@'+version+'-'+cluster;restarted=False
 try:
  errors=sql("SELECT coalesce(json_agg(json_build_object('name',name,'error',error))::text,'[]') FROM pg_file_settings WHERE error IS NOT NULL AND NOT (name IN ('shared_buffers','wal_buffers') AND error='setting could not be applied')")
  if errors!='[]':raise RuntimeError('PostgreSQL rejected profile: '+errors)
  sql('SELECT pg_reload_conf()');time.sleep(1)
  pending=sql("SELECT count(*) FROM pg_settings WHERE pending_restart AND name IN ('shared_buffers','wal_buffers')")
  if pending!='0':
   print(json.dumps({'maintenance':'postgresql_restart','unit':unit,'reason':'postmaster_settings_changed'}),flush=True)
   restarted=True;subprocess.run(['systemctl','restart',unit],check=True)
  for _ in range(30):
   try:
    if sql('SHOW shared_buffers')=='2GB':break
   except subprocess.CalledProcessError:pass
   time.sleep(1)
  else:raise RuntimeError('PostgreSQL did not recover with expected settings')
 except Exception:
  if old is None:path.unlink(missing_ok=True)
  else:path.write_bytes(old)
  if restarted:subprocess.run(['systemctl','restart',unit],check=True)
  raise
 print(json.dumps({'changed':True,'shared_buffers':sql('SHOW shared_buffers'),'max_wal_size':sql('SHOW max_wal_size')}),flush=True)

if __name__=='__main__':main()
