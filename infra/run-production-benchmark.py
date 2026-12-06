"""Run bounded, disjoint production benchmarks on the controller, never on a laptop."""
import argparse
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import pwd
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from uuid import uuid4

TARGET=5000

class BenchmarkInterrupted(Exception):pass

def stop_reporter(signum,frame):
    raise BenchmarkInterrupted('Reporter stopped; continuous production run remains running')


def create_benchmark_run(db,name,datasets,worker_ids,ranges,follow_import):
    from get_control import store,blocks
    protocols=[r[0] for r in db.execute("SELECT coalesce(resources->>'protocol','tasks') FROM get_workers WHERE id=ANY(%s)",(worker_ids,))]
    if any(p=='dataset_blocks_v1' for p in protocols):
        if not all(p=='dataset_blocks_v1' for p in protocols):raise ValueError('Benchmark workers must use the same dispatch protocol')
        if follow_import:raise ValueError('Block benchmarks require a ready dataset snapshot')
        return blocks.create_run(db,name,datasets,worker_ids,ranges)
    return store.create_run(db,name,datasets,worker_ids,ranges,follow_import)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dataset',required=True)
    parser.add_argument('--mode',choices=['baseline','canary','matrix','quick','confirm'],required=True)
    parser.add_argument('--ceiling',type=int,default=128)
    parser.add_argument('--follow-import',action='store_true')
    parser.add_argument('--run',help='Continue tuning an existing production run')
    parser.add_argument('--warmup',type=int,default=60)
    parser.add_argument('--duration',type=int,default=120)
    parser.add_argument('--reserve',type=int,default=1000000)
    parser.add_argument('--confirm-if-target',action='store_true',help='After a successful matrix automatically run two five-minute confirmation windows')
    parser.add_argument('--expected-workers',type=int,help='Require this many registered workers; otherwise use the active fleet size')
    args=parser.parse_args()
    if args.expected_workers is not None and not 1<=args.expected_workers<=64:raise ValueError('Expected workers must be 1..64')
    signal.signal(signal.SIGTERM,stop_reporter)
    if args.mode=='confirm' and (args.warmup<60 or args.duration<300):raise ValueError('Confirmation requires 60s warmup + 300s measurement')
    if args.warmup<0 or args.duration<1 or args.reserve<1:raise ValueError('Invalid benchmark dimensions')
    if os.geteuid()==0:
        for line in Path('/etc/internet-map/control.env').read_text().splitlines():
            if '=' in line:
                key,value=line.split('=',1);os.environ[key]=value.strip('"')
        user=pwd.getpwnam('internet-map');os.setgroups([]);os.setgid(user.pw_gid);os.setuid(user.pw_uid)
    sys.path.insert(0,'/opt/internet-map')
    import psycopg
    from psycopg.rows import dict_row
    from get_control import store
    from s3_datasets import upload
    root=Path('/var/lib/internet-map/datasets/benchmarks');root.mkdir(exist_ok=True)
    reservation_path=root/('reservation-'+args.dataset+'.json')
    ident=str(uuid4());report_path=root/(ident+'.json')
    report={'id':ident,'state':'running','started_at':datetime.now(timezone.utc).isoformat(),'mode':args.mode,'dataset_id':args.dataset,'target_per_second':TARGET,'warmup_seconds':args.warmup,'measurement_seconds':args.duration,'stages':[],'continuous':args.mode in ('matrix','quick','confirm')}
    headers={'Authorization':'Bearer '+os.environ['INTERNET_MAP_V2_KEY'],'Content-Type':'application/json'}
    def api(path,body=None):
        request=urllib.request.Request('http://127.0.0.1:3510/api/v2/'+path,data=json.dumps(body).encode() if body is not None else None,headers=headers)
        for attempt in range(8):
            try:
                with urllib.request.urlopen(request,timeout=45) as response:return json.load(response)
            except urllib.error.HTTPError as error:
                if error.code<500 or attempt==7:raise
            except urllib.error.URLError:
                if attempt==7:raise
            time.sleep(min(2,.25*(2**attempt)))
    def save():
        temp=report_path.with_suffix('.partial');temp.write_text(json.dumps(report,default=str,indent=2));os.replace(temp,report_path)
        index=root/'index.json'
        items=json.loads(index.read_text()).get('items',[]) if index.exists() else []
        summary={k:v for k,v in report.items() if k not in ('stages','source_receipt')}
        summary['stages']=[{k:v for k,v in stage.items() if k not in ('samples','metrics','before_workers','after_workers')} for stage in report['stages']]
        items=[summary]+[item for item in items if item['id']!=ident]
        temp=index.with_suffix('.partial');temp.write_text(json.dumps({'items':items[:20]},default=str));os.replace(temp,index)
    def db_metrics(db,run):
        # Only for original pre-optimization agents/controller, which lack counters.
        row=db.execute("""SELECT count(*) AS persisted_terminal,
            count(*) FILTER(WHERE r.status_code BETWEEN 100 AND 599) AS http_responses,
            count(*) FILTER(WHERE r.cms->>'verdict'='verified') AS wordpress_verified,
            count(*) FILTER(WHERE r.cms->>'verdict'='probable') AS wordpress_probable
            FROM get_results r JOIN get_tasks t ON t.id=r.task_id
            WHERE t.run_id=%s AND t.state IN ('done','failed')""",(run,)).fetchone()
        attempts=db.execute("""SELECT count(*) AS attempts,count(*) FILTER(WHERE a.outcome IN ('dns_temporary','timeout','transport','rate_limited')) AS temporary_attempts
            FROM get_attempt_receipts a JOIN get_tasks t ON t.id=a.task_id WHERE t.run_id=%s AND a.authoritative""",(run,)).fetchone()
        return dict(row,**attempts)
    def totals(db,run):return db_metrics(db,run) if args.mode=='baseline' else api('runs/'+run+'/metrics')['totals']
    def reserve(db,number):
        state=json.loads(reservation_path.read_text()) if reservation_path.exists() else {'dataset_id':args.dataset,'after':0}
        if state['dataset_id']!=args.dataset:raise RuntimeError('Reservation belongs to a different corpus')
        after=state['after']
        row=db.execute('SELECT count(*) AS count,max(id) AS through FROM (SELECT id FROM get_dataset_domains WHERE dataset_id=%s AND id>%s ORDER BY id LIMIT %s) b',(args.dataset,after,number)).fetchone()
        if row['count']<number:raise RuntimeError('Corpus exhausted: need more unique, previously unused domains')
        state['after']=row['through'];temp=reservation_path.with_suffix('.partial');temp.write_text(json.dumps(state));os.replace(temp,reservation_path)
        return {'after':after,'through':row['through']}
    def state(run):return next(r for r in api('runs')['items'] if r['id']==run)['state']
    def drain(run):
        if state(run) in ('running','paused'):api('runs/'+run+'/control',{'action':'stop'})
        deadline=time.monotonic()+150
        while state(run) not in ('stopped','completed') and time.monotonic()<deadline:time.sleep(2)
        if state(run) not in ('stopped','completed'):raise RuntimeError('Run did not drain; preserved for recovery')
    def stage(db,name,ceiling,worker_ids,shared_run=None):
        if args.mode!='baseline':
            for worker in worker_ids:api('workers/'+worker+'/tuning',{'max_concurrency':ceiling})
            # Wait for permanent agents to receive the next heartbeat configuration.
            time.sleep(6)
        bounds=None if shared_run else reserve(db,min(args.reserve,250000) if len(worker_ids)==1 else args.reserve)
        db.row_factory=__import__('psycopg').rows.tuple_row
        try:run=shared_run or create_benchmark_run(db,'Benchmark '+name,[args.dataset],worker_ids,{args.dataset:bounds},args.follow_import)
        finally:db.row_factory=dict_row
        entry={'name':name,'run_id':run,'ceiling':ceiling,'worker_ids':worker_ids,'ranges':bounds,'state':'running','samples':[]}
        report['stages'].append(entry);save()
        started=time.monotonic();measured_start=None;first=None;last=None;initial_cnc={}
        try:
            while True:
                counters=totals(db,run);now=time.monotonic()
                workers=api('workers')['items'];resources={w['id']:w['resources'] for w in workers if w['id'] in worker_ids}
                for worker,resource in resources.items():
                    pid=resource.get('cnc_unit_pid')
                    if worker in initial_cnc and 'cnc_unit_pid' in resource and initial_cnc[worker]!=pid:raise RuntimeError('CNC worker PID changed: '+worker)
                    if pid:
                        initial_cnc[worker]=pid
                sample={'elapsed_seconds':now-started,'totals':counters,'workers':resources}
                entry['samples'].append(sample)
                if first is None and now-started>=args.warmup:first=dict(counters);measured_start=now
                last=counters
                if measured_start is not None and now-measured_start>=args.duration:break
                if state(run)=='completed':raise RuntimeError('Corpus range finished before the required measurement window')
                save();time.sleep(5)
            duration=now-measured_start
            delta={key:int(last.get(key,0))-int(first.get(key,0)) for key in ['persisted_terminal','http_responses','wordpress_verified','wordpress_probable','attempts','temporary_attempts']}
            rate=delta['persisted_terminal']/duration
            entry.update(state='measured',duration_seconds=duration,counts=delta,persisted_per_second=rate,http_per_second=delta['http_responses']/duration,http_ratio=delta['http_responses']/max(1,delta['persisted_terminal']),temporary_error_ratio=delta['temporary_attempts']/max(1,delta['attempts']),target_reached=rate>=TARGET)
            entry['resource_pressure_samples']=sum(any(r.get('resource_pressure') for r in sample['workers'].values()) for sample in entry['samples'])
            entry['actual_max_concurrency']={worker:max((int(s['workers'].get(worker,{}).get('concurrency',0)) for s in entry['samples']),default=0) for worker in worker_ids}
            entry['spool_grew']=any(int(entry['samples'][-1]['workers'].get(w,{}).get('spool_pending',0))>16384 and int(entry['samples'][-1]['workers'].get(w,{}).get('spool_pending',0))>int(entry['samples'][min(12,len(entry['samples'])-1)]['workers'].get(w,{}).get('spool_pending',0)) for w in worker_ids)
            return entry
        except Exception as error:
            entry.update(state='interrupted' if isinstance(error,BenchmarkInterrupted) else 'failed',error=type(error).__name__+': '+str(error));raise
        finally:
            if not shared_run:drain(run)
            entry['final_metrics']=totals(db,run)
            if args.mode=='baseline':
                v=entry['final_metrics']
                db.execute('UPDATE get_run_commits SET persisted_terminal=%s,http_responses=%s,wordpress_verified=%s,wordpress_probable=%s,attempts=%s,temporary_attempts=%s,produced=(SELECT count(*) FROM get_tasks WHERE run_id=%s) WHERE run_id=%s',tuple(v[k] for k in ['persisted_terminal','http_responses','wordpress_verified','wordpress_probable','attempts','temporary_attempts'])+(run,run))
            else:entry['control_stages']=api('metrics').get('control_stages',{})
            entry['timing_p95_ms']=db.execute("""SELECT
                percentile_cont(.95) WITHIN GROUP(ORDER BY (timings->>'dns_ms')::float) AS dns,
                percentile_cont(.95) WITHIN GROUP(ORDER BY (timings->>'tls_ms')::float) AS tls,
                percentile_cont(.95) WITHIN GROUP(ORDER BY (timings->>'body_analysis_ms')::float) AS body_analysis,
                percentile_cont(.95) WITHIN GROUP(ORDER BY (timings->>'total_ms')::float) AS total
                FROM (SELECT r.timings FROM get_results r JOIN get_tasks t ON t.id=r.task_id
                    WHERE t.run_id=%s ORDER BY r.received_at DESC LIMIT 10000) sample""",(run,)).fetchone()
            save()
    save()
    try:
        with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True,row_factory=dict_row) as db:
            # Hold a server-side advisory lock; two benchmark controllers cannot reserve the same corpus.
            if not db.execute("SELECT pg_try_advisory_lock(hashtext('internet-map-production-benchmark')) AS held").fetchone()['held']:
                report.update(state='skipped_active',reason='An existing reporter is measuring the production run');return
            legacy_reservation=root/'reservation.json'
            if not reservation_path.exists() and legacy_reservation.exists():
                legacy=json.loads(legacy_reservation.read_text())
                if legacy.get('dataset_id')==args.dataset:
                    temp=reservation_path.with_suffix('.partial');temp.write_text(json.dumps(legacy));os.replace(temp,reservation_path)
            dataset=db.execute('SELECT state,unique_domains,source_config FROM get_datasets WHERE id=%s',(args.dataset,)).fetchone()
            if not dataset or dataset['state'] not in (('ready','importing') if args.follow_import else ('ready',)) or dataset['unique_domains']<3000000:raise RuntimeError('Need a ready corpus with at least three million unique domains')
            report['available_domains_at_start']=dataset['unique_domains'];report['corpus_domains']=dataset['source_config'].get('provenance',{}).get('unique_domains',dataset['unique_domains']);report['source_receipt']=dataset['source_config'].get('raw_receipt')
            workers=[w['id'] for w in api('workers')['items'] if not w['revoked']]
            if not workers or len(workers)>64:raise RuntimeError('Expected 1..64 registered workers')
            if args.expected_workers is not None and len(workers)!=args.expected_workers:raise RuntimeError(f'Expected {args.expected_workers} registered workers; found {len(workers)}')
            report['expected_workers']=len(workers)
            if args.mode in ('matrix','quick','confirm'):
                deadline=time.monotonic()+45
                while True:
                    live={w['id']:w for w in api('workers')['items']}
                    if all(live[w]['resources'].get('version') in ('go-wordpress-perf-v7','go-wordpress-perf-v8','go-wordpress-perf-v9') and live[w].get('heartbeat_at') and time.time()-datetime.fromisoformat(live[w]['heartbeat_at']).timestamp()<30 for w in workers):break
                    if time.monotonic()>deadline:raise RuntimeError(f'{len(workers)} fresh v7/v8/v9 worker heartbeats are required')
                    time.sleep(1)

            if not args.run:
                previous=db.execute("SELECT r.id,r.state FROM get_runs r JOIN get_run_datasets rd ON rd.run_id=r.id WHERE rd.dataset_id=%s AND rd.follow_import ORDER BY r.created_at DESC LIMIT 1",(args.dataset,)).fetchone()
                if previous:
                    if previous['state']=='completed':report.update(state='skipped_completed',reason='This source has already completed; no replay created');return
                    if previous['state']=='running':
                        index_path=root/'index.json'
                        history=json.loads(index_path.read_text()).get('items',[]) if index_path.exists() else []
                        if any(item.get('state')=='target_verified' and item.get('production_run_id')==str(previous['id']) for item in history):
                            report.update(state='skipped_verified',reason='The existing production run already passed confirmation');return
                        args.run=str(previous['id'])
            shared=None
            if args.mode in ('matrix','quick','confirm'):
                if args.run:
                    shared=args.run
                    if state(shared)!='running':raise RuntimeError('Production run is not running')
                else:
                    reservation=json.loads(reservation_path.read_text()) if reservation_path.exists() else {'dataset_id':args.dataset,'after':0}
                    if reservation['dataset_id']!=args.dataset:raise RuntimeError('Wrong corpus reservation')
                    upper=db.execute('SELECT id FROM get_dataset_domains WHERE dataset_id=%s ORDER BY id DESC LIMIT 1',(args.dataset,)).fetchone()['id']
                    bounds={'after':reservation['after'],'through':upper}
                    db.row_factory=__import__('psycopg').rows.tuple_row
                    try:shared=create_benchmark_run(db,'Continuous Go WordPress production',[args.dataset],workers,{args.dataset:bounds},args.follow_import)
                    finally:db.row_factory=dict_row
                    reservation['after']=upper;reservation['production_run_id']=shared
                    temp=reservation_path.with_suffix('.partial');temp.write_text(json.dumps(reservation));os.replace(temp,reservation_path)
                report['production_run_id']=shared;save()
            if args.mode=='baseline':stage(db,'baseline-original-cluster',256,workers)
            elif args.mode=='canary':stage(db,'single-worker-canary',128,[workers[-1]])
            elif args.mode in ('matrix','quick'):
                for ceiling in ([256,512,1024,2048] if args.mode=='quick' else [128,256,512,1024,2048,4096]):stage(db,'cluster-'+str(ceiling),ceiling,workers,shared)
            else:
                for attempt in [1,2]:stage(db,'confirmation-'+str(attempt),args.ceiling,workers,shared)
        measured=[s for s in report['stages'] if s['state']=='measured' and len(s['worker_ids'])==report['expected_workers']]
        baseline=next((s for s in measured if s['name']=='cluster-128'),measured[0] if measured and args.mode=='quick' else None)
        for row in measured:
            row['quality_passed']=not row['spool_grew'] and (baseline is None or row['http_ratio']>=baseline['http_ratio']-.05 and row['temporary_error_ratio']<=baseline['temporary_error_ratio']+.05)
        eligible=[s for s in measured if s['quality_passed']]
        best=max(eligible,key=lambda s:s['persisted_per_second']) if eligible else None
        report['best_persisted_per_second']=best['persisted_per_second'] if best else None
        report['best_ceiling']=best['ceiling'] if best else 128
        report['state']='canary_passed' if args.mode=='canary' and all(s['state']=='measured' for s in report['stages']) else 'target_verified' if args.mode=='confirm' and len(eligible)==2 and all(s['target_reached'] for s in eligible) else 'measured_target_not_verified'
        if args.mode!='baseline':
            for worker in workers:api('workers/'+worker+'/tuning',{'max_concurrency':report['best_ceiling']})
    except BenchmarkInterrupted as error:
        report.update(state='interrupted',error=str(error))
    except Exception as error:
        report.update(state='failed',error=type(error).__name__+': '+str(error));raise
    finally:
        report['finished_at']=datetime.now(timezone.utc).isoformat();save()
        try:
            report['s3_receipt']=upload(report_path);save()
        except Exception as error:report['backup_error']=type(error).__name__+': '+str(error);save()
        print(json.dumps({k:v for k,v in report.items() if k not in ('stages','source_receipt')},default=str),flush=True)
    if args.mode in ('matrix','quick') and args.confirm_if_target and (report.get('best_persisted_per_second') or 0)>=TARGET:
        subprocess.run([sys.executable,__file__,'--dataset',args.dataset,'--mode','confirm','--run',report['production_run_id'],'--ceiling',str(report['best_ceiling']),'--warmup','60','--duration','300','--expected-workers',str(report['expected_workers'])]+(['--follow-import'] if args.follow_import else []),check=True)



if __name__=='__main__':main()
