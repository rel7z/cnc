"""Private dashboard queue for owner-managed DigitalOcean OS rebuilds."""
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path

ID=re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')
ACTIVE=('queued','rebuilding','installing','verifying')
PHASES=(*ACTIVE,'ready','failed')


def handle(root,request):
    root=Path(root);root.mkdir(parents=True,exist_ok=True,mode=0o700)
    action=request.get('action')
    agent=action in ('agent_poll','agent_update')
    if agent:
        saved=(root/'agent-secret').read_text().strip()
        supplied=request.get('secret')
        if not isinstance(supplied,str) or not hmac.compare_digest(hashlib.sha256(saved.encode()).digest(),hashlib.sha256(supplied.encode()).digest()):
            return {'error':'Invalid rebuild agent.','status_code':403}
    with closing(sqlite3.connect(root/'queue.db',timeout=10)) as db:
        db.row_factory=sqlite3.Row
        db.executescript('''
            CREATE TABLE IF NOT EXISTS agent(slot INTEGER PRIMARY KEY CHECK(slot=1),seen INTEGER NOT NULL,inventory TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,worker_id TEXT NOT NULL,status TEXT NOT NULL,
                created INTEGER NOT NULL,updated INTEGER NOT NULL,owner TEXT,error TEXT);
            CREATE UNIQUE INDEX IF NOT EXISTS worker_active_rebuild ON jobs(worker_id)
                WHERE status IN ('queued','rebuilding','installing','verifying');
            CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY,workers TEXT NOT NULL,created INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS batch_jobs(batch_id TEXT NOT NULL,job_id TEXT NOT NULL,PRIMARY KEY(batch_id,job_id));
        ''')
        now=int(time.time())
        if action=='status':
            row=db.execute('SELECT seen,inventory FROM agent WHERE slot=1').fetchone()
            return {'agent_online':bool(row and now-row['seen']<30),'workers':json.loads(row['inventory']) if row else [],
                    'jobs':[dict(row) for row in db.execute('SELECT id,worker_id,status,created,updated,error FROM jobs ORDER BY created DESC,rowid DESC LIMIT 200')],
                    'batches':[{'id':batch['id'],'created':batch['created'],'jobs':[dict(job) for job in db.execute('SELECT j.id,j.worker_id,j.status,j.error FROM jobs j JOIN batch_jobs b ON b.job_id=j.id WHERE b.batch_id=? ORDER BY j.worker_id',(batch['id'],))]} for batch in db.execute('SELECT id,created FROM batches ORDER BY created DESC,rowid DESC LIMIT 1')]}
        if action=='enqueue_many':
            workers=request.get('worker_ids');ident=request.get('request_id')
            if not isinstance(workers,list) or not 1<=len(workers)<=200 or not all(isinstance(w,str) and ID.fullmatch(w) for w in workers) or not isinstance(ident,str) or not ID.fullmatch(ident) or request.get('confirmation')!='rebuild-os':
                return {'error':'Choose workers and confirm their OS rebuild.','status_code':400}
            workers=sorted(set(workers));encoded=json.dumps(workers)
            with db:
                db.execute('BEGIN IMMEDIATE')
                batch=db.execute('SELECT workers FROM batches WHERE id=?',(ident,)).fetchone()
                if batch:
                    if batch['workers']!=encoded:return {'error':'This request already belongs to another selection.','status_code':409}
                else:
                    row=db.execute('SELECT seen,inventory FROM agent WHERE slot=1').fetchone()
                    if not row or now-row['seen']>=30:return {'error':'Connect CNC Manager before rebuilding workers.','status_code':503}
                    if not set(workers).issubset(json.loads(row['inventory'])):return {'error':'Selection contains a worker outside the managed deployment.','status_code':400}
                    db.execute('INSERT INTO batches VALUES (?,?,?)',(ident,encoded,now))
                    for worker in workers:
                        job=db.execute("SELECT id FROM jobs WHERE worker_id=? AND status IN ('queued','rebuilding','installing','verifying')",(worker,)).fetchone()
                        job_id=job['id'] if job else uuid.uuid4().hex
                        if not job:db.execute("INSERT INTO jobs VALUES (?,?,'queued',?,?,NULL,NULL)",(job_id,worker,now,now))
                        db.execute('INSERT INTO batch_jobs VALUES (?,?)',(ident,job_id))
                return {'id':ident,'jobs':[dict(job) for job in db.execute('SELECT j.id,j.worker_id,j.status,j.error FROM jobs j JOIN batch_jobs b ON b.job_id=j.id WHERE b.batch_id=? ORDER BY j.worker_id',(ident,))]}
        if action in ('enqueue','resume'):
            worker=request.get('worker_id','')
            if not isinstance(worker,str) or not ID.fullmatch(worker) or request.get('confirmation')!='rebuild-os':
                return {'error':'Choose a worker and confirm its OS rebuild.','status_code':400}
            with db:
                db.execute('BEGIN IMMEDIATE')
                row=db.execute('SELECT seen,inventory FROM agent WHERE slot=1').fetchone()
                if not row or now-row['seen']>=30:
                    return {'error':'Connect CNC Manager before rebuilding a worker.','status_code':503}
                if worker not in json.loads(row['inventory']):
                    return {'error':'This worker is not in the managed DigitalOcean deployment.','status_code':400}
                if action=='resume':
                    existing=db.execute("SELECT id,status FROM jobs WHERE id=? AND worker_id=?",(request.get('job_id'),worker)).fetchone()
                    if not existing or existing['status']!='failed':
                        return {'error':'Only a failed rebuild can resume.','status_code':409}
                    active=db.execute("SELECT id FROM jobs WHERE worker_id=? AND status IN ('queued','rebuilding','installing','verifying')",(worker,)).fetchone()
                    if active:return {'error':'This worker already has an active rebuild.','status_code':409}
                    db.execute("UPDATE jobs SET status='queued',owner=NULL,updated=?,error=NULL WHERE id=?",(now,existing['id']))
                    return {'id':existing['id'],'status':'queued'}
                existing=db.execute("SELECT id,status FROM jobs WHERE worker_id=? AND status IN ('queued','rebuilding','installing','verifying')",(worker,)).fetchone()
                if existing:return dict(existing)
                ident=uuid.uuid4().hex
                db.execute("INSERT INTO jobs VALUES (?,?, 'queued',?,?,NULL,NULL)",(ident,worker,now,now))
            return {'id':ident,'status':'queued'}
        if action=='agent_poll':
            inventory=request.get('workers');owner=request.get('agent_id')
            if not isinstance(inventory,list) or len(inventory)>200 or not all(isinstance(w,str) and ID.fullmatch(w) for w in inventory) or not isinstance(owner,str) or not ID.fullmatch(owner):
                return {'error':'Invalid rebuild inventory.','status_code':400}
            with db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('INSERT OR REPLACE INTO agent VALUES (1,?,?)',(now,json.dumps(sorted(set(inventory)))))
                job=db.execute("SELECT * FROM jobs WHERE status IN ('rebuilding','installing','verifying') ORDER BY created,rowid LIMIT 1").fetchone()
                if job and job['owner']!=owner:return {'job':None}
                if job is None:
                    job=db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created,rowid LIMIT 1").fetchone()
                    if job:
                        db.execute("UPDATE jobs SET status='rebuilding',owner=?,updated=? WHERE id=?",(owner,now,job['id']))
                return {'job':dict(db.execute('SELECT * FROM jobs WHERE id=?',(job['id'],)).fetchone()) if job else None}
        if action=='agent_update':
            ident=request.get('job_id');phase=request.get('phase');owner=request.get('agent_id');error=request.get('error')
            if phase not in PHASES or phase=='queued' or (error is not None and (not isinstance(error,str) or len(error)>300)):
                return {'error':'Invalid rebuild progress.','status_code':400}
            with db:
                existing=db.execute('SELECT status,owner FROM jobs WHERE id=?',(ident,)).fetchone()
                if existing and existing['owner']==owner and existing['status']==phase and phase in ('ready','failed'):
                    return {'updated':True}
                cursor=db.execute("UPDATE jobs SET status=?,updated=?,error=? WHERE id=? AND owner=? AND status IN ('rebuilding','installing','verifying')",(phase,now,error,ident,owner))
                if cursor.rowcount!=1:return {'error':'Rebuild job is not owned by this agent.','status_code':409}
            return {'updated':True}
    return {'error':'Invalid rebuild action.','status_code':400}


if __name__=='__main__':
    try:
        raw=sys.stdin.read(65537)
        if len(raw)>65536:raise ValueError('request too large')
        request=json.loads(raw)
        root=os.environ.get('CNC_WORKER_REBUILD_ROOT','/opt/cnc/data/worker-rebuild')
        print(json.dumps(handle(root,request)))
    except (OSError,ValueError,sqlite3.Error,KeyError):
        print(json.dumps({'error':'Worker rebuild service is unavailable.','status_code':503}))
