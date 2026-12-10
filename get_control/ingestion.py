"""Loopback-only admission service with a dedicated PostgreSQL pool."""
import asyncio
import hashlib
import json
import os
import time
from collections import deque
from pathlib import Path
from aiohttp import web
from . import blocks,pipeline,store


class TraceDB:
    def __init__(self,db):self.db=db;self.samples=[]
    def __getattr__(self,name):return getattr(self.db,name)
    def execute(self,query,*args,**kwargs):
        start=time.perf_counter()
        answer=self.db.execute(query,*args,**kwargs)
        self.samples.append((' '.join(str(query).split())[:120],round((time.perf_counter()-start)*1000,2)))
        return answer


def admit_request(db,root,owner,action,payload,protocol=2):
    mode=pipeline.enabled(db,owner);credit=pipeline.admission_credit(db,root)
    def admit():
        if action=='blocks-submit':
            return blocks.submit(db,owner,payload['block_id'],int(payload['generation']),payload['results'],deferred=mode,protocol=protocol)
        if action=='submit':
            ids=pipeline.admit(db,owner,payload['results'],protocol,payload.get('run_id')) if mode else store.submit(db,owner,payload['results'],protocol,payload.get('run_id'))
            return {'persisted':ids,'ack_stage':'durable' if mode else 'projected'}
        raise ValueError('Unsupported admission operation')
    if mode and not credit['credit']:
        from .receipt_admission import replay_only,AdmissionHeld
        try:
            with replay_only(),db.transaction(force_rollback=True):return admit()
        except AdmissionHeld:return {'overloaded':True,**credit}
    return admit()


def application(pool,root):
    slots=asyncio.Semaphore(8);latencies=deque(maxlen=4096)
    async def accept(request):
        token=request.headers.get('Authorization','')
        if not token.startswith('Bearer '):raise web.HTTPUnauthorized()
        payload=await request.json()
        if not isinstance(payload,dict):raise web.HTTPBadRequest()
        def submit():
            with pool.connection() as raw:
                db=TraceDB(raw) if os.environ.get('GET_PIPELINE_TRACE_SQL') else raw
                row=db.execute('SELECT id FROM get_workers WHERE token_hash=%s AND NOT revoked',(hashlib.sha256(token[7:].encode()).hexdigest(),)).fetchone()
                if not row:return None
                owner=row[0];action=request.match_info['action'];protocol=3 if request.match_info.get('version')=='v3' else 2
                response=admit_request(db,root,owner,action,payload,protocol)
                if isinstance(db,TraceDB):response['_sql_ms']=db.samples
                return response
        started=time.perf_counter()
        try:
            async with slots:answer=await asyncio.to_thread(submit)
        except (ValueError,TypeError,KeyError) as error:return web.json_response({'error':str(error)[:200]},status=400)
        if answer is None:raise web.HTTPUnauthorized()
        if answer.get('overloaded'):return web.json_response(answer,status=503,headers={'Retry-After':'2'})
        elapsed=(time.perf_counter()-started)*1000;latencies.append(elapsed)
        return web.json_response(dict(answer,admission_ms=elapsed))
    app=web.Application(client_max_size=12*1024*1024)
    async def health(request):
        ordered=sorted(latencies)
        return web.json_response({'reader_version':__import__('get_control.receipt_ledger',fromlist=['READER_VERSION']).READER_VERSION,'ack_p95_ms':ordered[max(0,int(len(ordered)*.95)-1)] if ordered else None,'sample_size':len(ordered),'available_slots':slots._value})
    app.router.add_get('/health',health)
    app.router.add_post('/api/{version:v2|v3}/agent/{action:blocks-submit|submit}',accept)
    return app


def main():
    from psycopg_pool import ConnectionPool
    with ConnectionPool(os.environ['GET_DATABASE_URL'],min_size=2,max_size=8,kwargs={'autocommit':True}) as pool:
        pool.wait()
        with pool.connection() as db:
            from .receipt_ledger import reader_guard
            reader_guard(db)
            if db.execute('SELECT enabled FROM get_journal_config WHERE id=1').fetchone()[0]:
                from .journal import ensure_windows
                ensure_windows(db)
        web.run_app(application(pool,Path('/var/lib/internet-map')),host='127.0.0.1',port=3511,access_log=None)


if __name__=='__main__':main()
