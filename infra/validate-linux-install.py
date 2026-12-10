"""Real installer/systemd fault fixture, restricted to a disposable GitHub VM.

No cloud API, saved credentials, external target input or private tool is used.
The VM and all generated service state are discarded by the CI provider.
"""
import fcntl,hashlib,importlib.util,json,os,subprocess,sys,tempfile,time
from pathlib import Path
from uuid import uuid4


def run(*args,**kwargs):return subprocess.run([str(a) for a in args],check=True,**kwargs)
def main():
 if os.environ.get('IMAP_DISPOSABLE_CI')!='1' or os.environ.get('GITHUB_ACTIONS')!='true' or os.geteuid()!=0:
  raise RuntimeError('Only run on the explicitly isolated disposable GitHub runner')
 root=Path(__file__).resolve().parents[1];installed=Path('/opt/internet-map')
 if (installed/'get_control').exists():raise RuntimeError('Fixture requires an empty VM, never an existing deployment')
 spec=importlib.util.spec_from_file_location('manager',root/'infra/internet_map_manager.py');manager=importlib.util.module_from_spec(spec);spec.loader.exec_module(manager)
 def pid(unit):return subprocess.check_output(['systemctl','show',unit,'-p','MainPID','--value'],text=True).strip()
 def database(code):
  return subprocess.check_output(['runuser','-u','internet-map','--',str(installed/'venv/bin/python'),'-c',"import psycopg;db=psycopg.connect('dbname=internet_map_get user=internet-map host=/var/run/postgresql',autocommit=True);"+code],cwd=installed,text=True).strip()
 def wait_health():
  import urllib.request
  end=time.monotonic()+60
  while time.monotonic()<end:
   try:
    values=dict(line.split('=',1) for line in Path('/etc/internet-map/control.env').read_text().splitlines() if '=' in line)
    request=urllib.request.Request('http://127.0.0.1:3510/api/v2/health',headers={'Authorization':'Bearer '+values['INTERNET_MAP_V2_KEY'].strip(chr(34))})
    with urllib.request.urlopen(request,timeout=2) as response:
     if response.status==200:return
   except OSError:pass
   time.sleep(.5)
  raise AssertionError('Controller never became healthy')
 with tempfile.TemporaryDirectory(prefix='imap-ci-') as temporary:
  temp=Path(temporary);archive=temp/'release.tar.gz';sha,_=manager.make_package(root,None,archive,standalone=True)
  base=[sys.executable,root/'infra/install-get-controller.py','--standalone','--archive',archive,'--sha256',sha]
  run(*base);wait_health()
  sentinel=Path('/root/cnc-retained-input.txt');sentinel.write_text('retained input fixture\n');sentinel_hash=hashlib.sha256(sentinel.read_bytes()).hexdigest()
  paused=uuid4();database("db.execute(\"INSERT INTO get_runs(id,name,state) VALUES(%s,'preserve pause','paused')\",("+repr(str(paused))+",))")
  ui_pid=pid('internet-map-get-ui');agent_sha=hashlib.sha256((installed/'bin/get-agent').read_bytes()).hexdigest()
  durable=[sys.executable,root/'infra/install-durable-pipeline.py','--archive',archive,'--sha256',sha,'--defer-storage-activation']
  with Path('/run/lock/internet-map-controller-deploy.lock').open('a') as lock:
   fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
   result=subprocess.run([str(a) for a in durable],capture_output=True,text=True)
   assert result.returncode and 'already running' in result.stderr
  # Exercise the exact Manager launcher. Its dispatching client exits while
  # systemd owns the install; a second client must attach to that same job.
  import ast
  launch_source=next(n.value for n in ast.walk(ast.parse(Path(manager.__file__).read_text())) if isinstance(n,ast.Constant) and isinstance(n.value,str) and 'launcher.write_text' in n.value)
  payload=json.dumps({'archive':str(archive),'sha256':sha,'standalone':True,'nonce':uuid4().hex[:6]})
  def dispatch():return json.loads(subprocess.check_output([sys.executable,'-c',launch_source],input=payload,text=True))['unit']
  install_unit=dispatch();assert dispatch()==install_unit
  deadline=time.monotonic()+600
  while True:
   properties=dict(line.split('=',1) for line in subprocess.check_output(['systemctl','show',install_unit,'-p','ActiveState','-p','Result','-p','ExecMainStatus'],text=True).splitlines())
   if properties['ActiveState'] in ('inactive','failed'):
    if properties.get('Result')!='success' or properties.get('ExecMainStatus')!='0':
     subprocess.run(['journalctl','-u',install_unit,'-n','60','--no-pager']);raise AssertionError('Detached installer did not complete')
    break
   if time.monotonic()>deadline:raise AssertionError('Detached installer deadline exceeded')
   time.sleep(.5)
  assert dispatch() is None,'Committed installation was needlessly repeated'
  wait_health()
  run('systemctl','start','internet-map-result-cleanup')
  run(sys.executable,root/'infra/activate-compact-storage.py')
  assert database("print(db.execute('SELECT writer FROM get_receipt_control').fetchone()[0])")=='compact'
  assert pid('internet-map-get-ui')==ui_pid,'Unchanged dashboard was restarted'
  assert hashlib.sha256((installed/'bin/get-agent').read_bytes()).hexdigest()==agent_sha
  run('systemctl','stop','internet-map-get-control')
  assert dispatch() is None,'Service repair unexpectedly queued a reinstall'
  wait_health();assert pid('internet-map-get-ui')==ui_pid
  stage=(installed/'get_control').resolve().parent
  immutable=stage/'get_control/server.py';before=hashlib.sha256(immutable.read_bytes()).hexdigest()
  run(*durable);wait_health()
  assert hashlib.sha256(immutable.read_bytes()).hexdigest()==before
  assert json.loads((stage/'receipt.json').read_text())['release']==sha
  assert database("print(db.execute('SELECT state FROM get_runs WHERE id=%s',("+repr(str(paused))+",)).fetchone()[0])")=='paused'
  assert hashlib.sha256(sentinel.read_bytes()).hexdigest()==sentinel_hash
  # Fail one systemd activation after links switch, then exercise real rollback.
  wrapper=temp/'commands';wrapper.mkdir();flag=temp/'fail-once';flag.touch()
  executable=wrapper/'systemctl'
  executable.write_text('#!/bin/sh\nif [ -e '+str(flag)+' ] && [ "$1" = "start" ] && [ "$2" = "internet-map-get-control" ]; then rm '+str(flag)+'; exit 71; fi\nexec /usr/bin/systemctl "$@"\n');executable.chmod(0o755)
  original_gate=(root/'get_engine/cpu_gate.go').read_bytes()
  try:
   (root/'get_engine/cpu_gate.go').write_bytes(original_gate+b'\n// Isolated rollback fixture build identity.\n')
   variant=temp/'variant.tar.gz';variant_sha,_=manager.make_package(root,None,variant,standalone=True)
  finally:(root/'get_engine/cpu_gate.go').write_bytes(original_gate)
  variant_command=[sys.executable,root/'infra/install-durable-pipeline.py','--archive',variant,'--sha256',variant_sha,'--defer-storage-activation']
  failed=subprocess.run([str(a) for a in variant_command],env=dict(os.environ,PATH=str(wrapper)+':'+os.environ['PATH']))
  assert failed.returncode,'Injected activation failure was ignored'
  wait_health();assert (installed/'get_control').resolve().parent==stage
  assert hashlib.sha256((installed/'bin/get-agent').read_bytes()).hexdigest()==agent_sha,'Worker artifact did not roll back'
  run(*durable);wait_health()
  # A rollback to an incompatible module is refused by the stable guard.
  incompatible=temp/'old-ledger.py';incompatible.write_text('READER_VERSION=0\n');incompatible.chmod(0o644);temp.chmod(0o755)
  database('db.execute("UPDATE get_receipt_control SET minimum_reader=2")')
  check="from get_control.reader_guard import check;check(db,"+repr(str(incompatible))+")"
  denied=subprocess.run(['runuser','-u','internet-map','--',str(installed/'venv/bin/python'),'-c',"import psycopg;db=psycopg.connect('dbname=internet_map_get user=internet-map host=/var/run/postgresql',autocommit=True);"+check],cwd=installed,capture_output=True,text=True)
  assert denied.returncode and 'unsafe rollback refused' in denied.stderr
  # Separate socket-only PostgreSQL and transient systemd fixture: stop/start DB
  # and SIGSTOP a live projector. Production database is never used here.
  run(installed/'venv/bin/python',root/'infra/validate-service-recovery.py')
  assert hashlib.sha256(sentinel.read_bytes()).hexdigest()==sentinel_hash
  print(json.dumps({'real_installer':True,'detached_resume_same_job':True,'concurrent_deploy_refused':True,'immutable_resume':True,'rollback':True,'paused_run_preserved':True,'retained_input_preserved':True,'unchanged_ui_pid':ui_pid,'reader_floor_enforced':True}))

if __name__=='__main__':main()
