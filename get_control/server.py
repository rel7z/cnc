"""Dataset, run, workforce and batched GET APIs; no WordPress dependency."""
import asyncio
import concurrent.futures
import functools
from contextlib import suppress
from datetime import datetime
import hashlib
import hmac
import json
import os
import time
from collections import deque
from pathlib import Path
from uuid import UUID,uuid4
from aiohttp import web
from . import store,ingest,commoncrawl,deploy,acquisition,crtsh,ctbulk,s3_source,blocks,collection,pipeline


def json_response(data,status=200):return web.Response(text=json.dumps(data,default=str),status=status,content_type='application/json',headers={'Cache-Control':'no-store'})

class AsyncSnapshot:
    """Coalesce expensive advisory counters; cancelled clients leave the query alive."""
    def __init__(self,ttl=5):
        self.ttl=ttl;self.value=None;self.updated=0;self.task=None

    async def get(self,loader):
        if self.value is not None and time.monotonic()-self.updated<self.ttl:return self.value
        async def refresh():
            value=await loader();self.value=value;self.updated=time.monotonic();return value
        if self.task is None or self.task.done():self.task=asyncio.create_task(refresh())
        task=self.task
        try:value=await asyncio.shield(task)
        except Exception:
            if self.task is task:self.task=None
            raise
        return value


def application(pool,data_dir,admin_key,storage=None,schema_initialized=False,lease_pool=None,ingest_url=None,control_pool=None,control_executor=None,lease_executor=None):
    if len(admin_key)<32:raise ValueError('Configure a private administrator key with at least 32 characters')
    root=Path(data_dir);root.mkdir(parents=True,exist_ok=True)
    storage=storage or ingest.Storage()
    work=asyncio.Event();jobs={};import_slots=asyncio.Semaphore(2)
    stages={};producer_budgets={};queue_snapshot=AsyncSnapshot();pipeline_snapshot=AsyncSnapshot()
    def sql(query,args=(),one=False):
        selected=control_pool if control_pool is not None else pool
        with selected.connection() as db:
            db.row_factory=__import__('psycopg').rows.dict_row
            result=db.execute(query,args)
            return result.fetchone() if one else result.fetchall()
    async def query(query,args=(),one=False):return await asyncio.get_running_loop().run_in_executor(control_executor,functools.partial(sql,query,args,one))
    def operation(fn,*args):
        selected=lease_pool if lease_pool is not None and fn in (blocks.claim,blocks.heartbeat,blocks.complete,store.claim,store.heartbeat) else pool
        if fn is pipeline.status and control_pool is not None:selected=control_pool
        with selected.connection() as db:
            db.row_factory=__import__('psycopg').rows.tuple_row
            return fn(db,*args)
    async def operate(fn,*args):
        started=time.perf_counter()
        try:
            executor=control_executor if fn is pipeline.status else lease_executor if fn in (blocks.claim,blocks.heartbeat,blocks.complete,store.claim,store.heartbeat) else None
            return await asyncio.get_running_loop().run_in_executor(executor,functools.partial(operation,fn,*args))
        finally:
            entry=stages.setdefault(fn.__name__,{'calls':0,'total_ms':0,'samples':deque(maxlen=1024)})
            elapsed=(time.perf_counter()-started)*1000
            entry['calls']+=1;entry['total_ms']+=elapsed;entry['samples'].append(elapsed)

    @web.middleware
    async def auth(request,handler):
        supplied=request.headers.get('Authorization','')
        if not supplied.startswith('Bearer '):raise web.HTTPUnauthorized()
        token=supplied[7:]
        if request.path.startswith(('/api/v2/agent/','/api/v3/agent/')):
            worker=await query('SELECT id FROM get_workers WHERE token_hash=%s AND NOT revoked',(hashlib.sha256(token.encode()).hexdigest(),),True)
            if not worker:raise web.HTTPUnauthorized()
            request['worker']=worker['id']
        elif not hmac.compare_digest(token.encode(),admin_key.encode()):raise web.HTTPUnauthorized()
        if request.method=='POST' and request.path not in ('/api/v2/datasets/upload','/api/v2/artifacts/upload'):
            max_json=12*1024*1024 if request.path.startswith(('/api/v2/agent/','/api/v3/agent/')) else 4*1024*1024
            payload=bytearray()
            async for chunk in request.content.iter_chunked(65536):
                payload.extend(chunk)
                if len(payload)>max_json:raise web.HTTPRequestEntityTooLarge(max_size=max_json,actual_size=len(payload))
            try:request['body']=json.loads(payload)
            except ValueError:return json_response({'error':'Expected JSON object'},400)
            if not isinstance(request['body'],dict):return json_response({'error':'Expected JSON object'},400)
        try:return await handler(request)
        except __import__('get_control.capacity',fromlist=['CapacityHeld']).CapacityHeld as error:return json_response({'error':str(error),'code':'capacity_held','forecast':error.forecast},409)
        except (ValueError,KeyError,TypeError) as error:return json_response({'error':str(error)[:200]},400)
        except __import__('psycopg').errors.UniqueViolation:return json_response({'error':'That name or identity already exists'},409)

    async def launch_import(ident):
        async with import_slots:
            def run():
                with pool.connection() as db:
                    db.row_factory=__import__('psycopg').rows.tuple_row
                    kind=db.execute('SELECT source_type FROM get_datasets WHERE id=%s',(ident,)).fetchone()[0]
                    if kind not in ('crtsh','ctlog','s3'):
                        if kind=='commoncrawl':commoncrawl.finish(db,ident,storage,root)
                        else:ingest.finish_dataset(db,ident,storage)
                        return
                # CT network waits do not hold a connection from the GET hot pool.
                with __import__('psycopg').connect(pool.conninfo,**dict(pool.kwargs,autocommit=True,row_factory=__import__('psycopg').rows.tuple_row)) as source_db:
                    if kind=='crtsh':crtsh.finish(source_db,ident,storage,root,collection.RemoteCTClient(source_db) if collection.enabled(source_db) else None)
                    elif kind=='ctlog':ctbulk.finish(source_db,ident,storage,root)
                    else:s3_source.finish(source_db,ident,root)
            await asyncio.to_thread(run)
    def enqueue_import(ident):
        ident=str(ident)
        if ident in jobs and not jobs[ident].done():return
        task=asyncio.create_task(launch_import(ident));jobs[ident]=task
        def done(t):
            if not t.cancelled():t.exception()  # Failure is persisted by the importer.
        task.add_done_callback(done)

    async def datasets(request):
        rows=await query('''SELECT d.*,p.record_offset,p.config AS progress FROM get_datasets d
            LEFT JOIN get_import_progress p ON p.dataset_id=d.id
            WHERE (%s OR NOT EXISTS(SELECT 1 FROM get_wp_campaign_batches b WHERE b.dataset_id=d.id)) ORDER BY d.created_at DESC''',(request.query.get('include_internal')=='1',))
        for row in rows:row['source_config'].pop('local_path',None)
        return json_response({'items':rows})
    async def upload(request):
        reader=await request.multipart();part=await reader.next()
        if not part or part.name!='file' or not part.filename:raise ValueError('Upload a file field')
        suffix=Path(part.filename).suffix.lower()
        if suffix not in ('.txt','.csv'):raise ValueError('Only TXT and CSV are supported')
        ident=uuid4();path=root/(str(ident)+suffix);size=0
        try:
            with path.open('xb') as output:
                while chunk:=await part.read_chunk(1024*1024):
                    size+=len(chunk)
                    if size>16*1024**3:raise ValueError('Upload exceeds 16 GiB')
                    await asyncio.to_thread(output.write,chunk)
            preview=await asyncio.to_thread(ingest.preview,path,suffix[1:])
            config={'local_path':str(path),'preview':preview}
            name=Path(part.filename).name[:200]
            await query('''INSERT INTO get_datasets(id,name,source_type,state,source_config)
                VALUES (%s,%s,%s,'uploading',%s::jsonb) RETURNING id''',(ident,name,suffix[1:],json.dumps(config)))
            return json_response({'id':ident,'preview':preview,'bytes':size},201)
        except Exception:
            path.unlink(missing_ok=True);raise
    async def start_import(request):
        ident=UUID(request.match_info['id']);body=request['body']
        if str(ident) in jobs and not jobs[str(ident)].done():raise ValueError('Importer is still active; retry after it finishes')
        row=await query('SELECT state,source_type,source_config FROM get_datasets WHERE id=%s',(ident,),True)
        if not row:raise web.HTTPNotFound()
        if row['state'] in ('ready','archived'):raise ValueError('Dataset is already finalized')
        config=row['source_config']
        if config.get('system')=='wordpress_campaign_corpus':raise ValueError('This corpus is collected automatically by the campaign')
        if row['source_type']=='ctlog' and 'logs' in body:
            available=await asyncio.to_thread(ctbulk.known_logs)
            config=await operate(ctbulk.extend,ident,body['logs'],available)
        if row['source_type']=='csv':
            column=body.get('column') or config.get('column')
            if column not in config['preview']['columns']:raise ValueError('Choose an existing CSV column')
            config['column']=column
        await query("UPDATE get_datasets SET state='importing',error=NULL,source_config=%s::jsonb WHERE id=%s RETURNING id",(json.dumps(config),ident))
        enqueue_import(ident);return json_response({'id':ident,'state':'importing'})
    async def cc_collections(request):return json_response({'items':await asyncio.to_thread(commoncrawl.collections)})
    def aws_error(error):
        if type(error).__name__ in ('NoCredentialsError','PartialCredentialsError'):return 'AWS credentials are not configured on the controller'
        code=getattr(error,'response',{}).get('Error',{}).get('Code',type(error).__name__)
        return 'AWS dataset access failed ('+str(code)[:80]+')'
    async def aws_datasets(request):
        try:return json_response(await asyncio.to_thread(s3_source.list_objects,request.query.get('cursor')))
        except ValueError:raise
        except Exception as error:return json_response({'error':aws_error(error)},503)
    async def import_aws_dataset(request):
        body=request['body'];key=body['key']
        try:verified=await asyncio.to_thread(s3_source.manifest,key)
        except ValueError:raise
        except Exception as error:return json_response({'error':aws_error(error)},503)
        result=await operate(s3_source.register,key,body.get('column'),body.get('name'),None,verified)
        if result['state']=='importing':enqueue_import(result['id'])
        return json_response(result,200 if result['existing'] else 201)
    async def ct_logs(request):return json_response({'items':await asyncio.to_thread(ctbulk.known_logs)})
    async def create_ctbulk(request):
        body=request['body']
        available=await asyncio.to_thread(ctbulk.known_logs)
        result=await operate(ctbulk.create,body.get('target_domains',10000000),body.get('logs'),available)
        enqueue_import(result['id']);return json_response(result,201)
    async def create_ct(request):
        body=request['body']
        result=await operate(crtsh.create,body['source_dataset'],body.get('seed_limit',20),body.get('after',0),body.get('new_only',True),body.get('name'))
        enqueue_import(result['id']);return json_response(result,201)
    async def create_cc(request):
        body=request['body'];collection=body['collection']
        if not commoncrawl.COLLECTION.fullmatch(collection):raise ValueError('Invalid collection')
        config={'collection':collection}
        if body.get('max_parts'):
            config['max_parts']=int(body['max_parts'])
            if config['max_parts']<1:raise ValueError('Partition limit must be positive')
        ident=uuid4()
        await query("INSERT INTO get_datasets(id,name,source_type,state,source_config) VALUES (%s,%s,'commoncrawl','importing',%s::jsonb) RETURNING id",(ident,body.get('name') or collection,json.dumps(config)))
        enqueue_import(ident);return json_response({'id':ident,'state':'importing'},201)
    async def runs(request):
        if request.method=='POST':
            body=request['body'];ids=[UUID(x) for x in body['datasets']]
            dispatch=body.get('dispatch','dataset_blocks')
            if dispatch not in ('dataset_blocks','tasks'):raise ValueError('Invalid dispatch mode')
            creator=blocks.create_run if dispatch=='dataset_blocks' else store.create_run
            args=[body.get('name','GET run'),ids,body.get('worker_ids'),body.get('ranges')]
            if dispatch=='dataset_blocks':args.append(body.get('block_size',blocks.DEFAULT_SIZE))
            ident=await operate(lambda db:creator(db,*args,plugin_slugs=body.get('plugin_slugs')));work.set()
            return json_response({'id':ident},201)
        return json_response({'items':await query('SELECT * FROM get_runs ORDER BY created_at DESC')})
    async def control_run(request):
        ident=UUID(request.match_info['id']);body=request['body'];action=body['action']
        if action not in ('pause','resume','stop'):raise ValueError('Invalid run action')
        state={'pause':'paused','resume':'running','stop':'stopping'}[action]
        rows=await query("UPDATE get_runs SET state=%s WHERE id=%s AND state IN ('running','paused') RETURNING id,state",(state,ident))
        if not rows:raise ValueError('Run is terminal or does not exist')
        work.set();return json_response(rows[0])
    async def workers(request):
        if request.method=='POST':
            body=request['body'];token=await operate(store.register_worker,body['name'])
            return json_response({'id':body['name'],'token':token},201)
        return json_response({'items':await query('SELECT id,hostname,version,revoked,heartbeat_at,resources,tuning FROM get_workers ORDER BY id')})
    async def acquisitions(request):
        if request.method=='POST':
            body=request['body'];return json_response(await operate(acquisition.queue,body.get('count',20000000),body.get('benchmark',True)),202)
        return json_response({'items':await query('SELECT * FROM get_acquisitions ORDER BY created_at DESC LIMIT 100')})
    async def artifacts(request):
        if request.method=='GET':return json_response({'items':await query('SELECT * FROM get_artifacts ORDER BY created_at DESC LIMIT 100')})
        import tempfile
        destination=root/'artifacts';destination.mkdir(exist_ok=True)
        fd,name=tempfile.mkstemp(prefix='.upload-',dir=destination)
        try:
            digest=hashlib.sha256();size=0;header=bytearray()
            with os.fdopen(fd,'wb') as output:
                async for block in request.content.iter_chunked(65536):
                    size+=len(block)
                    if size>deploy.MAX_ARTIFACT:raise ValueError('Artifact exceeds 32 MiB')
                    if len(header)<20:header.extend(block[:20-len(header)])
                    output.write(block);digest.update(block)
                output.flush();os.fsync(output.fileno())
            deploy.validate_elf(header)
            checksum=digest.hexdigest();target=destination/(checksum+'.elf')
            os.replace(name,target)
            return json_response(await operate(deploy.register_artifact,checksum,size),201)
        finally:Path(name).unlink(missing_ok=True)
    async def deployments(request):
        if request.method=='POST':
            body=request['body']
            return json_response(await operate(deploy.queue,body.get('sha256'),body.get('worker_ids'),body.get('parallelism',2),body.get('request_id')),202)
        if 'id' in request.match_info:
            ident=UUID(request.match_info['id'])
            item=await query('SELECT * FROM get_deployments WHERE id=%s',(ident,),True)
            if not item:raise web.HTTPNotFound()
            item['workers']=await query('SELECT * FROM get_deployment_targets WHERE deployment_id=%s ORDER BY worker_id',(ident,))
            return json_response(item)
        return json_response({'items':await query('SELECT * FROM get_deployments ORDER BY created_at DESC LIMIT 100')})
    async def deploy_hosts(request):
        return json_response({'items':await query('SELECT worker_id,host(private_ip) AS private_ip,enabled FROM get_deploy_hosts ORDER BY worker_id')})

    async def tune_worker(request):
        value=request['body'].get('max_concurrency')
        if type(value) is not int or value not in (32,64,128,256,512,1024,2048,4096,8192):raise ValueError('Unsupported concurrency ceiling')
        row=await query('UPDATE get_workers SET tuning=%s::jsonb WHERE id=%s AND NOT revoked RETURNING id,tuning',(json.dumps({'max_concurrency':value}),request.match_info['id']),True)
        if not row:raise web.HTTPNotFound()
        return json_response(row)

    async def revoke(request):
        await query('UPDATE get_workers SET revoked=true WHERE id=%s RETURNING id',(request.match_info['id'],))
        return json_response({'revoked':True})
    async def agent(request):
        owner=request['worker'];action=request.match_info['action'];body=request['body']
        protocol=3 if request.path.startswith('/api/v3/') else 2
        if action in ('blocks-submit','submit') and ingest_url:
            from aiohttp import ClientSession,ClientTimeout
            async with ClientSession(timeout=ClientTimeout(total=30)) as session:
                async with session.post(ingest_url+request.path,json=body,headers={'Authorization':request.headers['Authorization']}) as response:
                    data=await response.read()
                    return web.Response(body=data,status=response.status,headers={'Content-Type':'application/json','Cache-Control':'no-store',**({'Retry-After':response.headers['Retry-After']} if response.headers.get('Retry-After') else {})})
        if action in ('blocks-submit','submit'):
            from .ingestion import admit_request
            started=time.perf_counter();response=await operate(admit_request,root,owner,action,body,protocol)
            if response.get('overloaded'):return web.json_response(response,status=503,headers={'Retry-After':'2'})
            work.set();return json_response(dict(response,controller_submit_ms=(time.perf_counter()-started)*1000))
        if action=='collection-claim':
            return json_response({'job':await operate(collection.claim,owner)})
        if action=='collection-heartbeat':
            return json_response({'renewed':await operate(collection.heartbeat,owner,int(body['id']),int(body['generation']))})
        if action=='collection-submit':
            return json_response(await operate(collection.submit,owner,body))
        if action=='blocks-claim':
            credit=await operate(pipeline.admission_credit,root) if await operate(pipeline.enabled,owner) else {'credit':4096,'reason':'legacy'}
            return json_response({'block':await operate(blocks.claim,owner,body.get('known',[])) if credit['credit']>0 and credit['reason']!='disk_soft' else None,'admission':credit,'pipeline_version':3 if await operate(pipeline.enabled,owner) else 2})
        if action=='blocks-heartbeat':
            renewed=await operate(blocks.heartbeat,owner,body.get('leases',[]),body.get('resources',{}))
            tuning=await query('SELECT tuning FROM get_workers WHERE id=%s',(owner,),True)
            credit=await operate(pipeline.admission_credit,root) if await operate(pipeline.enabled,owner) else {'credit':4096,'reason':'legacy'}
            return json_response({'renewed':renewed,'tuning':tuning['tuning'],'admission':credit,'pipeline_version':3 if await operate(pipeline.enabled,owner) else 2})
        if action=='blocks-submit':
            return json_response(await operate(blocks.submit,owner,body['block_id'],int(body['generation']),body['results']))
        if action=='blocks-complete':
            return json_response(await operate(blocks.complete,owner,body['block_id'],int(body['generation'])))
        if action=='claim':
            capacity=int(body['capacity']);targets=await operate(store.claim,owner,capacity,body.get('retry_capacity'))
            if not targets:
                work.clear();targets=await operate(store.claim,owner,capacity,body.get('retry_capacity'))
                if not targets:
                    with suppress(TimeoutError):await asyncio.wait_for(work.wait(),2)
                    targets=await operate(store.claim,owner,capacity,body.get('retry_capacity'))
            return json_response({'targets':targets})
        if action=='heartbeat':
            renewed=await operate(store.heartbeat,owner,body.get('leases',[]),body.get('resources',{}))
            tuning=await query('SELECT tuning FROM get_workers WHERE id=%s',(owner,),True)
            return json_response({'renewed':renewed,'tuning':tuning['tuning']})
        if action=='submit':
            started=time.perf_counter();ids=await operate(store.submit,owner,body['results'],protocol,body.get('run_id'));work.set()
            return json_response({'persisted':ids,'controller_submit_ms':(time.perf_counter()-started)*1000})
        raise web.HTTPNotFound()
    async def results(request):
        cursor=int(request.query.get('cursor','0'));params=[cursor];where='t.id>%s'
        for key,column in [('run','t.run_id'),('dataset','t.dataset_id')]:
            if request.query.get(key):where+=' AND '+column+'=%s';params.append(UUID(request.query[key]))
        if request.query.get('outcome'):where+=' AND r.outcome=%s';params.append(request.query['outcome'])
        if request.query.get('cms'):where+=" AND coalesce(r.cms->>'verdict','unknown')=%s";params.append(request.query['cms'])
        if request.query.get('status'):where+=' AND r.status_code=%s';params.append(int(request.query['status']))
        rows=await query('''SELECT t.id,t.run_id,t.dataset_id,d.host,r.* FROM get_results r
            JOIN get_tasks t ON t.id=r.task_id JOIN get_domains d ON d.id=t.domain_id
            WHERE '''+where+' ORDER BY t.id LIMIT 101',tuple(params))
        return json_response({'items':rows[:100],'has_more':len(rows)>100,'next_cursor':rows[99]['id'] if len(rows)>100 else None,'retention':{'hot_seconds':1800,'archive_endpoint':'/api/v2/result-archives'} if await operate(pipeline.enabled) else None})
    async def result_archives(request):
        after=request.query.get('before')
        if after:
            parsed=datetime.fromisoformat(after)
            if parsed.tzinfo is None:raise ValueError('Archive cursor requires timezone')
        rows=await query("SELECT * FROM (SELECT id,state,metadata,receipt,error,created_at,verified_at FROM get_pipeline_archives UNION ALL SELECT id,state,metadata||jsonb_build_object('kind',kind,'rows',archived_rows,'dataset_id',dataset_id),receipt,error,created_at,verified_at FROM get_storage_archives) a WHERE (%s::timestamptz IS NULL OR created_at<%s::timestamptz) ORDER BY created_at DESC LIMIT 101",(after,after))
        return json_response({'items':rows[:100],'has_more':len(rows)>100,'next_before':rows[99]['created_at'] if len(rows)>100 else None})
    archive_slots=asyncio.Semaphore(2)
    async def archive_download(request):
        from s3_datasets import restore
        import tempfile
        row=await query("SELECT receipt FROM get_pipeline_archives WHERE id=%s AND state='verified' UNION ALL SELECT receipt FROM get_storage_archives WHERE id=%s AND state IN ('verified','compacted')",(UUID(request.match_info['id']),UUID(request.match_info['id'])),True)
        if not row:raise web.HTTPNotFound()
        async with archive_slots:
            with tempfile.TemporaryDirectory(prefix='verified-results-',dir=root) as folder:
                path=Path(folder)/'results.jsonl.gz'
                await asyncio.to_thread(restore,row['receipt'],path)
                response=web.StreamResponse(headers={'Content-Type':'application/gzip','Content-Disposition':'attachment; filename="results.jsonl.gz"'})
                await response.prepare(request)
                with path.open('rb') as stream:
                    while chunk:=await asyncio.to_thread(stream.read,1024*1024):await response.write(chunk)
                await response.write_eof();return response
    async def replay_projection(request):
        ids=request['body'].get('event_ids')
        if not isinstance(ids,list) or not 1<=len(ids)<=1000 or any(type(x) is not int or x<1 for x in ids):raise ValueError('Choose1..1000 quarantined event IDs')
        from .journal import replay
        rows=await operate(replay,ids)
        return json_response({'requeued':[r['id'] for r in rows]})
    async def export(request):
        run=UUID(request.query['run']);kind=request.query.get('format','txt')
        if kind not in ('txt','csv'):raise ValueError('Invalid export format')
        response=web.StreamResponse(headers={'Content-Type':'text/plain; charset=utf-8' if kind=='txt' else 'text/csv; charset=utf-8','Content-Disposition':'attachment; filename="get-results.'+kind+'"'})
        await response.prepare(request)
        import csv,io
        if kind=='csv':await response.write(b'dataset_id,host,status_code,outcome,final_url,total_ms,wordpress_verdict,wordpress_evidence\n')
        cursor=0
        while True:
            rows=await query('''SELECT t.id,t.dataset_id,d.host,r.status_code,r.outcome,r.final_url,r.timings,r.cms FROM get_tasks t
                JOIN get_results r ON r.task_id=t.id JOIN get_domains d ON d.id=t.domain_id
                WHERE t.run_id=%s AND t.id>%s ORDER BY t.id LIMIT 1000''',(run,cursor))
            if not rows:break
            text=io.StringIO();writer=csv.writer(text)
            for row in rows:
                if kind=='txt':text.write(row['host']+'\n')
                else:writer.writerow([row['dataset_id'],row['host'],row['status_code'],row['outcome'],row['final_url'],row['timings'].get('total_ms'),row['cms'].get('verdict','unknown'),json.dumps(row['cms'].get('evidence',[]))])
            await response.write(text.getvalue().encode());cursor=rows[-1]['id']
        await response.write_eof();return response
    async def health(request):
        try:
            await asyncio.wait_for(query('SELECT 1 AS ready',(),True),2)
            return json_response({'status':'ready','reader_version':__import__('get_control.receipt_ledger',fromlist=['READER_VERSION']).READER_VERSION,'checked_at':datetime.now().astimezone().isoformat()})
        except Exception:
            return json_response({'status':'unavailable','error':'Database control connection unavailable'},503)
    async def metrics(request):
        states=await queue_snapshot.get(lambda:query("""SELECT state,sum(count)::bigint AS count FROM (
            SELECT t.state,count(*) AS count FROM get_tasks t JOIN get_runs r ON r.id=t.run_id
            WHERE t.state IN ('ready','leased') AND coalesce(r.policy->>'dispatch','tasks')!='dataset_blocks' GROUP BY t.state
            UNION ALL SELECT 'leased',sum(target_count-completed_count) FROM get_blocks WHERE state='leased'
            HAVING sum(target_count-completed_count)>0) q GROUP BY state"""))
        recent=await query("""SELECT coalesce(sum(persisted_terminal),0)::bigint AS classifications,
            coalesce(sum(http_responses),0)::bigint AS http_responses,
            coalesce(sum(temporary_attempts),0)::bigint AS retry_errors,NULL AS mean_total_ms
            FROM get_commit_seconds WHERE second>now()-interval '60 seconds'""",(),True)
        return json_response({'task_states':states,'last_60_seconds':recent,'pipeline':await pipeline_snapshot.get(lambda:operate(pipeline.status)),'wordpress_live':await query('SELECT * FROM get_wordpress_live_progress WHERE id=1',(),True),'wordpress_campaign':await query('SELECT * FROM get_wp_campaign WHERE id=1',(),True),'wordpress_corpora':await query('SELECT c.*,r.state AS run_state,coalesce(p.persisted_terminal,0) AS completed,coalesce((SELECT sum(b.completed_count) FROM get_blocks b WHERE b.run_id=c.run_id),0) AS durable_completed FROM get_wp_campaign_corpora c LEFT JOIN get_runs r ON r.id=c.run_id LEFT JOIN get_run_commits p ON p.run_id=c.run_id ORDER BY c.id DESC LIMIT 3'),'collection_workers':await query("SELECT owner,kind,state,count(*) AS sources,max(updated_at) AS updated_at FROM get_collection_jobs WHERE state='leased' AND expires_at>now() GROUP BY owner,kind,state"),'collection_mode':await query('SELECT enabled FROM get_collection_config WHERE id=1',(),True),'wordpress_backup':await query('SELECT source_id,mode,state,domains,bytes,receipt,error,last_success_at,updated_at FROM get_wordpress_backup WHERE id=1',(),True),'control_stages':{k:{'calls':v['calls'],'total_ms':v['total_ms'],'p95_ms':sorted(v['samples'])[int((len(v['samples'])-1)*.95)]} for k,v in stages.items()}})

    async def run_metrics(request):
        ident=UUID(request.match_info['id'])
        totals=await query('SELECT * FROM get_run_commits WHERE run_id=%s',(ident,),True)
        buckets=await query("SELECT second,persisted_terminal,http_responses FROM get_commit_seconds WHERE run_id=%s AND second>now()-interval '60 seconds' ORDER BY second",(ident,))
        return json_response({'run_id':ident,'totals':totals,'seconds':buckets})

    async def benchmark_reports(request):
        directory=Path(os.environ.get('GET_BENCHMARK_DIR',str(root/'benchmarks')))
        ident=request.match_info.get('id')
        path=directory/(str(UUID(ident))+'.json' if ident else 'index.json')
        if not path.exists():
            if ident:raise web.HTTPNotFound()
            return json_response({'items':[]})
        return json_response(json.loads(await asyncio.to_thread(path.read_text)))

    async def lifecycle(app):
        from concurrent.futures import ThreadPoolExecutor
        executor=ThreadPoolExecutor(max_workers=32,thread_name_prefix='get-db')
        asyncio.get_running_loop().set_default_executor(executor)
        async def pump():
            recovery=await query("SELECT id FROM get_datasets WHERE state='importing'")
            for row in recovery:enqueue_import(row['id'])
            next_maintenance=0
            while True:
                try:
                    count=await operate(store.produce,25000,500000,producer_budgets,200000)
                    if time.monotonic()>=next_maintenance:
                        await operate(store.maintenance);next_maintenance=time.monotonic()+1
                    if count:work.set()
                    await asyncio.sleep(.005 if count else .25)
                except Exception:
                    app.logger.exception('GET queue maintenance failed');await asyncio.sleep(2)
        task=asyncio.create_task(pump());yield
        task.cancel()
        for job in jobs.values():job.cancel()
        pending=[task,*jobs.values()]
        if queue_snapshot.task:
            queue_snapshot.task.cancel();pending.append(queue_snapshot.task)
        await asyncio.gather(*pending,return_exceptions=True)
        executor.shutdown(wait=False,cancel_futures=True)
    app=web.Application(middlewares=[auth],client_max_size=16*1024**3)
    app['schema_initialized']=schema_initialized
    app.cleanup_ctx.append(lifecycle)
    for method,path,handler in [
        ('GET','/api/v2/acquisitions',acquisitions),('POST','/api/v2/acquisitions',acquisitions),
        ('GET','/api/v2/artifacts',artifacts),('POST','/api/v2/artifacts/upload',artifacts),
        ('GET','/api/v2/deployments/hosts',deploy_hosts),('GET','/api/v2/deployments',deployments),('POST','/api/v2/deployments',deployments),('GET','/api/v2/deployments/{id}',deployments),
        ('GET','/api/v2/benchmarks',benchmark_reports),('GET','/api/v2/benchmarks/{id}',benchmark_reports),('GET','/api/v2/datasets',datasets),('POST','/api/v2/datasets/upload',upload),
        ('POST','/api/v2/datasets/{id}/import',start_import),
        ('GET','/api/v2/commoncrawl/collections',cc_collections),('POST','/api/v2/datasets/commoncrawl',create_cc),
        ('POST','/api/v2/datasets/crtsh',create_ct),
        ('GET','/api/v2/datasets/ctlogs',ct_logs),('POST','/api/v2/datasets/ctbulk',create_ctbulk),
        ('GET','/api/v2/datasets/s3',aws_datasets),('POST','/api/v2/datasets/s3',import_aws_dataset),
        ('GET','/api/v2/runs/{id}/metrics',run_metrics),('GET','/api/v2/runs',runs),('POST','/api/v2/runs',runs),('POST','/api/v2/runs/{id}/control',control_run),
        ('GET','/api/v2/workers',workers),('POST','/api/v2/workers',workers),('POST','/api/v2/workers/{id}/revoke',revoke),('POST','/api/v2/workers/{id}/tuning',tune_worker),
        ('POST','/api/v3/agent/{action}',agent),('POST','/api/v2/agent/{action}',agent),('GET','/api/v2/result-archives',result_archives),('GET','/api/v2/result-archives/{id}/download',archive_download),('POST','/api/v2/pipeline/replay',replay_projection),('GET','/api/v2/results',results),('GET','/api/v2/results/export',export),('GET','/api/v2/health',health),('GET','/api/v2/metrics',metrics)]:
        app.router.add_route(method,path,handler)
    from .snapshots import attach
    attach(app,pool,root,storage)
    from .plugins import attach as attach_plugins
    attach_plugins(app,pool)
    from .plugin_search import attach as attach_plugin_search
    attach_plugin_search(app,pool)
    from .wordpress_live import attach as attach_wordpress_live
    attach_wordpress_live(app,pool)
    return app


def main():
    import argparse
    from psycopg_pool import ConnectionPool
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--host',action='append',help='Repeat to bind loopback and the private worker interface');parser.add_argument('--port',type=int,default=3510)
    parser.add_argument('--data-dir',type=Path,default=Path('data/get-datasets'));parser.add_argument('--init',action='store_true')
    args=parser.parse_args()
    pool_max=int(os.environ.get('GET_DB_POOL_MAX',str(max(4,min(32,(os.cpu_count() or 2)*2)))))
    if not 4<=pool_max<=64:raise ValueError('GET_DB_POOL_MAX must be 4..64')
    with ConnectionPool(os.environ['GET_DATABASE_URL'],min_size=2,max_size=pool_max,kwargs={'autocommit':True}) as pool, ConnectionPool(os.environ['GET_DATABASE_URL'],min_size=2,max_size=4,kwargs={'autocommit':True}) as leases, ConnectionPool(os.environ['GET_DATABASE_URL'],min_size=1,max_size=4,kwargs={'autocommit':True}) as control, concurrent.futures.ThreadPoolExecutor(max_workers=6,thread_name_prefix='control-query') as control_threads, concurrent.futures.ThreadPoolExecutor(max_workers=6,thread_name_prefix='lease-operation') as lease_threads:
        pool.wait()
        if args.init:
            from .schema import initialize
            with pool.connection() as db:initialize(db)
        with pool.connection() as db:
            from .receipt_ledger import reader_guard
            reader_guard(db)
            if db.execute('SELECT enabled FROM get_journal_config WHERE id=1').fetchone()[0]:
                from .journal import ensure_windows
                ensure_windows(db)
        app=application(pool,args.data_dir,os.environ['INTERNET_MAP_V2_KEY'],ingest.Storage(os.environ.get('GET_DATASET_STORAGE','s3')),schema_initialized=args.init,lease_pool=leases,ingest_url=os.environ.get('GET_INGEST_URL'),control_pool=control,control_executor=control_threads,lease_executor=lease_threads)
        web.run_app(app,host=args.host or ['127.0.0.1'],port=args.port,access_log=None)


if __name__=='__main__':main()
