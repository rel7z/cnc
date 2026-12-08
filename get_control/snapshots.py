"""Durable, scoped verified-WordPress snapshot jobs and authenticated downloads."""
import asyncio
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile
from uuid import UUID,uuid4
from aiohttp import web
from .domain import normalize

SCHEMA='''CREATE TABLE IF NOT EXISTS get_snapshots (
 id uuid PRIMARY KEY,run_id uuid NOT NULL REFERENCES get_runs(id),dataset_id uuid NOT NULL REFERENCES get_datasets(id),
 target integer NOT NULL CHECK(target BETWEEN 1 AND 10000000),
 state text NOT NULL CHECK(state IN ('queued','running','ready','failed')),
 domains integer NOT NULL DEFAULT 0,error text,metadata jsonb NOT NULL DEFAULT '{}',
 created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now()
)'''


def create(db,run,dataset,target):
    run,dataset=UUID(str(run)),UUID(str(dataset))
    if type(target) is not int or not 1<=target<=10000000:raise ValueError('Target must be 1..10,000,000 unique domains')
    if not db.execute("SELECT 1 FROM get_run_datasets rd JOIN get_datasets d ON d.id=rd.dataset_id WHERE rd.run_id=%s AND rd.dataset_id=%s AND d.state='ready'",(run,dataset)).fetchone():raise ValueError('Choose a ready dataset belonging to this run')
    with db.transaction():
        db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('snapshot-create:'+str(run)+str(dataset),))
        existing=db.execute("SELECT id FROM get_snapshots WHERE run_id=%s AND dataset_id=%s AND target=%s AND state IN ('queued','running') ORDER BY created_at LIMIT 1",(run,dataset,target)).fetchone()
        if existing:return str(existing[0])
        ident=uuid4();db.execute("INSERT INTO get_snapshots(id,run_id,dataset_id,target,state) VALUES (%s,%s,%s,%s,'queued')",(ident,run,dataset,target))
    return str(ident)


def finish(db,ident,directory,storage):
    ident=UUID(str(ident));directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    if not db.execute('SELECT pg_try_advisory_lock(hashtext(%s))',('snapshot:'+str(ident),)).fetchone()[0]:return
    temporary=None
    try:
        row=db.execute("SELECT run_id,dataset_id,target,state FROM get_snapshots WHERE id=%s",(ident,)).fetchone()
        if not row or row[3]=='ready':return
        run,dataset,target,_=row
        db.execute("UPDATE get_snapshots SET state='running',error=NULL,domains=0,updated_at=now() WHERE id=%s",(ident,))
        fd,name=tempfile.mkstemp(prefix='.'+str(ident)+'-',suffix='.partial',dir=directory);temporary=Path(name)
        count=0;seen=set();digest=hashlib.sha256()
        with db.transaction():
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            db.execute("SET LOCAL statement_timeout='120s'")
            with os.fdopen(fd,'wb') as output,gzip.GzipFile(filename='',fileobj=output,mode='wb',mtime=0) as compressed,db.cursor(name='wp_snapshot') as cursor:
                cursor.execute('''SELECT substring(lower(r.final_url) from '^https?://([^/:?#]+)') AS host
                    FROM get_results r JOIN get_tasks t ON t.id=r.task_id
                    JOIN get_dataset_domains m ON m.dataset_id=t.dataset_id AND m.domain_id=t.domain_id
                    WHERE t.run_id=%s AND t.dataset_id=%s AND t.state='done'
                    AND r.outcome='http_response' AND r.status_code BETWEEN 100 AND 599
                    AND r.cms->>'name'='wordpress' AND r.cms->>'verdict'='verified'
                    AND jsonb_typeof(r.cms->'evidence')='array'
                    AND ((r.cms->'evidence') ? 'WordPress generator metadata'
                        OR ((r.cms->'evidence') ? 'wp-content resource' AND (r.cms->'evidence') ? 'wp-includes resource'))
                    GROUP BY host ORDER BY host''',(run,dataset))
                for (host,) in cursor:
                    try:host=normalize(host)
                    except (ValueError,TypeError,UnicodeError):continue
                    if host in seen:continue
                    seen.add(host);line=(host+'\n').encode('ascii');compressed.write(line);digest.update(line);count+=1
                    if count==target:break
            with temporary.open('rb') as stream:os.fsync(stream.fileno())
        if count!=target:
            db.execute("UPDATE get_snapshots SET state='failed',domains=%s,error=%s,updated_at=now() WHERE id=%s",(count,f'Only {count:,} unique verified domains available; target is {target:,}. Lower the target or retry after more scan results arrive.',ident));return
        path=directory/(str(ident)+'.txt.gz');os.replace(temporary,path);temporary=None
        with path.open('rb') as stream:compressed_sha=hashlib.file_digest(stream,'sha256').hexdigest()
        metadata={'format':'internet-map-verified-wordpress-v1','run_id':str(run),'dataset_id':str(dataset),'domains':count,'uncompressed_sha256':digest.hexdigest(),'sha256':compressed_sha,'bytes':path.stat().st_size,'storage_state':'local'}
        # Local download remains available even if the optional cloud copy fails.
        try:metadata['receipt']=storage.put(path);metadata['storage_state']='backed_up'
        except Exception:metadata['storage_state']='backup_failed';metadata['backup_error']='Cloud backup failed; the verified local download is available.'
        db.execute("UPDATE get_snapshots SET state='ready',domains=%s,metadata=%s::jsonb,error=NULL,updated_at=now() WHERE id=%s",(count,json.dumps(metadata),ident))
    except Exception as error:
        db.execute("UPDATE get_snapshots SET state='failed',error=%s,updated_at=now() WHERE id=%s",('Snapshot failed ('+type(error).__name__+'). Retry or check controller logs.',ident));raise
    finally:
        if temporary:temporary.unlink(missing_ok=True)
        db.execute('SELECT pg_advisory_unlock(hashtext(%s))',('snapshot:'+str(ident),))


def attach(app,pool,root,storage):
    directory=Path(root)/'snapshots';jobs={};slot=asyncio.Semaphore(1)
    def operation(fn,*args):
        with pool.connection() as db:
            db.row_factory=__import__('psycopg').rows.tuple_row
            return fn(db,*args)
    async def run(ident):
        async with slot:
            def work():
                with __import__('psycopg').connect(pool.conninfo,**dict(pool.kwargs,autocommit=True,row_factory=__import__('psycopg').rows.tuple_row)) as db:finish(db,ident,directory,storage)
            await asyncio.to_thread(work)
    def enqueue(ident):
        if ident in jobs and not jobs[ident].done():return
        task=asyncio.create_task(run(ident));jobs[ident]=task
        task.add_done_callback(lambda t:None if t.cancelled() else t.exception())
    async def endpoint(request):
        if request.method=='POST':
            body=request['body'];ident=await asyncio.to_thread(operation,create,body['run_id'],body['dataset_id'],body.get('target',500000));enqueue(ident)
            return web.json_response({'id':ident},status=201)
        def read(db):
            db.row_factory=__import__('psycopg').rows.dict_row
            return db.execute('SELECT * FROM get_snapshots ORDER BY created_at DESC LIMIT 100').fetchall()
        rows=await asyncio.to_thread(operation,read)
        return web.Response(text=json.dumps({'items':rows},default=str),content_type='application/json',headers={'Cache-Control':'no-store'})
    async def sources(request):
        def read(db):
            db.row_factory=__import__('psycopg').rows.dict_row
            return db.execute("SELECT rd.run_id,rd.dataset_id,r.name AS run_name,d.name AS dataset_name FROM get_run_datasets rd JOIN get_runs r ON r.id=rd.run_id JOIN get_datasets d ON d.id=rd.dataset_id WHERE d.state='ready' ORDER BY r.created_at DESC,d.name").fetchall()
        rows=await asyncio.to_thread(operation,read)
        return web.Response(text=json.dumps({'items':rows},default=str),content_type='application/json',headers={'Cache-Control':'no-store'})
    async def download(request):
        ident=UUID(request.match_info['snapshot']);row=await asyncio.to_thread(operation,lambda db:db.execute('SELECT state FROM get_snapshots WHERE id=%s',(ident,)).fetchone())
        if not row:raise web.HTTPNotFound()
        if row[0]!='ready':raise web.HTTPConflict(text='Snapshot is not ready')
        path=directory/(str(ident)+'.txt.gz')
        if not path.is_file() or path.is_symlink():raise web.HTTPNotFound()
        return web.FileResponse(path,headers={'Content-Type':'application/gzip','Content-Encoding':'identity','Content-Disposition':f'attachment; filename="wordpress-verified-{ident}.txt.gz"','Cache-Control':'no-store'})
    async def lifecycle(app):
        if not app.get('schema_initialized',False):await asyncio.to_thread(operation,lambda db:db.execute(SCHEMA))
        rows=await asyncio.to_thread(operation,lambda db:db.execute("SELECT id FROM get_snapshots WHERE state IN ('queued','running')").fetchall())
        for (ident,) in rows:enqueue(str(ident))
        yield
        if jobs:await asyncio.gather(*jobs.values(),return_exceptions=True)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_route('GET','/api/v2/results/snapshot-sources',sources)
    app.router.add_route('GET','/api/v2/results/snapshots',endpoint)
    app.router.add_route('POST','/api/v2/results/snapshots',endpoint)
    app.router.add_route('GET','/api/v2/results/snapshots/{snapshot}/download',download)
