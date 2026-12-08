"""Install an immutable Internet Map release on an existing Linux controller."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request

ROOT=Path('/opt/internet-map')


def run(args,**kwargs):
    print('Step: '+str(args[0]),flush=True)
    return subprocess.run([str(a) for a in args],check=True,**kwargs)


def fetch(url,path,expected=None):
    checksum=hashlib.sha256();size=0
    with urllib.request.urlopen(url,timeout=60) as source,path.open('wb') as out:
        while True:
            block=source.read(1<<20)
            if not block:break
            size+=len(block)
            if size>512<<20:raise RuntimeError('Runtime download exceeds limit')
            checksum.update(block);out.write(block)
    if expected and checksum.hexdigest()!=expected:raise RuntimeError('Runtime checksum mismatch')


def unpack(archive,destination):
    with tarfile.open(archive) as package:
        for member in package.getmembers():
            p=Path(member.name)
            if p.is_absolute() or '..' in p.parts or member.isdev():raise RuntimeError('Unsafe archive member')
        package.extractall(destination,filter='data')


def runtimes():
    cache=ROOT/'runtime-downloads';cache.mkdir(exist_ok=True)
    if not (ROOT/'go-runtime/go/bin/go').exists():
        with urllib.request.urlopen('https://go.dev/dl/?mode=json',timeout=30) as response:versions=json.load(response)
        release=next(r for r in versions if r.get('stable'))
        entry=next(f for f in release['files'] if f['os']=='linux' and f['arch']=='amd64' and f['kind']=='archive')
        path=cache/entry['filename'];fetch('https://go.dev/dl/'+entry['filename'],path,entry['sha256'])
        (ROOT/'go-runtime').mkdir(exist_ok=True);unpack(path,ROOT/'go-runtime')
    if not (ROOT/'runtime/bin/node').exists():
        with urllib.request.urlopen('https://nodejs.org/dist/index.json',timeout=30) as response:versions=json.load(response)
        release=next(r for r in versions if r['version'].startswith('v22.') and r.get('lts'))
        name='node-'+release['version']+'-linux-x64';filename=name+'.tar.xz'
        with urllib.request.urlopen('https://nodejs.org/dist/'+release['version']+'/SHASUMS256.txt',timeout=30) as response:
            sums=dict((line.split()[1],line.split()[0]) for line in response.read().decode().splitlines())
        path=cache/filename;fetch('https://nodejs.org/dist/'+release['version']+'/'+filename,path,sums[filename])
        with tempfile.TemporaryDirectory(dir=ROOT) as temp:
            unpack(path,Path(temp));os.replace(Path(temp)/name,ROOT/'runtime')


def snapshot_cnc():
    return {unit:subprocess.check_output(['systemctl','show',unit,'-p','ActiveState','-p','MainPID','-p','NRestarts'],text=True) for unit in ['cnc-server','cnc-processor','cnc-ui']}


def ensure_cnc_api(stage):
    interfaces=json.loads(subprocess.check_output(['ip','-j','-4','addr','show'],text=True))
    import ipaddress
    ips=[a['local'] for interface in interfaces for a in interface.get('addr_info',[]) if a.get('family')=='inet' and ipaddress.ip_address(a['local']).is_private and not ipaddress.ip_address(a['local']).is_loopback]
    ips.sort(key=lambda value:(not value.startswith('10.'),value))
    if not ips:raise RuntimeError('No private CNC API address')
    origin='http://'+ips[0]+':8080'
    def get(path):
        with urllib.request.urlopen(origin+'/api/'+path,timeout=5) as response:return json.load(response)
    try:
        if get('jobs/targeted-capabilities').get('version',0)>=2:return False
    except Exception:pass
    source=stage/'cnc-source/cnc-api'
    if not (source/'rest_targeted.go').exists():raise RuntimeError('CNC REST extension source missing')
    env=dict(os.environ,CGO_ENABLED='0',GOMAXPROCS='2',GOPATH=str(ROOT/'build-cache/go'),GOCACHE=str(ROOT/'build-cache/cache'))
    go=ROOT/'go-runtime/go/bin/go'
    run([go,'test','-p','2','-run','^TestRESTTargeted','-count=1','.'],cwd=source,env=env)
    run([go,'build','-p','2','-o',stage/'cnc-server-rest','./cmd/server'],cwd=source,env=env)
    deadline=time.monotonic()+600
    while get('jobs?active=1'):
        if time.monotonic()>deadline:raise RuntimeError('CNC work is still active; API upgrade deferred to preserve running tasks')
        print('Waiting for active CNC jobs before API restart',flush=True);time.sleep(5)
    target=Path('/opt/cnc/cnc-server');backup=target.with_name('cnc-server.before-internet-map-'+str(time.time_ns()))
    shutil.copy2(target,backup)
    temp=target.with_suffix('.internet-map-new');shutil.copy2(stage/'cnc-server-rest',temp);temp.chmod(0o755);os.replace(temp,target)
    try:
        run(['systemctl','restart','cnc-server'])
        deadline=time.monotonic()+40
        while True:
            try:
                if get('jobs/targeted-capabilities').get('version',0)>=2:break
            except Exception:pass
            if time.monotonic()>deadline:raise RuntimeError('CNC targeted API did not become healthy')
            time.sleep(.5)
    except BaseException:
        shutil.copy2(backup,temp);os.replace(temp,target);run(['systemctl','restart','cnc-server']);raise
    return True


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--standalone',action='store_true',help='Install without CNC integration; use local agents')
    parser.add_argument('--archive',type=Path,required=True);parser.add_argument('--sha256',required=True)
    args=parser.parse_args()
    if os.geteuid()!=0:raise RuntimeError('Run controller installation as root')
    with args.archive.open('rb') as source:
        if hashlib.file_digest(source,'sha256').hexdigest()!=args.sha256:raise RuntimeError('Release archive checksum mismatch')
    before={} if args.standalone else snapshot_cnc();ROOT.mkdir(parents=True,exist_ok=True)
    missing=[]
    for package in ['python3-venv','postgresql','ca-certificates']:
        result=subprocess.run(['dpkg-query','-W','-f=${Status}',package],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True)
        if result.returncode or 'install ok installed' not in result.stdout:missing.append(package)
    if missing:
        env=dict(os.environ,DEBIAN_FRONTEND='noninteractive',NEEDRESTART_MODE='l')
        run(['apt-get','update'],env=env);run(['apt-get','install','-y','--no-upgrade',*missing],env=env)
    releases=ROOT/'releases';releases.mkdir(exist_ok=True)
    stage=releases/args.sha256[:20];stage.mkdir(exist_ok=True)
    if not (stage/'READY').exists():
        unpack(args.archive,stage)
        for path in stage.rglob('*'):
            if not path.is_symlink():path.chmod(0o755 if path.is_dir() else 0o644)
        runtimes()
        venv=ROOT/'venv'
        if not (venv/'bin/python').exists():run(['python3','-m','venv',venv])
        run([venv/'bin/pip','install','aiohttp>=3.10,<4','psycopg[binary,pool]>=3.2,<4','boto3>=1.35,<2','cryptography>=44,<50','duckdb>=1.2,<2'])
        env=dict(os.environ,CGO_ENABLED='0',GOMAXPROCS='2',GOPATH=str(ROOT/'build-cache/go'),GOCACHE=str(ROOT/'build-cache/cache'))
        run([ROOT/'go-runtime/go/bin/go','test','-p','2','./...'],cwd=stage/'get_engine',env=env)
        run([ROOT/'go-runtime/go/bin/go','build','-p','2','-mod=readonly','-ldflags=-s -w','-o',stage/'get-agent','.'],cwd=stage/'get_engine',env=env)
        env=dict(os.environ,PATH=str(ROOT/'runtime/bin')+':/usr/bin:/bin',NEXT_TELEMETRY_DISABLED='1')
        run([ROOT/'runtime/bin/npm','ci','--ignore-scripts'],cwd=stage/'web',env=env)
        run([ROOT/'runtime/bin/npm','run','build'],cwd=stage/'web',env=env)
        (stage/'READY').write_text(args.sha256+'\n')
    cnc_api_updated=False if args.standalone else ensure_cnc_api(stage)
    after_api={} if args.standalone else snapshot_cnc()
    if any(before.get(u)!=after_api.get(u) for u in ('cnc-processor','cnc-ui')):raise RuntimeError('CNC processor/UI changed during API upgrade')
    before=after_api
    services=['internet-map-get-control','internet-map-get-ui','internet-map-deploy']
    old={};switched=[]
    try:
        for unit in services:subprocess.run(['systemctl','stop',unit],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        for name in ['get_control','get_engine','infra','web','s3_datasets.py']:
            target=ROOT/name
            if target.is_symlink():old[name]=os.readlink(target)
            elif target.exists():
                backup=releases/('legacy-'+str(time.time_ns())+'-'+name);os.replace(target,backup);old[name]=str(backup)
            temp=ROOT/('.switch-'+name);temp.unlink(missing_ok=True);temp.symlink_to(stage/name);os.replace(temp,target);switched.append(name)
        run(['python3',ROOT/'infra/prepare-get-controller.py'])
        user=__import__('pwd').getpwnam('internet-map')
        cache=stage/'web/.next/cache';cache.mkdir(exist_ok=True)
        for path in [cache,*cache.rglob('*')]:os.chown(path,user.pw_uid,user.pw_gid)
        for folder in ['bin','get-datasets']:(ROOT/folder).mkdir(exist_ok=True)
        shutil.copy2(stage/'get-agent',ROOT/'bin/get-agent');(ROOT/'bin/get-agent').chmod(0o755)
        shutil.copy2(stage/'infra/internet-map-deploy.service','/etc/systemd/system/internet-map-deploy.service')
        existing=subprocess.check_output(['runuser','-u','postgres','--','psql','-Atqc',"SELECT 1 FROM pg_database WHERE datname='get_wp_validation'"],text=True).strip()
        if not existing:run(['runuser','-u','postgres','--','createdb','--owner=internet-map','get_wp_validation'])
        test_env=dict(os.environ,PYTHONPATH=str(ROOT),GET_TEST_DSN='dbname=get_wp_validation user=internet-map host=/var/run/postgresql')
        run(['runuser','-u','internet-map','--preserve-environment','--',ROOT/'venv/bin/python','-m','unittest','discover','-s',stage/'tests','-p','test_get_v2.py','-q'],cwd=ROOT,env=test_env)
        run(['runuser','-u','internet-map','--preserve-environment','--',ROOT/'venv/bin/python','-m','unittest','discover','-s',stage/'tests','-p','test_cnc_deploy.py','-q'],cwd=ROOT,env=test_env)
        run(['runuser','-u','internet-map','--preserve-environment','--',ROOT/'venv/bin/python','-m','unittest','discover','-s',stage/'tests','-p','test_crtsh.py','-q'],cwd=ROOT,env=test_env)
        run(['runuser','-u','internet-map','--preserve-environment','--',ROOT/'venv/bin/python','-m','unittest','discover','-s',stage/'tests','-p','test_ctbulk.py','-q'],cwd=ROOT,env=test_env)
        for pattern in ['test_s3_datasets.py','test_s3_source.py','test_blocks.py','test_snapshots.py','test_plugins.py','test_plugin_search.py','test_campaign.py','test_collection.py','test_wordpress_live.py','test_commoncrawl_manifest.py','test_wordpress_backup.py','test_schema_revision.py']:
            run(['runuser','-u','internet-map','--preserve-environment','--',ROOT/'venv/bin/python','-m','unittest','discover','-s',stage/'tests','-p',pattern,'-q'],cwd=ROOT,env=test_env)
        run(['systemctl','daemon-reload'])
        run(['systemctl','enable','--now','internet-map-get-control','internet-map-get-ui'])
        for unit in ['internet-map-wordpress-backup.service','internet-map-wordpress-backup.timer']:
            shutil.copy2(ROOT/'infra'/unit,Path('/etc/systemd/system')/unit)
        run(['systemctl','daemon-reload'])
        run(['systemctl','enable','--now','internet-map-wordpress-backup.timer'])
        if args.standalone:run(['python3',ROOT/'infra/setup-local-agent.py'])
        if Path('/etc/internet-map/deploy-fleet.json').exists():run(['systemctl','start','internet-map-deploy'])
        # Export remains opt-in until its output directory has been reviewed.
        if not args.standalone and before!=snapshot_cnc():raise RuntimeError('CNC service baseline changed during install')
        receipt={'release':args.sha256,'controller_installed':True,'cnc_baseline_preserved':True,'cnc_api_updated':cnc_api_updated,'artifact':str(ROOT/'bin/get-agent'),'installed_at':time.time()}
        (stage/'receipt.json').write_text(json.dumps(receipt,indent=2));print(json.dumps(receipt),flush=True)
    except BaseException:
        for name in reversed(switched):
            path=ROOT/name;path.unlink(missing_ok=True)
            if name in old:path.symlink_to(old[name])
        if old:
            subprocess.run(['systemctl','start','internet-map-get-control','internet-map-get-ui'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        raise


if __name__=='__main__':main()
