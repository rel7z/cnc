#!/usr/bin/env python3
"""Configure and verify password login without stopping worker jobs."""
import argparse, concurrent.futures, getpass, json, os, shlex, subprocess
from pathlib import Path
from worker_fleet import SUPPORT, private_json, profile, remote, options, environment, export_termius, selected

PASSWORD_FILE=SUPPORT/'worker-password.json'


def credentials(path):
    value=json.loads(Path(path).read_text())
    if value.get('username')!='root':raise ValueError('This worker fleet requires username root')
    password=value.get('password')
    if not isinstance(password,str) or not password or any(c in password for c in '\r\n\0'):raise ValueError('Password must be nonempty and cannot contain newline or NUL')
    return value


def ensure_password():
    if not PASSWORD_FILE.exists():
        value=os.environ.get('CNC_WORKER_PASSWORD') or getpass.getpass('Worker root password (saved privately; reused for future deployments): ')
        if not value or any(c in value for c in '\r\n\0'):raise ValueError('Invalid worker password')
        private_json(PASSWORD_FILE,{'username':'root','password':value})
    credentials(PASSWORD_FILE)
    return PASSWORD_FILE


INSTALL='''import json,os,subprocess,tempfile,time,shutil
from pathlib import Path
import sys
value=json.load(sys.stdin)
password=value['password']
if value.get('username')!='root' or not password or any(c in password for c in '\\r\\n\\0'):raise ValueError('Invalid credentials')
p=Path('/etc/ssh/sshd_config.d/00-00-cnc-password.conf')
p.parent.mkdir(parents=True,exist_ok=True)
if p.is_symlink():raise RuntimeError('Symlink SSH policy refused')
old=p.read_bytes() if p.exists() else None
policy='PasswordAuthentication yes\\nPermitRootLogin yes\\nAuthenticationMethods any\\nKbdInteractiveAuthentication no\\n'
if old is not None:
 backup=Path('/var/lib/cnc-access/backups')/str(time.time_ns());backup.mkdir(parents=True,mode=0o700);shutil.copy2(p,backup/p.name)
def write(data):
 fd,name=tempfile.mkstemp(prefix='.ssh-policy-',dir=p.parent)
 with os.fdopen(fd,'wb') as out:out.write(data);out.flush();os.fsync(out.fileno())
 os.chmod(name,0o600);os.replace(name,p)
try:
 write(policy.encode())
 subprocess.run(['/usr/sbin/sshd','-t'],check=True,capture_output=True)
 client=os.environ.get('SSH_CONNECTION','127.0.0.1').split()[0]
 effective=subprocess.check_output(['/usr/sbin/sshd','-T','-C','user=root,host=localhost,addr='+client],text=True)
 settings=dict(line.split(' ',1) for line in effective.splitlines() if ' ' in line)
 if settings.get('passwordauthentication')!='yes' or settings.get('permitrootlogin')!='yes' or settings.get('authenticationmethods') not in ('any','password'):raise RuntimeError('Existing SSH policy overrides password login; no reload performed')
 result=subprocess.run(['chpasswd'],input='root:'+password+'\\n',text=True,capture_output=True)
 if result.returncode:raise RuntimeError('Server rejected the password change')
 subprocess.run(['systemctl','reload','ssh'],check=True,capture_output=True)
 print(json.dumps({'configured':True,'passwordauthentication':settings['passwordauthentication'],'permitrootlogin':settings['permitrootlogin']}))
except BaseException:
 if old is None:p.unlink(missing_ok=True)
 else:write(old)
 raise
'''


def password_profile(inventory,password_file):
    return dict(inventory,password_file=str(password_file),auth_mode='password')


def apply_fleet(inventory,password_file=PASSWORD_FILE,workers=None,save=True):
    saved=credentials(password_file);workers=workers or inventory['workers']
    check_profile=password_profile(inventory,password_file)
    results={}
    def install(worker):
        access=inventory if inventory.get('password_file') else dict(inventory,auth_mode='bootstrap')
        command=['ssh',*options(access),worker['alias'],'python3 -c '+shlex.quote(INSTALL)]
        try:
            response=subprocess.run(command,input=json.dumps(saved),capture_output=True,text=True,timeout=60,env=environment(access))
            if response.returncode==255 and inventory.get('password_file'):
                access=dict(inventory,auth_mode='bootstrap');access.pop('password_file',None)
                command=['ssh',*options(access),worker['alias'],'python3 -c '+shlex.quote(INSTALL)]
                response=subprocess.run(command,input=json.dumps(saved),capture_output=True,text=True,timeout=60,env=environment(access))
            if response.returncode:return worker['alias'],{'verified':False,'error':'SSH password setup failed (exit '+str(response.returncode)+')'}
            # Explicitly prohibit every public-key method. Success proves the
            # supplied password actually works, not a fallback SSH identity.
            output=remote(check_profile,worker,"printf 'CNC_PASSWORD_OK:'; id -un",timeout=30)
            if output!='CNC_PASSWORD_OK:root':return worker['alias'],{'verified':False,'error':'Password proof did not return root identity'}
            return worker['alias'],{'verified':True,'username':'root','authentication':'password','public_key_allowed_in_test':False}
        except (OSError,ValueError,RuntimeError,subprocess.TimeoutExpired) as error:
            return worker['alias'],{'verified':False,'error':str(error) if isinstance(error,RuntimeError) else type(error).__name__}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        futures=[pool.submit(install,w) for w in workers]
        for future in concurrent.futures.as_completed(futures):
            name,result=future.result();results[name]=result
            print(name+': '+('password login verified; no key used' if result['verified'] else result['error']),flush=True)
            private_json(SUPPORT/'password-login-proof.json',results)
    if not all(r['verified'] for r in results.values()):raise RuntimeError('Password rollout incomplete; successful nodes retained and existing SSH recovery access preserved')
    if save and {w['alias'] for w in workers}=={w['alias'] for w in inventory['workers']}:
        private_json(SUPPORT/'workers.json',check_profile)
        export_termius(check_profile,Path.home()/'Downloads/CNC Workers')
    return results


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--profile',type=Path,default=SUPPORT/'workers.json');p.add_argument('--workers');p.add_argument('--password-file',type=Path,default=PASSWORD_FILE);a=p.parse_args()
    if a.password_file==PASSWORD_FILE:ensure_password()
    inventory=profile(a.profile)
    apply_fleet(inventory,a.password_file,selected(inventory,a.workers))

if __name__=='__main__':
    try:main()
    except (OSError,ValueError,RuntimeError) as error:raise SystemExit('CNC Password: '+str(error))
