"""Durable GET-only deployment API operations, controller runner and forced receiver."""
import concurrent.futures
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from uuid import UUID,uuid4

MAX_ARTIFACT = 32 << 20
SHA = re.compile(r'^[0-9a-f]{64}$')
STATE_ROOT = Path('/var/lib/internet-map-deploy')
ARTIFACT_ROOT = Path('/var/lib/internet-map/datasets/artifacts')
FLEET_PATH = Path('/etc/internet-map/deploy-fleet.json')


def validate_elf(header):
    if len(header) < 20 or header[:6] != b'\x7fELF\x02\x01' or header[18:20] != b'\x3e\x00':
        raise ValueError('Expected a Linux amd64 ELF agent')


def register_artifact(db, digest, size):
    if not SHA.fullmatch(digest) or not 20 <= size <= MAX_ARTIFACT:
        raise ValueError('Invalid artifact')
    db.execute('INSERT INTO get_artifacts(sha256,size_bytes) VALUES (%s,%s) ON CONFLICT DO NOTHING', (digest,size))
    return dict(sha256=digest,size_bytes=size)


def queue(db, digest, workers, parallelism=2,request_id=None):
    if not isinstance(digest,str) or not SHA.fullmatch(digest):raise ValueError('Invalid artifact SHA256')
    if not isinstance(workers,list) or not workers or len(workers)>64 or any(not isinstance(w,str) for w in workers):
        raise ValueError('Select 1..64 configured workers')
    workers=sorted(set(workers))
    if type(parallelism) is not int or not 1<=parallelism<=2:raise ValueError('Parallelism must be 1 or 2')
    ident=UUID(str(request_id)) if request_id is not None else uuid4()
    with db.transaction():
        if request_id is not None:
            db.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('map-deployment:'+str(ident),))
            prior=db.execute('SELECT artifact_sha256,parallelism,state FROM get_deployments WHERE id=%s',(ident,)).fetchone()
            if prior:
                if isinstance(prior,dict):prior=tuple(prior[k] for k in ('artifact_sha256','parallelism','state'))
                previous=[r['worker_id'] if isinstance(r,dict) else r[0] for r in db.execute('SELECT worker_id FROM get_deployment_targets WHERE deployment_id=%s ORDER BY worker_id',(ident,)).fetchall()]
                if prior[0]!=digest or prior[1]!=parallelism or previous!=workers:raise ValueError('Deployment request ID reused with different parameters')
                return dict(id=str(ident),state=prior[2],artifact_sha256=digest,worker_ids=workers)
        if not db.execute('SELECT 1 FROM get_artifacts WHERE sha256=%s',(digest,)).fetchone():raise ValueError('Unknown artifact')
        found=db.execute('''SELECT w.id FROM get_workers w JOIN get_deploy_hosts h ON h.worker_id=w.id
            WHERE w.id=ANY(%s) AND NOT w.revoked AND h.enabled ORDER BY w.id FOR UPDATE OF w''',(workers,)).fetchall()
        if len(found)!=len(workers):raise ValueError('Unknown, revoked or unconfigured worker')
        busy=db.execute('''SELECT 1 FROM get_deployment_targets t JOIN get_deployments d ON d.id=t.deployment_id
            WHERE t.worker_id=ANY(%s) AND d.state IN ('queued','running') LIMIT 1''',(workers,)).fetchone()
        if busy:raise ValueError('A selected worker already has an active deployment')
        db.execute('INSERT INTO get_deployments(id,artifact_sha256,parallelism,state) VALUES (%s,%s,%s,\'queued\')',(ident,digest,parallelism))
        with db.cursor() as cursor:cursor.executemany('INSERT INTO get_deployment_targets(deployment_id,worker_id,state) VALUES (%s,%s,\'pending\')',[(ident,w) for w in workers])
    return dict(id=str(ident),state='queued',artifact_sha256=digest,worker_ids=workers)


def service_state(unit):
    raw=subprocess.check_output(['systemctl','show',unit,'-p','ActiveState','-p','MainPID','-p','NRestarts'],text=True)
    return dict(line.split('=',1) for line in raw.splitlines() if '=' in line)


def file_digest(path):
    with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def receiver():
    """Only this fixed entry point is available to the controller SSH key."""
    command=os.environ.get('SSH_ORIGINAL_COMMAND','')
    target=Path('/opt/internet-map/bin/get-agent')
    receipt_path=Path('/var/lib/internet-map-get/deployment.json')
    if command=='status':
        return dict(sha256=file_digest(target) if target.exists() else None,agent=service_state('internet-map-get-agent'),cnc=service_state('cnc-worker'))
    if command!='install':raise ValueError('Only status/install are allowed')
    header=sys.stdin.buffer.readline(1025)
    if len(header)>1024 or not header.endswith(b'\n'):raise ValueError('Invalid deployment header')
    request=json.loads(header)
    digest=request.get('sha256');size=request.get('size_bytes')
    if not isinstance(digest,str) or not SHA.fullmatch(digest) or type(size) is not int or not 20<=size<=MAX_ARTIFACT:
        raise ValueError('Invalid deployment manifest')
    with Path('/run/lock/internet-map-get-deploy.lock').open('w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        before=service_state('cnc-worker')
        fd,name=tempfile.mkstemp(prefix='.get-agent-',dir=target.parent)
        try:
            checksum=hashlib.sha256();remaining=size
            with os.fdopen(fd,'wb') as output:
                first=True
                while remaining:
                    block=sys.stdin.buffer.read(min(1<<20,remaining))
                    if not block:raise ValueError('Incomplete artifact')
                    if first:validate_elf(block);first=False
                    checksum.update(block);output.write(block);remaining-=len(block)
                output.flush();os.fsync(output.fileno())
            if sys.stdin.buffer.read(1) or checksum.hexdigest()!=digest:raise ValueError('Artifact checksum/size mismatch')
            restart_marker=Path('/etc/internet-map/get-agent-restart-required')
            unchanged=not restart_marker.exists() and target.exists() and file_digest(target)==digest and service_state('internet-map-get-agent')['ActiveState']=='active'
            if not unchanged:
                if target.exists():shutil.copy2(target,target.with_name('get-agent.previous'))
                os.chmod(name,0o755);os.replace(name,target)
                subprocess.run(['systemctl','restart','internet-map-get-agent'],check=True,timeout=45,stdout=subprocess.DEVNULL)
            agent=service_state('internet-map-get-agent')
            for _ in range(3):
                time.sleep(.2)
                current=service_state('internet-map-get-agent')
                if current.get('ActiveState')!='active' or current.get('MainPID') in ('0',None) or current.get('MainPID')!=agent.get('MainPID') or current.get('NRestarts')!=agent.get('NRestarts'):
                    raise RuntimeError('GET service did not remain healthy after activation')
            after=service_state('cnc-worker')
            result=dict(sha256=file_digest(target),agent=agent,cnc_before=before,cnc_after=after,cnc_baseline_preserved=before==after,unchanged=unchanged,finished_at=time.time())
            if result['sha256']!=digest or agent['ActiveState']!='active' or before!=after:raise RuntimeError('Deployment verification failed')
            temp=receipt_path.with_suffix('.partial');temp.write_text(json.dumps(result));temp.chmod(0o600);os.replace(temp,receipt_path)
            restart_marker.unlink(missing_ok=True)
            return result
        finally:Path(name).unlink(missing_ok=True)


def peer_connection():
    import psycopg
    from psycopg.rows import dict_row
    user=pwd.getpwnam('internet-map');os.setegid(user.pw_gid);os.seteuid(user.pw_uid)
    try:return psycopg.connect('dbname=internet_map_get user=internet-map host=/var/run/postgresql',autocommit=True,row_factory=dict_row)
    finally:os.seteuid(0);os.setegid(0)


def freeze_artifact(digest):
    if not SHA.fullmatch(digest):raise ValueError('Invalid artifact identifier')
    destination=STATE_ROOT/'artifacts'/(digest+'.elf');destination.parent.mkdir(parents=True,exist_ok=True)
    if destination.exists():
        if file_digest(destination)!=digest:raise ValueError('Frozen artifact corrupted')
        return destination
    source=ARTIFACT_ROOT/(digest+'.elf')
    fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW)
    name=None
    try:
        info=os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 20<=info.st_size<=MAX_ARTIFACT:raise ValueError('Invalid artifact size')
        with os.fdopen(fd,'rb') as stream:
            fd=-1;validate_elf(stream.read(20));stream.seek(0)
            out,name=tempfile.mkstemp(prefix='.artifact-',dir=destination.parent)
            with os.fdopen(out,'wb') as output:
                remaining=info.st_size
                while remaining:
                    block=stream.read(min(1<<20,remaining))
                    if not block:raise ValueError('Artifact shrank during snapshot')
                    output.write(block);remaining-=len(block)
                if stream.read(1):raise ValueError('Artifact grew during snapshot')
                output.flush();os.fsync(output.fileno())
        if file_digest(name)!=digest:raise ValueError('Artifact changed or checksum mismatch')
        os.chmod(name,0o600);os.replace(name,destination)
        return destination
    finally:
        if fd>=0:os.close(fd)
        if name:Path(name).unlink(missing_ok=True)


def send(worker, host, artifact, digest):
    if host.get('transport')=='cnc':
        from .cnc_deploy import send as send_cnc
        return send_cnc(worker,host,artifact,digest)
    # Caller-supplied API fields never become a hostname, path, option or command.
    import ipaddress
    ip=ipaddress.ip_address(host['private_ip'])
    if not ip.is_private or ip.is_loopback:raise ValueError('Expected a fleet private address')
    args=['ssh','-F','/dev/null','-i',str(STATE_ROOT/'id_ed25519'),'-o','IdentitiesOnly=yes','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes','-o','UserKnownHostsFile='+str(STATE_ROOT/'known_hosts'),'-o','ConnectTimeout=5','-o','ServerAliveInterval=10','-o','ServerAliveCountMax=2','root@'+str(ip),'install']
    with tempfile.TemporaryFile() as payload:
        payload.write(json.dumps(dict(sha256=digest,size_bytes=artifact.stat().st_size)).encode()+b'\n')
        with artifact.open('rb') as source:shutil.copyfileobj(source,payload,1<<20)
        payload.seek(0)
        result=subprocess.run(args,stdin=payload,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=90)
    if result.returncode:raise RuntimeError('Private SSH receiver failed: '+result.stderr.decode(errors='replace')[-400:])
    report=json.loads(result.stdout)
    if report.get('sha256')!=digest or not report.get('cnc_baseline_preserved') or report.get('agent',{}).get('ActiveState')!='active':
        raise RuntimeError('Invalid receiver verification')
    return report


def run_job(db,job,fleet):
    from .cnc_deploy import DeploymentPending
    ident=job['id'];digest=job['artifact_sha256']
    try:
        artifact=freeze_artifact(digest)
        targets=db.execute('SELECT worker_id,report FROM get_deployment_targets WHERE deployment_id=%s AND state IN (\'pending\',\'running\') ORDER BY worker_id',(ident,)).fetchall()
        if any(t['worker_id'] not in fleet for t in targets):raise ValueError('Worker is absent from the root-owned fleet allowlist')
        in_flight=[t for t in targets if (t.get('report') or {}).get('artifact_sha256')]
        unsubmitted=[t for t in targets if not (t.get('report') or {}).get('artifact_sha256')]
        targets=in_flight+unsubmitted[:max(0,job['parallelism']-len(in_flight))]
        db.execute('UPDATE get_deployments SET state=\'running\',updated_at=now() WHERE id=%s',(ident,))
        with concurrent.futures.ThreadPoolExecutor(max_workers=job['parallelism']) as pool:
            futures={}
            for target in targets:
                worker=target['worker_id']
                db.execute('UPDATE get_deployment_targets SET state=\'running\',updated_at=now(),error=NULL WHERE deployment_id=%s AND worker_id=%s',(ident,worker))
                host=dict(fleet[worker])
                if (target.get('report') or {}).get('artifact_sha256'):host['pending_deployment']=target['report']
                futures[pool.submit(send,worker,host,artifact,digest)]=worker
            for future in concurrent.futures.as_completed(futures):
                worker=futures[future]
                try:
                    report=future.result()
                    if report.get('transport')=='cnc-rest':
                        token=json.loads((STATE_ROOT/'tokens'/(worker+'.json')).read_text())['token']
                        db.execute('UPDATE get_workers SET token_hash=%s WHERE id=%s',(hashlib.sha256(token.encode()).hexdigest(),worker))
                    db.execute('UPDATE get_deployment_targets SET state=\'completed\',report=%s::jsonb,error=NULL,updated_at=now() WHERE deployment_id=%s AND worker_id=%s',(json.dumps(report),ident,worker))
                except DeploymentPending as pending:
                    db.execute('UPDATE get_deployment_targets SET state=\'pending\',report=%s::jsonb,error=NULL,updated_at=now() WHERE deployment_id=%s AND worker_id=%s',(json.dumps(pending.report),ident,worker))
                except Exception as error:
                    db.execute('UPDATE get_deployment_targets SET state=\'failed\',error=%s,updated_at=now() WHERE deployment_id=%s AND worker_id=%s',(str(error)[:600],ident,worker))
                print(json.dumps(dict(deployment=str(ident),worker=worker)),flush=True)
        counts=db.execute("SELECT count(*) FILTER(WHERE state='failed') AS failed,count(*) FILTER(WHERE state IN ('pending','running')) AS pending FROM get_deployment_targets WHERE deployment_id=%s",(ident,)).fetchone()
        state='running' if counts['pending'] else 'failed' if counts['failed'] else 'completed'
        db.execute('UPDATE get_deployments SET state=%s,updated_at=now() WHERE id=%s',(state,ident))
    except Exception as error:
        db.execute('UPDATE get_deployments SET state=\'failed\',error=%s,updated_at=now() WHERE id=%s',(str(error)[:600],ident))


def runner(once=False):
    fleet=json.loads(FLEET_PATH.read_text())['workers']
    STATE_ROOT.mkdir(parents=True,exist_ok=True)
    with peer_connection() as db:
        if not db.execute("SELECT pg_try_advisory_lock(hashtext('get-deploy-runner')) AS held").fetchone()['held']:raise RuntimeError('Deployment runner already active')
        with db.transaction():
            db.execute('UPDATE get_deploy_hosts SET enabled=false')
            for worker,host in fleet.items():db.execute('INSERT INTO get_deploy_hosts(worker_id,private_ip,enabled) VALUES (%s,%s,true) ON CONFLICT(worker_id) DO UPDATE SET private_ip=excluded.private_ip,enabled=true',(worker,host['private_ip']))
        while True:
            from .acquisition import tick
            try:tick(db)
            except Exception as error:print(json.dumps({'acquisition_monitor_error':type(error).__name__}),flush=True)
            job=db.execute('SELECT * FROM get_deployments WHERE state IN (\'queued\',\'running\') ORDER BY updated_at,created_at LIMIT 1').fetchone()
            if job:run_job(db,job,fleet)
            if once:return
            time.sleep(1)


if __name__=='__main__':
    if '--receiver' in sys.argv:
        try:print(json.dumps(receiver()),flush=True)
        except Exception as error:print(str(error)[:600],file=sys.stderr);sys.exit(1)
    else:runner('--once' in sys.argv)
