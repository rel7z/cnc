"""Install the acquisition role on existing CNC workers using targeted REST only."""
import hashlib,io,json,os,shlex,subprocess,tarfile,time
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from get_control import cnc_deploy

ROOT=Path('/var/lib/internet-map-deploy/collection')
BOOTSTRAP=r'''
import hashlib,json,os,subprocess,sys,tarfile,tempfile,time,zipfile
from pathlib import Path
archive=Path(sys.argv[1]);digest=sys.argv[2]
if hashlib.sha256(archive.read_bytes()).hexdigest()!=digest:raise RuntimeError('Collection package digest mismatch')
before=subprocess.check_output(['systemctl','show','internet-map-get-agent','-p','MainPID'],text=True).strip()
base=Path('/opt/internet-map/collection-releases');base.mkdir(parents=True,exist_ok=True);base.chmod(0o755)
stage=Path(tempfile.mkdtemp(prefix='collection-',dir=base))
with tarfile.open(archive) as package:
 for m in package.getmembers():
  if not m.isfile() or m.size>100*1024**2 or Path(m.name).is_absolute() or '..' in Path(m.name).parts:raise RuntimeError('Invalid collection package')
 package.extractall(stage,filter='data')
meta=json.loads((stage/'runtime.json').read_text())
if meta['python']!=str(sys.version_info.major)+'.'+str(sys.version_info.minor):raise RuntimeError('Collector Python ABI differs from dependency wheel')
deps=stage/'deps';deps.mkdir()
for wheel in stage.glob('*.whl'):
 with zipfile.ZipFile(wheel) as z:
  if any(Path(n).is_absolute() or '..' in Path(n).parts for n in z.namelist()):raise RuntimeError('Unsafe dependency wheel')
  z.extractall(deps)
 wheel.unlink()
for parent,dirs,files in os.walk(stage):
 os.chmod(parent,0o755)
 for name in files:os.chmod(Path(parent)/name,0o644)
subprocess.run(['/usr/bin/python3','-c','import duckdb; from get_control.collection_worker import source_url'],cwd=stage,env=dict(os.environ,PYTHONPATH=str(deps)),check=True)
link=Path('/opt/internet-map/collection.next');link.unlink(missing_ok=True);link.symlink_to(stage);os.replace(link,'/opt/internet-map/collection')
unit=Path('/etc/systemd/system/internet-map-collection-worker.service');unit.write_bytes((stage/'internet-map-collection-worker.service').read_bytes())
subprocess.run(['systemctl','daemon-reload'],check=True)
subprocess.run(['systemctl','enable','internet-map-collection-worker'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
subprocess.run(['systemctl','restart','internet-map-collection-worker'],check=True)
time.sleep(2)
after=subprocess.check_output(['systemctl','show','internet-map-get-agent','-p','MainPID'],text=True).strip()
active=subprocess.check_output(['systemctl','is-active','internet-map-collection-worker'],text=True).strip()
print(json.dumps({'sha256':digest,'active':active,'get_agent_unchanged':before==after}))
'''


def main():
 ROOT.mkdir(parents=True,exist_ok=True)
 fleet=json.loads(Path('/etc/internet-map/deploy-fleet.json').read_text());origin=fleet['cnc_url']
 workers={k:v for k,v in fleet['workers'].items() if k.startswith('get-cnc-do-worker-')}
 if len(workers)!=8:raise RuntimeError('Expected the eight existing CNC workers')
 state_path=ROOT/'rollout.json'
 state=json.loads(state_path.read_text()) if state_path.exists() else None
 if state:
  source=Path('/opt/internet-map');archive=Path(state['archive'])
  if hashlib.sha256(archive.read_bytes()).hexdigest()!=state['sha256']:raise RuntimeError('Stored rollout archive checksum differs')
  with tarfile.open(archive) as package:
   inputs={'get_control/'+name:source/'get_control'/name for name in ('__init__.py','collection_worker.py','domain.py','commoncrawl.py','crtsh.py','ingest.py')}
   inputs['internet-map-collection-worker.service']=source/'infra/internet-map-collection-worker.service'
   matches=all(package.extractfile(name).read()==path.read_bytes() for name,path in inputs.items())
  if not matches:
   if any(not item.get('report') for item in state['workers'].values()):raise RuntimeError('Previous collector rollout still needs verification; preserve its job IDs')
   (ROOT/('rollout-'+state['sha256']+'.json')).write_text(json.dumps(state));state=None
 if state is None:
  import duckdb,sys
  subprocess.run(['/opt/internet-map/venv/bin/python','-m','pip','download','--only-binary=:all:','--no-deps','--dest',str(ROOT),'duckdb=='+duckdb.__version__],check=True,stdout=subprocess.DEVNULL)
  wheel=next(ROOT.glob('duckdb-*.whl'));source=Path('/opt/internet-map')
  archive=ROOT/('collector-'+str(time.time_ns())+'.tar.gz')
  with tarfile.open(archive,'w:gz') as package:
   for name in ('__init__.py','collection_worker.py','domain.py','commoncrawl.py','crtsh.py','ingest.py'):package.add(source/'get_control'/name,arcname='get_control/'+name,recursive=False)
   package.add(source/'infra/internet-map-collection-worker.service',arcname='internet-map-collection-worker.service',recursive=False)
   package.add(wheel,arcname=wheel.name,recursive=False)
   raw=json.dumps({'python':str(sys.version_info.major)+'.'+str(sys.version_info.minor)}).encode();item=tarfile.TarInfo('runtime.json');item.size=len(raw);package.addfile(item,io.BytesIO(raw))
  state={'sha256':hashlib.sha256(archive.read_bytes()).hexdigest(),'archive':str(archive),'workers':{}}
  state_path.write_text(json.dumps(state));state_path.chmod(0o600)
 for name,host in workers.items():
  if name in state['workers']:continue
  command='python3 -c '+shlex.quote(BOOTSTRAP)+" '{input}' "+state['sha256']
  job=cnc_deploy.request(origin,'jobs/targeted',{'name':'Internet Map source collector '+name+' '+state['sha256'][:12],'command':command,'worker_ids':[host['cnc_worker_id']],'input_file':state['archive'],'timeout_seconds':180})
  state['workers'][name]={'job_id':job['job_id']};state_path.write_text(json.dumps(state))
 pending=True
 while pending:
  pending=False
  for name,item in state['workers'].items():
   if item.get('report'):continue
   report=cnc_deploy.poll_job(origin,item['job_id'])
   if report is None:pending=True;continue
   if report.get('sha256')!=state['sha256'] or report.get('active')!='active' or not report.get('get_agent_unchanged'):raise RuntimeError('Collector rollout verification failed: '+name)
   item['report']=report;state_path.write_text(json.dumps(state));print(json.dumps({'worker':name,'collector':'active','get_agent_unchanged':True}),flush=True)
  if pending:time.sleep(2)
 print(json.dumps({'ready':len(state['workers']),'transport':'cnc-rest','sha256':state['sha256']}),flush=True)

if __name__=='__main__':main()
