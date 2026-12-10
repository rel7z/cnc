"""Install isolated admission/projection without resetting production work."""
import argparse,hashlib,json,os,shutil,subprocess,tarfile,time,urllib.request
from pathlib import Path
from release_components import digest
p=argparse.ArgumentParser(description=__doc__);p.add_argument('--archive',type=Path,required=True);p.add_argument('--sha256',required=True);p.add_argument('--defer-storage-activation',action='store_true');a=p.parse_args()
if os.geteuid()!=0:raise RuntimeError('Run as root')
if hashlib.sha256(a.archive.read_bytes()).hexdigest()!=a.sha256:raise ValueError('Release checksum mismatch')
subprocess.run(['pg_isready','-q','-t','5','-d','internet_map_get'],check=True)
root=Path('/opt/internet-map');stage=root/'releases'/('durable-'+a.sha256[:20]);stage.mkdir(exist_ok=True)
with tarfile.open(a.archive) as package:
 for m in package.getmembers():
  if not m.isfile() or Path(m.name).is_absolute() or '..' in Path(m.name).parts:raise ValueError('Unsafe package')
 package.extractall(stage,filter='data')
for path in stage.rglob('*'):
 if not path.is_symlink():path.chmod(0o755 if path.is_dir() else 0o644)
worker_changed=digest(stage/'get_engine')!=digest(root/'get_engine')
ui_changed=digest(stage/'web')!=digest(root/'web')
env=dict(os.environ,PATH=str(root/'go-runtime/go/bin')+':'+os.environ['PATH'],GOMAXPROCS='2',GOFLAGS='-p=2',CGO_ENABLED='0',GOCACHE=str(root/'build-cache/cache'),PYTHONPATH=str(stage)+':'+str(stage/'tests'))
subprocess.run([root/'venv/bin/python',stage/'infra/run-isolated-regressions.py','--root',stage,'--log',stage/'postgres-validation.log'],check=True,timeout=3600)
with (stage/'validation.log').open('w') as log:
 if worker_changed:subprocess.run(['go','test','./...'],cwd=stage/'get_engine',env=env,stdout=log,stderr=subprocess.STDOUT,check=True)
 if worker_changed:subprocess.run(['go','build','-ldflags=-s -w','-o',stage/'get-agent','.'],cwd=stage/'get_engine',env=env,stdout=log,stderr=subprocess.STDOUT,check=True)
if not worker_changed:shutil.copy2(root/'bin/get-agent',stage/'get-agent')
print('Exact release regressions passed; unchanged worker artifact retained' if not worker_changed else 'Exact release regression and Go tests passed',flush=True)
# Extend existing generations across the short admission cutover. No run is reset.
subprocess.run(['runuser','-u','internet-map','--','psql','-d','internet_map_get','-v','ON_ERROR_STOP=1','-c',"SET lock_timeout='5s'; WITH selected AS (SELECT id FROM get_blocks WHERE state='leased' ORDER BY id FOR UPDATE SKIP LOCKED) UPDATE get_blocks b SET expires_at=greatest(b.expires_at,now()+interval '10 minutes') FROM selected s WHERE b.id=s.id;"],check=True,stdout=subprocess.DEVNULL)
# Build the UI before stopping live services. Turbopack needs local dependencies.
if ui_changed:
 subprocess.run([root/'venv/bin/python',stage/'infra/dedupe-release-dependencies.py','--root',root,'--apply'],check=True)
 web=stage/'web'
 dependencies=web/'node_modules'
 if dependencies.is_symlink():dependencies.unlink()
 if not dependencies.exists():
  # Linux release directories share a filesystem. Hardlink unchanged immutable
  # dependencies so backend updates do not consume another 0.5GiB each time.
  command=['cp','-al',str((root/'web/node_modules').resolve()),str(dependencies)]
  if subprocess.run(command).returncode:
   shutil.rmtree(dependencies,ignore_errors=True)
   subprocess.run(['cp','-a','--reflink=auto',str((root/'web/node_modules').resolve()),str(dependencies)],check=True)
 subprocess.run([root/'runtime/bin/node',web/'node_modules/next/dist/bin/next','build'],cwd=web,env=dict(os.environ,PATH=str(root/'runtime/bin')+':'+os.environ['PATH']),check=True)
for statement in ["CREATE INDEX CONCURRENTLY IF NOT EXISTS get_receipt_task ON get_attempt_receipts(task_id)","CREATE INDEX CONCURRENTLY IF NOT EXISTS get_gc_empty ON get_pipeline_inbox(id) WHERE state='projected' AND payload IS NULL","CREATE INDEX CONCURRENTLY IF NOT EXISTS get_gc_payload ON get_pipeline_inbox(id) WHERE state='projected' AND payload IS NOT NULL"]:
 subprocess.run(['runuser','-u','internet-map','--','psql','-X','-d','internet_map_get','-v','ON_ERROR_STOP=1','-c',statement],check=True)
old={}
for name in ['get_control','get_engine','infra','web','s3_datasets.py']:
 current=root/name
 if current.is_symlink():old[name]=os.readlink(current)
 elif current.is_file():
  previous=stage/('previous-'+name);shutil.copy2(current,previous);old[name]=str(previous)
 else:raise RuntimeError('Unexpected release artifact layout: '+name)
units=['internet-map-ingest.service','internet-map-projector@.service','internet-map-result-archive.service','internet-map-wordpress-campaign.service','internet-map-result-cleanup.service','internet-map-cold-archive@.service','internet-map-disk-reclaim.service','internet-map-disk-reclaim.timer']
unit_rollback=stage/'previous-units';unit_rollback.mkdir(exist_ok=True)
for unit in units:
 current=Path('/etc/systemd/system')/unit
 if current.exists():shutil.copy2(current,unit_rollback/unit)
campaign_active=subprocess.run(['systemctl','is-active','--quiet','internet-map-wordpress-campaign']).returncode==0
receipt={'release':a.sha256,'old_links':old,'enabled':False,'time':time.time(),'worker_changed':worker_changed,'ui_changed':ui_changed};(stage/'rollback.json').write_text(json.dumps(receipt));(stage/'rollback.json').chmod(0o600)
storage_services=['internet-map-result-cleanup','internet-map-cold-archive@results','internet-map-cold-archive@membership','internet-map-disk-reclaim.timer','internet-map-disk-reclaim.service']
storage_was_active=[name for name in storage_services if subprocess.check_output(['systemctl','show','-p','ActiveState','--value',name],text=True).strip() in ('active','activating','deactivating')]
subprocess.run(['systemctl','stop',*storage_was_active],check=True,timeout=75) if storage_was_active else None
subprocess.run(['systemctl','stop','internet-map-get-control','internet-map-ingest']+(['internet-map-get-ui'] if ui_changed else []),check=True,timeout=60)
try:
 for name in old:
  link=root/('.durable-'+name);link.unlink(missing_ok=True);link.symlink_to(stage/name if name!='web' or ui_changed else old[name]);os.replace(link,root/name)
 code="from get_control.schema import initialize;import psycopg;db=psycopg.connect('dbname=internet_map_get user=internet-map host=/var/run/postgresql',autocommit=True);db.execute(\"SET lock_timeout='15s'\");initialize(db)"
 subprocess.run(['runuser','-u','internet-map','--',root/'venv/bin/python','-c',code],cwd=root,check=True)
 subprocess.run(['runuser','-u','internet-map','--','psql','-X','-d','internet_map_get','-v','ON_ERROR_STOP=1','-c',"INSERT INTO get_storage_progress(name,detail) SELECT 'baseline_'||c.relname,jsonb_build_object('bytes',pg_total_relation_size(c.oid),'rows',greatest(c.reltuples,1)) FROM pg_class c WHERE c.oid IN ('get_results'::regclass,'get_pipeline_inbox'::regclass,'get_dataset_domains'::regclass) ON CONFLICT DO NOTHING"],check=True,stdout=subprocess.DEVNULL)
 units=['internet-map-ingest.service','internet-map-projector@.service','internet-map-result-archive.service','internet-map-wordpress-campaign.service','internet-map-result-cleanup.service','internet-map-cold-archive@.service','internet-map-disk-reclaim.service','internet-map-disk-reclaim.timer']
 for unit in units:shutil.copy2(stage/'infra'/unit,Path('/etc/systemd/system')/unit)
 drop=Path('/etc/systemd/system/internet-map-get-control.service.d');drop.mkdir(exist_ok=True)
 (drop/'30-durable-admission.conf').write_text('[Service]\nEnvironment=GET_INGEST_URL=http://127.0.0.1:3511\n')
 subprocess.run(['systemctl','daemon-reload'],check=True)
 services=['internet-map-ingest',*['internet-map-projector@'+str(i) for i in range(4)],'internet-map-result-archive']
 subprocess.run(['systemctl','enable','--now',*services],check=True)
 for service in services[1:]:subprocess.run(['systemctl','restart',service],check=True)
 for n in range(30):
  try:
   with urllib.request.urlopen('http://127.0.0.1:3511/health',timeout=2) as response:
    if response.status==200:break
  except OSError:
   if n==29:raise
   time.sleep(1)
 subprocess.run(['runuser','-u','internet-map','--','psql','-d','internet_map_get','-v','ON_ERROR_STOP=1','-c','UPDATE get_pipeline_config SET enabled=true,worker_ids=NULL WHERE id=1'],check=True,stdout=subprocess.DEVNULL)
 binary=root/'bin/get-agent'
 if worker_changed:
  shutil.copy2(binary,binary.with_name('get-agent.before-durable-'+a.sha256[:12]));shutil.copy2(stage/'get-agent',binary);binary.chmod(0o755)
 subprocess.run(['systemctl','start','internet-map-get-control']+(['internet-map-get-ui'] if ui_changed else []),check=True)
 if not a.defer_storage_activation:subprocess.run(['systemctl','enable','--now','internet-map-result-cleanup','internet-map-cold-archive@results','internet-map-cold-archive@membership','internet-map-disk-reclaim.timer'],check=True)
 if campaign_active:subprocess.run(['systemctl','restart','internet-map-wordpress-campaign'],check=True)
 receipt.update(enabled=True,agent_sha256=hashlib.sha256(binary.read_bytes()).hexdigest());(stage/'receipt.json').write_text(json.dumps(receipt,indent=2))
 print(json.dumps(receipt),flush=True)
except BaseException:
 subprocess.run(['systemctl','stop','internet-map-result-cleanup','internet-map-cold-archive@results','internet-map-cold-archive@membership','internet-map-disk-reclaim.timer'],check=False)
 subprocess.run(['systemctl','stop','internet-map-ingest',*['internet-map-projector@'+str(i) for i in range(4)],'internet-map-result-archive'],check=False)
 for name,target in old.items():
  link=root/name;link.unlink(missing_ok=True);link.symlink_to(target)
 for unit in units:
  if (unit_rollback/unit).exists():shutil.copy2(unit_rollback/unit,Path('/etc/systemd/system')/unit)
 subprocess.run(['systemctl','daemon-reload'])
 if storage_was_active:subprocess.run(['systemctl','start',*storage_was_active],check=False)
 subprocess.run(['systemctl','start','internet-map-get-control','internet-map-get-ui','internet-map-ingest',*['internet-map-projector@'+str(i) for i in range(4)],'internet-map-result-archive']);raise
