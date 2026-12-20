#!/usr/bin/env python3
"""Controller-free file distribution over existing OpenSSH connections."""
import argparse,concurrent.futures,csv,fcntl,hashlib,inspect,json,os,re,shlex,shutil,stat,subprocess,sys,tempfile,time
from pathlib import Path
from uuid import uuid4

SUPPORT=Path.home()/('Library/Application Support/CNC Workers' if sys.platform=='darwin' else '.config/cnc-workers')
ALIAS=re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$')


def private_json(path,value):
 path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
 if path.is_symlink():raise ValueError('Refusing a symlink state file')
 fd,name=tempfile.mkstemp(prefix='.state-',dir=path.parent)
 try:
  with os.fdopen(fd,'w') as stream:json.dump(value,stream,indent=2);stream.flush();os.fsync(stream.fileno())
  os.replace(name,path)
 finally:Path(name).unlink(missing_ok=True)


def digest(path):
 value=hashlib.sha256()
 with Path(path).open('rb') as stream:
  for chunk in iter(lambda:stream.read(1024*1024),b''):value.update(chunk)
 return value.hexdigest()


def commit_upload(payload,root=Path('/root')):
 """Executed on a worker; no worker daemon or controller is needed."""
 root=Path(root);name=payload['filename'];job=payload['job']
 if not name or name in ('.','..') or Path(name).name!=name or '/' in name or '\\' in name or any(ord(c)<32 for c in name):raise ValueError('Invalid filename')
 if not re.fullmatch(r'[a-f0-9]{32}',job):raise ValueError('Invalid transfer ID')
 staged=root/('.cnc-upload-'+job+'.part');target=root/name
 if root.is_symlink() or staged.is_symlink() or target.is_symlink():raise ValueError('Symlink upload refused')
 locks=root/'.cnc-distribution-locks';backups=root/'.cnc-distribution-backups'
 for folder in (locks,backups):
  if folder.is_symlink():raise ValueError('Symlink state directory refused')
  folder.mkdir(mode=0o700,exist_ok=True)
 with (locks/hashlib.sha256(name.encode()).hexdigest()).open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  fd=os.open(staged,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
  try:
   if not stat.S_ISREG(os.fstat(fd).st_mode):raise ValueError('Upload is not a regular file')
   actual=hashlib.sha256()
   with os.fdopen(os.dup(fd),'rb') as stream:
    for chunk in iter(lambda:stream.read(1024*1024),b''):actual.update(chunk)
   if actual.hexdigest()!=payload['sha256']:raise ValueError('Upload checksum mismatch; previous file retained')
   os.fchmod(fd,0o600);os.fsync(fd)
  finally:os.close(fd)
  backup=None
  if target.exists():
   if not target.is_file():raise ValueError('Destination is not a regular file')
   folder=backups/job;folder.mkdir(mode=0o700,exist_ok=True)
   backup=folder/name
   if not backup.exists():shutil.copy2(target,backup)
  os.replace(staged,target)
  fd=os.open(root,os.O_RDONLY)
  try:os.fsync(fd)
  finally:os.close(fd)
  return {'path':str(target),'sha256':digest(target),'bytes':target.stat().st_size,'backup':str(backup) if backup else None}


REMOTE_COMMIT='import os,re,json,sys,stat,shutil,fcntl,hashlib\nfrom pathlib import Path\n'+inspect.getsource(digest)+'\n'+inspect.getsource(commit_upload)+"\nprint(json.dumps(commit_upload(json.loads(sys.argv[1]))))"


def bounded_command(args,timeout,env=None):
 with tempfile.TemporaryFile() as stdout,tempfile.TemporaryFile() as stderr:
  result=subprocess.run(args,stdout=stdout,stderr=stderr,timeout=timeout,env=env,stdin=subprocess.DEVNULL)
  def tail(stream):stream.seek(0,2);size=stream.tell();stream.seek(max(0,size-65536));return stream.read().decode(errors='replace')
  return result.returncode,tail(stdout),tail(stderr)


def password_auth(profile):
 return profile.get('auth_mode')!='bootstrap' and bool(os.environ.get('CNC_WORKER_PASSWORD') or profile.get('password_file'))


def options(profile):
 return ['-F',profile['ssh_config'],*(['-o','PreferredAuthentications=password','-o','PasswordAuthentication=yes','-o','PubkeyAuthentication=no','-o','IdentityAgent=none','-o','NumberOfPasswordPrompts=1'] if password_auth(profile) else []),'-o','BatchMode='+('no' if password_auth(profile) else 'yes'),'-o','StrictHostKeyChecking=yes','-o','ConnectTimeout=8','-o','ServerAliveInterval=15','-o','ServerAliveCountMax=2']


def environment(profile=None):
 env=dict(os.environ)
 if profile and profile.get('auth_mode')=='bootstrap':env.pop('CNC_WORKER_PASSWORD',None)
 if profile and profile.get('password_file'):
  from worker_password import credentials
  env['CNC_WORKER_PASSWORD']=credentials(profile['password_file'])['password']
 if env.get('CNC_WORKER_PASSWORD'):
  env.update(SSH_ASKPASS=str(Path(__file__).with_name('worker_askpass.py')),SSH_ASKPASS_REQUIRE='force',DISPLAY=env.get('DISPLAY',':0'))
 return env


def remote(profile,worker,command,timeout=30):
 code,out,error=bounded_command(['ssh',*options(profile),worker['alias'],command],timeout,environment(profile))
 if code:raise RuntimeError('SSH exit '+str(code)+': '+(error.strip() or out.strip() or 'command failed')[-2000:])
 return out.strip()


def discover(ssh_config):
 ssh_config=Path(ssh_config).expanduser().resolve();aliases=[]
 for line in ssh_config.read_text().splitlines():
  parts=shlex.split(line,comments=True)
  if parts and parts[0].lower()=='host':
   aliases.extend(a for a in parts[1:] if ALIAS.fullmatch(a) and ('worker' in a.lower()))
 workers=[];seen=set()
 for alias in dict.fromkeys(aliases):
  output=subprocess.check_output(['ssh','-G','-F',str(ssh_config),alias],text=True,stderr=subprocess.DEVNULL,timeout=10)
  fields={}
  for line in output.splitlines():
   key,_,value=line.partition(' ');fields.setdefault(key,value)
  if fields.get('proxyjump','none')!='none' or fields.get('proxycommand','none')!='none':continue
  address=fields.get('hostname',alias)
  if address in seen:continue
  seen.add(address);workers.append({'alias':alias,'address':address,'username':fields.get('user','root'),'port':int(fields.get('port','22')),'identity_file':fields.get('identityfile','')})
 if not workers:raise ValueError('No direct worker hosts found. Add worker entries with public addresses to the SSH config.')
 return {'ssh_config':str(ssh_config),'workers':workers}


def profile(path):
 value=json.loads(Path(path).read_text())
 if not value.get('workers') or not Path(value['ssh_config']).is_file():raise ValueError('Worker profile is not configured')
 names=set()
 for worker in value['workers']:
  if not ALIAS.fullmatch(worker['alias']) or worker['alias'] in names:raise ValueError('Invalid or duplicate worker alias')
  names.add(worker['alias'])
 return value


def selected(profile,names):
 if not names:return profile['workers']
 wanted=set(names.split(','));result=[w for w in profile['workers'] if w['alias'] in wanted]
 if {w['alias'] for w in result}!=wanted:raise ValueError('Unknown worker in selection')
 return result


def split_file(source,count,directory):
 """Contiguous equal line ranges; joining the parts preserves original bytes."""
 source=Path(source)
 def lines():
  with source.open('rb') as stream:
   while True:
    line=stream.readline(8*1024*1024+1)
    if not line:return
    if len(line)>8*1024*1024:raise ValueError('A line exceeds 8 MiB; use copy mode for this file')
    yield line
 first=hashlib.sha256();total=0
 for line in lines():first.update(line);total+=1
 second=hashlib.sha256();parts=[];reader=iter(lines())
 for n in range(count):
  size=total//count+int(n<total%count);part=Path(directory)/('part-'+str(n));parts.append(part)
  with part.open('wb') as stream:
   for _ in range(size):
    line=next(reader,None)
    if line is None:raise ValueError('Input changed while splitting; retry with a stable file')
    second.update(line);stream.write(line)
 if next(reader,None) is not None or first.digest()!=second.digest():raise ValueError('Input changed while splitting; retry with a stable file')
 return parts


def transfer(profile,worker,source,filename,job,sha,previous=None):
 if previous and previous.get('state')=='completed':
  check='sha256sum -- '+shlex.quote('/root/'+filename)
  try:
   if remote(profile,worker,check).split()[0]==sha:return previous
  except (RuntimeError,subprocess.TimeoutExpired):pass
 code,_,error=bounded_command(['scp',*options(profile),str(source),worker['alias']+':/root/.cnc-upload-'+job+'.part'],600,environment(profile))
 if code:raise RuntimeError('SFTP exit '+str(code)+': '+(error.strip() or 'upload failed')[-2000:])
 payload={'filename':filename,'job':job,'sha256':sha}
 command='python3 -c '+shlex.quote(REMOTE_COMMIT)+' '+shlex.quote(json.dumps(payload))
 proof=json.loads(remote(profile,worker,command,timeout=600))
 if proof['path']!='/root/'+filename or proof['sha256']!=sha:raise RuntimeError('Retained worker file verification failed')
 return dict(proof,state='completed')


def distribute(profile,workers,source,split,jobs,resume=None):
 directory=Path(jobs)/(resume or uuid4().hex);directory.mkdir(parents=True,exist_ok=True,mode=0o700)
 with (directory/'lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  manifest=directory/'job.json'
  if resume:
   job=json.loads(manifest.read_text())
   if {w['alias'] for w in workers}!={w['alias'] for w in job['workers']}:raise ValueError('Resume with the same worker selection')
  else:
   source=Path(source).expanduser().resolve()
   if not source.is_file():raise ValueError('Input file does not exist')
   filename=source.name
   if split:parts=split_file(source,len(workers),directory)
   else:
    snapshot=directory/'source';shutil.copyfile(source,snapshot);parts=[snapshot]*len(workers)
   hashes={str(p):digest(p) for p in set(parts)}
   job={'id':directory.name,'filename':filename,'created_at':time.time(),'mode':'split' if split else 'copy','workers':workers,'parts':{w['alias']:{'path':str(p),'sha256':hashes[str(p)]} for w,p in zip(workers,parts)},'results':{}}
   private_json(manifest,job)
  for part in {p['path']:p for p in job['parts'].values()}.values():
   if digest(part['path'])!=part['sha256']:raise ValueError('Local retained input changed')
  def send(worker):
   part=job['parts'][worker['alias']]
   return transfer(profile,worker,part['path'],job['filename'],job['id'],part['sha256'],job['results'].get(worker['alias']))
  with concurrent.futures.ThreadPoolExecutor(max_workers=min(8,len(workers))) as pool:
   future_workers={pool.submit(send,w):w for w in workers}
   for future in concurrent.futures.as_completed(future_workers):
    worker=future_workers[future]
    try:result=future.result()
    except Exception as error:result={'state':'failed','error':('Timed out after '+str(error.timeout)+' seconds; check this worker and resume') if isinstance(error,subprocess.TimeoutExpired) else str(error) if isinstance(error,(ValueError,RuntimeError)) else type(error).__name__}
    job['results'][worker['alias']]=result;private_json(manifest,job)
    print(worker['alias']+': '+result['state']+(' — '+result['error'] if result.get('error') else ' '+result['path']))
  print('Transfer ID: '+job['id'])
  return all(r['state']=='completed' for r in job['results'].values())


def export_termius(profile,directory):
 directory=Path(directory).expanduser();directory.mkdir(parents=True,exist_ok=True)
 csv_path=directory/'cnc-workers.csv';ssh_path=directory/'cnc-workers.sshconfig'
 password=''
 if profile.get('password_file'):
  from worker_password import credentials
  password=credentials(profile['password_file'])['password']
 group='CNC Workers Password' if password else 'CNC Workers'
 csv_fd=os.open(csv_path,os.O_CREAT|os.O_TRUNC|os.O_WRONLY,0o600)
 os.fchmod(csv_fd,0o600)
 with os.fdopen(csv_fd,'w',newline='') as stream:
  writer=csv.DictWriter(stream,fieldnames=['Groups','Label','Tags','Hostname/IP','Protocol','Port','Username','Password']);writer.writeheader()
  for w in profile['workers']:writer.writerow({'Groups':group,'Label':w['alias'],'Tags':'','Hostname/IP':w['address'],'Protocol':'ssh','Port':w['port'],'Username':w['username'],'Password':password})
 with ssh_path.open('w') as stream:
  for w in profile['workers']:
   stream.write('Host '+w['alias']+'\n  HostName '+w['address']+'\n  User '+w['username']+'\n  Port '+str(w['port'])+'\n')
   if password:stream.write('  PreferredAuthentications password\n  PubkeyAuthentication no\n')
   elif w.get('identity_file'):stream.write('  IdentityFile '+json.dumps(w['identity_file'])+'\n')
   stream.write('\n')
 securecrt_path=directory/'cnc-workers-securecrt.csv'
 with securecrt_path.open('w',newline='') as stream:
  writer=csv.DictWriter(stream,fieldnames=['session_name','hostname','protocol','port','username','folder','emulation']);writer.writeheader()
  for w in profile['workers']:writer.writerow(dict(session_name=w['alias'],hostname=w['address'],protocol='SSH2',port=w['port'],username=w['username'],folder='CNC Workers',emulation='xterm'))
 for p in (csv_path,ssh_path,securecrt_path):p.chmod(0o600)
 if directory==Path.home()/'Downloads/CNC Workers' and (Path.home()/'Desktop').is_dir():
  desktop=Path.home()/'Desktop/termius_import.csv'
  if desktop.is_symlink():raise ValueError('Refusing to replace a symlink Desktop CSV')
  fd,temporary=tempfile.mkstemp(prefix='.termius-',dir=desktop.parent)
  try:
   with os.fdopen(fd,'wb') as output,csv_path.open('rb') as source:shutil.copyfileobj(source,output);output.flush();os.fsync(output.fileno())
   os.replace(temporary,desktop)
  finally:Path(temporary).unlink(missing_ok=True)
 print(str(csv_path));print(str(ssh_path));print(str(securecrt_path))


def main(argv=None):
 parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--profile',type=Path,default=SUPPORT/'workers.json')
 commands=parser.add_subparsers(dest='action',required=True)
 init=commands.add_parser('discover');init.add_argument('--ssh-config',default=str(Path.home()/'.ssh/config'))
 for name in ('list','status','send','resume','exec'):
  sub=commands.add_parser(name);sub.add_argument('--workers',help='Comma-separated worker aliases; default all')
  if name=='send':sub.add_argument('file');sub.add_argument('--split',action='store_true')
  if name=='resume':sub.add_argument('job')
  if name=='exec':sub.add_argument('command');sub.add_argument('--timeout',type=int,default=300)
 export=commands.add_parser('termius');export.add_argument('--output',type=Path,default=Path.home()/'Downloads/CNC Workers')
 args=parser.parse_args(argv)
 if args.action=='discover':
  value=discover(args.ssh_config);private_json(args.profile,value);print('Configured '+str(len(value['workers']))+' workers; no controller.');return 0
 value=profile(args.profile)
 if args.action=='termius':export_termius(value,args.output);return 0
 workers=selected(value,args.workers)
 if args.action=='list':
  for w in workers:print(w['alias']+'  '+w['username']+'@'+w['address']+':'+str(w['port']))
  return 0
 if args.action in ('send','resume'):
  if args.action=='resume' and not re.fullmatch('[a-f0-9]{32}',args.job):raise ValueError('Invalid transfer ID')
  return 0 if distribute(value,workers,getattr(args,'file',None),getattr(args,'split',False),args.profile.parent/'transfers',getattr(args,'job',None)) else 1
 if args.action=='exec' and not args.command.strip():raise ValueError('Command is empty')
 command=args.command if args.action=='exec' else "printf 'SSH ready\\n'; hostname"
 def execute(worker):
  try:return worker['alias'],0,remote(value,worker,command,getattr(args,'timeout',30))
  except Exception as error:return worker['alias'],1,str(error)
 with concurrent.futures.ThreadPoolExecutor(max_workers=min(8,len(workers))) as pool:results=list(pool.map(execute,workers))
 for name,code,output in results:print('['+name+'] '+('OK' if code==0 else 'FAILED')+'\n'+output)
 return int(any(code for _,code,_ in results))

if __name__=='__main__':
 try:raise SystemExit(main())
 except (ValueError,RuntimeError,OSError,subprocess.SubprocessError) as error:print('CNC Workers: '+str(error),file=sys.stderr);raise SystemExit(1)
