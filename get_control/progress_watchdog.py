"""Read progress counters and recover only the component whose work is stuck."""
import json,os,subprocess,time,urllib.request,shlex,sys,tempfile
from dataclasses import asdict
from pathlib import Path
from .progress import Monitor,Sample
from .service_health import Health,configure,statuses

ROOT=Path('/var/lib/internet-map')
LOCAL_UNITS={'dispatch':'internet-map-campaign-scheduler','admission':'internet-map-ingest','archive':'internet-map-result-archive','cleanup':'internet-map-result-cleanup','publication':'internet-map-wordpress-export'}


def cnc(path,body=None):
    address=os.environ.get('GET_PRIVATE_BIND','127.0.0.1').strip('"')
    request=urllib.request.Request('http://'+address+':8080/api/'+path,data=None if body is None else json.dumps(body).encode(),headers={'Content-Type':'application/json'})
    with urllib.request.urlopen(request,timeout=5) as response:return json.load(response)


def samples(db,root=ROOT,now=None):
    now=time.time() if now is None else now
    from .pipeline import admission_credit
    credit=admission_credit(db,root)
    pressure='backpressured_disk' if credit['reason'] in ('disk_hard','disk_soft','hot_backlog') else None
    rows=db.execute('SELECT id,resources,extract(epoch FROM heartbeat_at) FROM get_workers WHERE NOT revoked').fetchall()
    workers={r[0]:(r[1] or {},r[2]) for r in rows}
    campaign=db.execute('SELECT state FROM get_wp_campaign WHERE id=1').fetchone()
    intentional='paused' if campaign and campaign[0]=='paused' else 'waiting_capacity' if campaign and campaign[0]=='waiting_capacity' else None
    if campaign and campaign[0]=='target_reached':intentional='complete'
    try:core={w['id'] for w in cnc('workers') if w.get('status') in ('online','busy')}
    except (OSError,ValueError):core=set()
    output=[];spool=0
    for name,(metrics,heartbeat) in workers.items():
        if not name.startswith('get-'):continue
        raw=name[4:];fresh=heartbeat is not None and now-float(heartbeat)<30
        ready=fresh or raw in core
        backlog=int(metrics.get('local_queue_depth',0))+int(metrics.get('active',0))
        queued=db.execute("""SELECT 1 FROM get_runs r JOIN get_run_datasets d ON d.run_id=r.id
            WHERE r.state='running' AND NOT d.exhausted
            AND (r.policy->'worker_ids' IS NULL OR r.policy->'worker_ids' ? %s) LIMIT 1""",(name,)).fetchone()
        if queued or (not fresh and ready):backlog=max(1,backlog)
        reason=intentional or pressure
        if metrics.get('cpu_dispatch_paused'):reason=reason or 'backpressured_cpu'
        elif metrics.get('resource_pressure'):reason=reason or 'backpressured_memory'
        if not fresh:reason=intentional or pressure
        output.append(Sample('worker:'+raw,float(metrics.get('completed_total',0)),backlog,available=bool(ready),wait_reason=reason))
        spool+=int(metrics.get('spool_pending',0))
    released=db.execute("SELECT cursor FROM get_storage_progress WHERE name='continuous_dispatch'").fetchone()
    waiting=db.execute("""SELECT EXISTS(SELECT 1 FROM get_wp_campaign_batches b JOIN get_datasets d ON d.id=b.dataset_id WHERE b.prepared AND b.run_id IS NULL AND NOT b.corpus_merged AND d.state='ready')
        OR EXISTS(SELECT 1 FROM get_wp_campaign_corpora WHERE state IN ('ready','collecting') AND hosts>0)""").fetchone()[0]
    output.append(Sample('dispatch',released[0] if released else 0,int(waiting),available=any(heartbeat and now-float(heartbeat)<30 for _,heartbeat in workers.values()),wait_reason=intentional or pressure))
    admitted=db.execute('SELECT extract(epoch FROM max(second)) FROM get_admission_seconds').fetchone()[0]
    output.append(Sample('admission',float(admitted or 0),spool,wait_reason=pressure))
    for worker in range(4):
        count=db.execute('SELECT coalesce(sum(attempts),0) FROM get_pipeline_counts WHERE partition%%4=%s',(worker,)).fetchone()[0]
        backlog=db.execute("SELECT 1 FROM get_journal_rows WHERE state='ready' AND partition%%4=%s LIMIT 1",(worker,)).fetchone()
        output.append(Sample('projector:'+str(worker),int(count),int(bool(backlog))))
    verified=db.execute("SELECT extract(epoch FROM max(verified_at)) FROM get_pipeline_archives WHERE state='verified'").fetchone()[0]
    pending=db.execute('SELECT 1 FROM get_journal_rows WHERE archive_id IS NULL AND payload IS NOT NULL LIMIT 1').fetchone()
    health=statuses(root/'service-health')
    archive_wait='provider_cooldown' if health.get('archive',{}).get('state')=='retrying' else None
    output.append(Sample('archive',float(verified or 0),int(bool(pending)),wait_reason=archive_wait))
    cleaned=db.execute("SELECT coalesce(sum((detail->>'total_removed')::bigint),0) FROM get_storage_progress WHERE name LIKE 'gc_%'").fetchone()[0]
    proof=db.execute('SELECT coalesce((SELECT sum(member_count+event_count) FROM get_block_lifecycle),0)+coalesce((SELECT sum(member_count+event_count) FROM get_block_proof_scan),0)').fetchone()[0]
    closed=db.execute('SELECT extract(epoch FROM now()-min(closed_at)) FROM get_pipeline_closed_blocks WHERE compacted_at IS NULL').fetchone()[0]
    window=db.execute('SELECT hot_seconds FROM get_pipeline_config WHERE id=1').fetchone()[0]
    cleanup_wait='waiting_retention' if closed is not None and closed<window else None
    if not pressure and health.get('cleanup',{}).get('progress',{}).get('state')=='waiting_for_projection':cleanup_wait='waiting_projection'
    output.append(Sample('cleanup',int(cleaned)+int(proof),int(closed is not None or bool(pressure)),wait_reason=cleanup_wait))
    state_path=root/'wordpress-export.json'
    try:state=json.loads(state_path.read_text())
    except (OSError,ValueError):state={}
    live=db.execute('SELECT unique_hosts FROM get_wordpress_live_progress WHERE id=1').fetchone()[0]
    published=int(state.get('domains',0))
    enabled=subprocess.run(['systemctl','is-enabled','--quiet','internet-map-wordpress-export.timer'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0
    output.append(Sample('publication',published,max(0,live-published),available=enabled,wait_reason=None if enabled else 'paused'))
    return output


WORKER_RECOVERY="""import fcntl,json,time,subprocess
from pathlib import Path
root=Path('/var/lib/internet-map-recovery');root.mkdir(mode=0o700,exist_ok=True)
if root.is_symlink():raise RuntimeError('Symlink recovery state refused')
with (root/'recovery.lock').open('a') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX)
 stamp=root/'last-recovery.json'
 previous=json.loads(stamp.read_text()).get('at',0) if stamp.exists() else 0
 if time.time()-previous>=600:
  stamp.write_text(json.dumps({'at':time.time()}));stamp.chmod(0o600)
  subprocess.run(['systemctl','restart','internet-map-get-agent'],check=True,timeout=45)
print('Map agent recovery checked')
"""


def recover(stage):
    if stage.startswith('worker:'):
        raw=stage.split(':',1)[1]
        import re
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',raw):raise ValueError('Invalid worker ID')
        return cnc('jobs/targeted',{'name':'Map progress recovery '+raw,'command':'python3 -c '+shlex.quote(WORKER_RECOVERY),'worker_ids':[raw],'timeout_seconds':60})
    if stage.startswith('projector:'):
        worker=int(stage.split(':')[1])
        if worker not in range(4):raise ValueError('Unknown projector')
        unit='internet-map-projector@'+str(worker)
    else:
        if stage not in LOCAL_UNITS:raise ValueError('Unsupported recovery stage')
        unit=LOCAL_UNITS[stage]
    subprocess.run(['systemctl','start' if stage=='publication' else 'restart',unit],check=True,timeout=45)
    return {'component':unit}


def main():
    if '--emit' in sys.argv:
        import psycopg
        with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True,connect_timeout=5) as db:
            configure(db);db.execute("SET statement_timeout='5s'")
            print(json.dumps([asdict(sample) for sample in samples(db)]))
        return
    monitor=Monitor(Path('/var/lib/internet-map-recovery/progress-recovery.json'),autosave=False);health=Health('progress-monitor')
    while True:
        # Database access keeps peer authentication as the existing service
        # user; root is retained only for the allowlisted service recovery.
        result=subprocess.run(['runuser','-u','internet-map','--preserve-environment','--',sys.executable,'-m','get_control.progress_watchdog','--emit'],capture_output=True,text=True,timeout=45)
        if result.returncode:
            health.report('retrying',reason='database_probe_failed');time.sleep(10);continue
        reports=[]
        for raw in json.loads(result.stdout):
            sample=Sample(**raw)
            if sample.stage=='publication':
                try:state=json.loads((ROOT/'wordpress-export.json').read_text())
                except (OSError,ValueError):state={}
                if not Path('/opt/cnc/merged/wordpress.txt').is_file():
                    sample.backlog+=int(sample.counter);sample.counter=0
            report=monitor.observe(sample);reports.append(report)
            if report.get('recover'):
                try:recover(sample.stage)
                except Exception as error:report['recovery_error']=type(error).__name__
        # Source children own their own recovery. Publish their current
        # statuses here without issuing a second restart from this monitor.
        discovery=statuses(ROOT/'service-health').get('campaign',{}).get('progress') or {}
        if isinstance(discovery,dict):
            for name,value in discovery.items():
                if name in ('cc','ct') and isinstance(value,dict):reports.append(dict(value,stage='source-'+name))
        monitor.save()
        target=ROOT/'progress.json';fd,name=tempfile.mkstemp(prefix='.status-',dir=ROOT)
        try:
            with os.fdopen(fd,'w') as output:json.dump({'observed_at':time.time(),'stages':reports},output)
            os.chmod(name,0o644);os.replace(name,target)
        finally:Path(name).unlink(missing_ok=True)
        health.report(progress={'stages':len(reports),'blocked':sum(r['state']=='blocked' for r in reports)})
        time.sleep(10)

if __name__=='__main__':main()
