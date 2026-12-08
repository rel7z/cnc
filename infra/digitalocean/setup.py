#!/usr/bin/env python3
"""Resumable DigitalOcean first deployment, verification and CNC Manager handoff.

Uses only core CNC source and generic release artifacts. Never accesses private
processor tools and never deletes or replaces an existing cloud deployment.
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'infra'))
import cnc_manager as manager


def write_private(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise RuntimeError('Refusing a symlink state file')
    temporary = path.with_name(path.name + '.next')
    if temporary.is_symlink():
        raise RuntimeError('Refusing a symlink temporary file')
    with temporary.open('w') as output:
        temporary.chmod(0o600)
        json.dump(value, output, indent=2)
    temporary.replace(path)


class Setup:
    def __init__(self, state, workers, region, manager_config):
        self.state = Path(state).resolve()
        self.workers = workers
        self.region = region
        self.manager_config = Path(manager_config).expanduser().resolve()
        self.release = Path(os.environ.get('CNC_DO_RELEASE_DIR', ROOT / '.digitalocean/release')).resolve()
        self.env = dict(os.environ, CNC_DO_STATE_DIR=str(self.state), CNC_DO_RELEASE_DIR=str(self.release))
        existing = self.state / 'state.json'
        self.cluster = json.loads(existing.read_text())['cluster'] if existing.exists() else 'cnc-' + self.state.name
        self.env['CNC_DO_CLUSTER'] = self.cluster
        self.ssh_config = self.state / 'ssh_config'

    def run(self, command):
        subprocess.run([str(p) for p in command], cwd=ROOT, env=self.env, check=True)

    def ssh(self, host, command, *, source=None, timeout=900):
        result = subprocess.run(['ssh', '-F', str(self.ssh_config), host, command], input=source,
                                text=True, capture_output=True, timeout=timeout)
        if result.returncode:
            log = self.state / (host + '-error.log')
            log.write_text(result.stderr); log.chmod(0o600)
            raise RuntimeError(host + ': command failed; inspect private log ' + str(log))
        return result.stdout

    def copy(self, host, *paths, destination='/opt/cnc-deploy/'):
        self.run(['scp', '-q', '-F', self.ssh_config, *paths, host + ':' + destination])

    def ready(self, host):
        for attempt in range(60):
            try:
                self.ssh(host, 'true', timeout=20)
                self.ssh(host, 'cloud-init status --wait >/dev/null; install -d -m 700 /opt/cnc-deploy', timeout=600)
                return
            except (RuntimeError, subprocess.TimeoutExpired):
                if attempt == 59:
                    raise RuntimeError(host + ': SSH/bootstrap unavailable; rerun to resume')
                time.sleep(3)

    def installed(self, host, role):
        code = '''import hashlib,json,subprocess
from pathlib import Path
unit=UNIT
p=Path('/opt/cnc')/unit
if p.exists():
 pid=subprocess.check_output(['systemctl','show',unit,'-p','MainPID','--value'],text=True).strip()
 try:digest=hashlib.sha256(Path('/proc',pid,'exe').read_bytes()).hexdigest()
 except OSError:digest='not-running'
 print(digest)
'''
        binary = 'cnc-server' if role == 'controller' else 'cnc-worker'
        actual = self.ssh(host, 'python3 -', source='UNIT=' + repr(binary) + '\n' + code).strip()
        if not actual:
            return False
        expected = self.manifest['sha256']['bin/' + binary]
        if actual != expected:
            raise RuntimeError(host + ': existing core differs or is stopped; use the drain/update workflow, not initial installation')
        return True

    def install_controller(self):
        host = self.nodes['controller']['name']
        self.ready(host)
        if self.installed(host, 'controller'):
            print('Controller already installed; resuming verification', flush=True)
            return
        self.copy(host, self.release/'artifacts.tar.gz', self.release/'manifest.json', self.state/'deploy-config.json',
                  ROOT/'infra/digitalocean/install-controller.py', ROOT/'infra/digitalocean/runtime.py')
        print(self.ssh(host, 'python3 /opt/cnc-deploy/install-controller.py', timeout=1800), flush=True)

    def install_worker(self, role):
        node = self.nodes[role]; host = node['name']
        self.ready(host)
        if self.installed(host, role):
            print(host + ' already installed', flush=True)
            return
        config = dict(name=host, controller_private_ip=self.nodes['controller']['private_ip'],
                      public_ip=node['public_ip'], worker_sha256=self.manifest['sha256']['bin/cnc-worker'])
        path = self.state / (role + '-config.json'); write_private(path, config)
        self.copy(host, ROOT/'infra/digitalocean/install-worker.py', ROOT/'infra/digitalocean/runtime.py',
                  ROOT/'infra/worker_login_policy.py', ROOT/'cnc-api/worker_tools_manifest.py')
        self.copy(host, path, destination='/opt/cnc-deploy/worker-config.json')
        print(self.ssh(host, 'python3 /opt/cnc-deploy/install-worker.py'), flush=True)
        path.unlink(missing_ok=True)

    def durable_proof(self):
        source = r'''
import json,urllib.request,time
from pathlib import Path
c=json.loads(Path('/opt/cnc/config.json').read_text());base='http://'+c['http_addr']
def req(path,data=None):
 r=urllib.request.Request(base+path,data=None if data is None else json.dumps(data).encode(),headers={'Content-Type':'application/json'})
 with urllib.request.urlopen(r,timeout=15) as f:return json.load(f)
p=Path('/opt/cnc-deploy/cnc-setup-proof.txt');p.write_text(''.join('setup-fixture-%d\n'%i for i in range(COUNT)))
marker=Path('/opt/cnc-deploy/durable-setup-job.json')
if marker.exists():job=json.loads(marker.read_text())['job_id']
else:
 d=req('/api/jobs',dict(name='Setup input persistence verification',mode='spread',input_file=str(p),workers=COUNT,command='sha256sum {input}',timeout_seconds=15));marker.write_text(json.dumps(d));job=d['job_id']
for _ in range(60):
 state=req('/api/jobs/'+job)
 if state['status'] in ['completed','failed','cancelled']:break
 time.sleep(1)
assert state['status']=='completed'
tasks=req('/api/jobs/'+job+'/tasks');assert len(tasks)==COUNT
out={t['assigned_to']:t['result']['stdout'].split()[0] for t in tasks};assert len(out)==COUNT
print(json.dumps(out))
'''
        hashes = json.loads(self.ssh(self.nodes['controller']['name'], 'python3 -', source='COUNT='+str(self.workers)+'\n'+source))
        proof = "import hashlib,json;from pathlib import Path;c=json.loads(Path('/opt/cnc/config.json').read_text());assert c['spread_workspace_root']=='/root';print(hashlib.sha256(Path('/root/cnc-setup-proof.txt').read_bytes()).hexdigest())"
        for host, expected in hashes.items():
            assert self.ssh(host, 'python3 -', source=proof).strip() == expected, host
        write_private(self.state/'durable-input-verification.json', dict(workers=list(hashes), after_task_completion=True, hashes_match=True))

    def local_ssh_handoff(self, identity):
        ssh_dir = Path.home()/'.ssh'
        ssh_dir.mkdir(mode=0o700,exist_ok=True)
        public = subprocess.check_output(['ssh-keygen','-y','-f',str(identity)],text=True).strip()
        key = ssh_dir/('cnc-deploy-'+hashlib.sha256(public.encode()).hexdigest()[:12])
        if key.is_symlink(): raise RuntimeError('Refusing a symlink SSH key destination')
        if key.exists():
            actual = subprocess.check_output(['ssh-keygen','-y','-f',str(key)],text=True).strip()
            if actual != public: raise RuntimeError('Local SSH key copy differs')
        else: shutil.copy2(identity,key)
        key.chmod(0o600)
        self.run([sys.executable, ROOT/'infra/digitalocean/export-worker-ssh.py', '--state', self.state/'state.json', '--identity', key, '--output', self.state/'termius-workers.conf'])
        config_path = ssh_dir/'config'
        if config_path.is_symlink(): raise RuntimeError('Refusing a symlink SSH config')
        original = config_path.read_text() if config_path.exists() else ''
        if not (self.state/'ssh-config-before').exists():
            (self.state/'ssh-config-before').write_text(original); (self.state/'ssh-config-before').chmod(0o600)
        # Replace only exact CNC aliases, preserving every unrelated SSH block.
        blocks=[]; current=[]
        for line in original.splitlines(keepends=True):
            if line.strip().lower().startswith('host ') and current:
                blocks.append(current);current=[]
            current.append(line)
        if current: blocks.append(current)
        names={'cnc-do-controller', *('cnc-do-worker-'+str(i) for i in range(1,9))}
        kept=[];old_addresses=set()
        for block in blocks:
            hosts=next((line.strip().split()[1:] for line in block if line.strip().lower().startswith('host ')),[])
            if len(hosts)==1 and hosts[0] in names:
                old_addresses.update(line.strip().split()[1] for line in block if line.strip().lower().startswith('hostname '))
            else:kept.extend(block)
        entries=[]
        for node in self.nodes.values():
            entries.append('Host '+node['name']+'\n  HostName '+node['public_ip']+'\n  User root\n  Port 22\n  IdentityFile "'+str(key)+'"\n  IdentitiesOnly yes\n')
        config_path.write_text(''.join(kept).rstrip()+'\n\n'+'\n'.join(entries));config_path.chmod(0o600)
        known=ssh_dir/'known_hosts'
        if known.is_symlink(): raise RuntimeError('Refusing a symlink known_hosts')
        existing=known.read_text().splitlines() if known.exists() else []
        if not (self.state/'known-hosts-before').exists():
            (self.state/'known-hosts-before').write_text('\n'.join(existing)+'\n');(self.state/'known-hosts-before').chmod(0o600)
        obsolete=old_addresses-{n['public_ip'] for n in self.nodes.values()}
        current_pins=(self.state/'known_hosts').read_text().splitlines()
        replaced_hosts={line.split()[0] for line in current_pins if line.split()}
        lines=[line for line in existing if not line.split() or line.split()[0] not in obsolete | replaced_hosts]
        for line in current_pins:
            if line not in lines:lines.append(line)
        known.write_text('\n'.join(lines)+'\n');known.chmod(0o600)
        destination=Path.home()/'Downloads/cnc-workers-auto.conf'
        if destination.is_symlink(): raise RuntimeError('Refusing a symlink SSH export')
        destination.parent.mkdir(exist_ok=True)
        shutil.copy2(self.state/'termius-workers.conf',destination);destination.chmod(0o600)
        return destination

    def verify_public_ssh(self):
        def check(node):
            result=subprocess.run(['ssh','-F',str(self.state/'termius-workers.conf'),'-o','BatchMode=yes','-o','StrictHostKeyChecking=accept-new',
                '-o','UserKnownHostsFile='+str(self.state/'known_hosts'),'-o','ConnectTimeout=10',node['name'],'hostname'],capture_output=True,text=True,timeout=20)
            if result.returncode or result.stdout.strip()!=node['name']:raise RuntimeError(node['name']+': public SSH verification failed')
            return node['name']
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            verified=list(pool.map(check,[n for role,n in self.nodes.items() if role!='controller']))
        write_private(self.state/'public-ssh-verification.json',dict(verified_workers=verified))

    def execute(self, skip_build=False):
        request = urllib.request.Request('https://api.digitalocean.com/v2/account', headers={'Authorization':'Bearer '+(self.state/'token').read_text().strip()})
        with urllib.request.urlopen(request,timeout=30) as response: account=json.load(response)['account']
        if account['status'] != 'active': raise RuntimeError('DigitalOcean account is '+account['status'])
        index_path=ROOT/'.digitalocean/account-deployments.json'
        index=json.loads(index_path.read_text()) if index_path.exists() else {}
        index[account['uuid']]=str(self.state); write_private(index_path,index)
        roles = ['controller'] + ['worker-'+str(i) for i in range(1, self.workers+1)]
        saved = self.state/'state.json'
        if saved.exists():
            recorded = set(json.loads(saved.read_text())['nodes'])
            if recorded-set(roles) or ((self.state/'release-manifest.json').exists() and recorded != set(roles)):
                raise RuntimeError('Saved deployment worker count differs; no resources changed. Use explicit scale/update instead of initial setup.')
        self.run([sys.executable, ROOT/'infra/digitalocean/provision.py', '--roles', *roles, '--region', self.region, '--apply'])
        self.nodes = json.loads((self.state/'state.json').read_text())['nodes']
        if set(self.nodes) != set(roles):
            raise RuntimeError('Saved inventory differs from selected worker count')
        old_manifest = self.state/'release-manifest.json'
        cache = self.state/'release'
        if old_manifest.exists() and (cache/'manifest.json').exists():
            self.release = cache
        else:
            if not skip_build:
                self.run([sys.executable, ROOT/'infra/digitalocean/build-release.py'])
            manifest = json.loads((self.release/'manifest.json').read_text())
            if old_manifest.exists() and json.loads(old_manifest.read_text()) != manifest:
                raise RuntimeError('Release changed since initial setup; restore that release or use explicit rollout')
            cache.mkdir(mode=0o700, exist_ok=True)
            for name in [*manifest['sha256'], 'manifest.json']:
                source = self.release/name
                target = cache/name
                target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                if source.resolve() != target.resolve(): shutil.copy2(source,target)
            self.release = cache
        self.env['CNC_DO_RELEASE_DIR'] = str(self.release)
        self.manifest = json.loads((self.release/'manifest.json').read_text())
        if old_manifest.exists() and json.loads(old_manifest.read_text()) != self.manifest:
            raise RuntimeError('Cached release differs from pinned initial release')
        for name, expected in self.manifest['sha256'].items():
            if hashlib.sha256((self.release/name).read_bytes()).hexdigest() != expected:
                raise RuntimeError('Cached release checksum mismatch: '+name)
        write_private(old_manifest, self.manifest)
        manager.new_login(self.state)
        settings_path = self.state/'deploy-config.json'
        if not settings_path.exists():
            login = json.loads((self.state/'dashboard-access.json').read_text())
            login.setdefault('session_secret', secrets.token_urlsafe(48))
            write_private(settings_path, dict(login=login, audit_secret=secrets.token_urlsafe(48), processor_token=secrets.token_urlsafe(48),
                           controller_private_ip=self.nodes['controller']['private_ip'],
                           worker_names=[n['name'] for r,n in self.nodes.items() if r!='controller']))
        self.install_controller()
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.install_worker, roles[1:]))
        self.run([sys.executable, ROOT/'infra/digitalocean/verify-nodes.py'])
        controller = self.nodes['controller']['name']
        self.copy(controller, ROOT/'infra/digitalocean/verify-controller.py')
        print(self.ssh(controller, 'CNC_DO_WORKER_COUNT='+str(self.workers)+' CNC_DO_DEFAULT_CHECK_COUNT=3 python3 /opt/cnc-deploy/verify-controller.py'), flush=True)
        self.durable_proof()
        ssh_text = self.ssh_config.read_text().replace('StrictHostKeyChecking accept-new', 'StrictHostKeyChecking yes')
        self.ssh_config.write_text(ssh_text); self.ssh_config.chmod(0o600)
        identity = Path(json.loads((self.state/'state.json').read_text())['ssh_identity_file'])
        self.run([sys.executable, ROOT/'infra/digitalocean/export-worker-ssh.py', '--state', self.state/'state.json', '--identity', identity, '--output', self.state/'termius-workers.conf'])
        self.verify_public_ssh()
        export = self.local_ssh_handoff(identity)
        previous = self.state/'manager.json'
        port = json.loads(previous.read_text())['local_port'] if previous.exists() else 8120
        if not previous.exists():
            while manager.port_busy(port): port += 1
        config = dict(provider='digitalocean', repo=str(ROOT), ssh_config=str(self.ssh_config), ssh_alias=controller, local_port=port, remote_port=3000,
                      credentials_file=str(self.state/'dashboard-access.json'), drive_oauth_auto_restore=True, drive_oauth_managed=True)
        if self.manager_config.exists():
            shutil.copy2(self.manager_config, self.state/'manager-before.json')
        write_private(self.manager_config, config); write_private(self.state/'manager.json', config)
        write_private(ROOT/'.digitalocean/active-deployment.json', dict(verified=True, connection=config))
        if sys.platform == 'darwin':
            manager.install(config, self.manager_config, no_browser=True)
        else:
            print('Run CNC Manager connect on the dashboard workstation.', flush=True)
        drive_authorized = False
        if sys.platform == 'darwin' and (manager.SUPPORT/'drive-oauth-profile.json').is_file():
            helper = manager.drive_helper()
            helper.sync_controller(self.manager_config, manager.SUPPORT/'drive-oauth-profile.json', enable=True)
            call = helper.controller_client(self.manager_config)
            drive_authorized = bool(call('/api/config/gdrive/auth-status').get('authorized')) and bool(call('/api/config/gdrive')['gdrive']['enabled'])
        result = dict(controller_ip=self.nodes['controller']['public_ip'], workers=self.workers, memory_mb_per_node=8192,
                      infrastructure_verified=True, drive_authorized=drive_authorized, requires_google_consent=not drive_authorized,
                      dashboard='http://localhost:'+str(port)+'/dashboard', ssh_config=str(export), processor_paused=True)
        write_private(self.state/'setup-result.json', result)
        print(json.dumps(result), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--workers', type=int, default=8, choices=range(1,9))
    parser.add_argument('--region', default='sgp1')
    parser.add_argument('--skip-build', action='store_true', help='Use the already verified local release')
    parser.add_argument('--manager-config', type=Path, default=manager.DEFAULT_CONFIG)
    args = parser.parse_args()
    if not (args.state/'token').is_file():
        parser.error('Private state/token is required; start deployment from CNC Manager')
    Setup(args.state,args.workers,args.region,args.manager_config).execute(args.skip_build)


if __name__ == '__main__':
    main()
