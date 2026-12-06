"""Durable Common Crawl acquisition requests and fixed-command service launch."""
import json
from pathlib import Path
import subprocess
from uuid import uuid4


def queue(db,count=20000000,benchmark=True):
    if type(count) is not int or not 10000000<=count<=20000000:raise ValueError('Select 10..20 million domains')
    if type(benchmark) is not bool:raise ValueError('benchmark must be boolean')
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtext('commoncrawl-acquisition-queue'))")
        if db.execute("SELECT 1 FROM get_acquisitions WHERE state IN ('queued','running') LIMIT 1").fetchone():raise ValueError('A Common Crawl acquisition is already active')
        ident=uuid4();db.execute("INSERT INTO get_acquisitions(id,count_requested,benchmark,state) VALUES (%s,%s,%s,'queued')",(ident,count,benchmark))
    return {'id':str(ident),'state':'queued','count_requested':count,'benchmark':benchmark}


def tick(db):
    rows=db.execute("SELECT * FROM get_acquisitions WHERE state IN ('queued','running') ORDER BY created_at").fetchall()
    for row in rows:
        ident=str(row['id']);unit=row['unit_name'] or 'internet-map-acquire-'+ident
        directory=Path(row['directory'] or '/var/lib/internet-map/datasets/acquisitions/'+ident)
        if Path('/var/lib/internet-map/datasets').resolve() not in directory.resolve().parents:
            db.execute("UPDATE get_acquisitions SET state='failed',error='Invalid acquisition directory',updated_at=now() WHERE id=%s",(ident,));continue
        if row['state']=='queued':
            command=['systemd-run','--unit='+unit,'--property=Nice=15','--property=MemoryMax=768M','--property=CPUQuota=150%','--property=Restart=on-failure','--property=RestartSec=10s','--property=StartLimitIntervalSec=300s','--property=StartLimitBurst=3','--property=WorkingDirectory=/opt/internet-map','/opt/internet-map/venv/bin/python','/opt/internet-map/infra/acquire-commoncrawl.py','--count',str(row['count_requested']),'--directory',str(directory)]
            if row['benchmark']:command.append('--benchmark')
            result=subprocess.run(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=10)
            if result.returncode:
                db.execute("UPDATE get_acquisitions SET state='failed',error=%s,updated_at=now() WHERE id=%s",(result.stderr[-400:],ident));continue
            db.execute("UPDATE get_acquisitions SET state='running',unit_name=%s,directory=%s,updated_at=now() WHERE id=%s",(unit,str(directory),ident))
        progress={};state='running';error=None
        path=directory/'acquisition.json'
        if path.exists():
            try:
                # Read as the acquisition owner; the root supervisor cannot be used
                # to expose root-private JSON through an app-owned symlink.
                read=subprocess.run(['runuser','-u','internet-map','--','/opt/internet-map/venv/bin/python','-c',"import sys;from pathlib import Path;print(Path(sys.argv[1]).open().read(1048576))",str(path)],capture_output=True,text=True,timeout=5)
                if read.returncode:continue
                progress=json.loads(read.stdout)
            except (ValueError,OSError):continue
            if progress.get('source_bytes'):progress['downloaded_bytes']=progress['source_bytes']
            if progress.get('state')=='ready':state='ready'
            if progress.get('state')=='failed':state='failed';error=progress.get('error','Acquisition failed')
        block_workers=[w['id'] for w in db.execute("SELECT id FROM get_workers WHERE NOT revoked AND resources->>'protocol'='dataset_blocks_v1' ORDER BY id")]
        benchmark_ready=progress.get('state')=='ready' if block_workers else int(progress.get('imported_domains',0))>=3000000
        if row['benchmark'] and not row.get('benchmark_unit') and benchmark_ready and progress.get('dataset_id'):
            from . import store,blocks
            existing=db.execute("SELECT r.id FROM get_runs r JOIN get_run_datasets rd ON rd.run_id=r.id WHERE rd.dataset_id=%s AND ((%s AND r.policy->>'dispatch'='dataset_blocks') OR (NOT %s AND rd.follow_import)) AND r.state='running' ORDER BY r.created_at LIMIT 1",(progress['dataset_id'],bool(block_workers),bool(block_workers))).fetchone()
            run=str(existing['id']) if existing else None
            if not run:
                previous_factory=db.row_factory
                try:
                    from psycopg.rows import tuple_row
                    db.row_factory=tuple_row
                    workers=[r[0] for r in db.execute('SELECT id FROM get_workers WHERE NOT revoked ORDER BY id')]
                    if block_workers:run=blocks.create_run(db,'Common Crawl WordPress inventory',[progress['dataset_id']],block_workers)
                    else:run=store.create_run(db,'Streaming Common Crawl WordPress inventory',[progress['dataset_id']],workers,None,True)
                finally:db.row_factory=previous_factory
            db.execute('UPDATE get_acquisitions SET run_id=%s WHERE id=%s',(run,ident))
            benchmark_unit='internet-map-stream-benchmark-'+ident
            command=['systemd-run','--unit='+benchmark_unit,'--property=Nice=10','--property=MemoryMax=256M','--property=WorkingDirectory=/opt/internet-map','/opt/internet-map/venv/bin/python','/opt/internet-map/infra/run-production-benchmark.py','--dataset',progress['dataset_id'],'--run',run,'--mode','quick','--warmup','15','--duration','45','--confirm-if-target']
            if not block_workers:command.append('--follow-import')
            launched=subprocess.run(command,capture_output=True,text=True,timeout=10)
            if launched.returncode==0 or 'already exists' in launched.stderr:
                db.execute('UPDATE get_acquisitions SET benchmark_unit=%s WHERE id=%s',(benchmark_unit,ident))
        if state=='running':
            result=subprocess.run(['systemctl','show',unit,'-p','ActiveState','--value'],capture_output=True,text=True,timeout=5)
            if result.stdout.strip() in ('failed','inactive'):
                state='failed';error='Source preparation exited before completion; inspect '+unit
        db.execute('UPDATE get_acquisitions SET state=%s,progress=%s::jsonb,error=%s,updated_at=now() WHERE id=%s',(state,json.dumps(progress),error,ident))
