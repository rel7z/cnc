"""Replay-only capacity gate in an isolated validation schema; never sends GETs."""
import argparse,asyncio,json,os,signal,statistics,subprocess,sys,tempfile,time
from pathlib import Path
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))


def main():
 import psycopg
 from psycopg.conninfo import make_conninfo
 from get_control import blocks,store,projection
 p=argparse.ArgumentParser();p.add_argument('--trace',action='store_true');p.add_argument('--seconds',type=int,default=30);p.add_argument('--rate',type=int,default=5000);p.add_argument('--burst',type=int,default=0);p.add_argument('--burst-seconds',type=int,default=300);p.add_argument('--dsn',default=os.environ.get('GET_TEST_DSN'));a=p.parse_args()
 if not a.dsn:raise ValueError('GET_TEST_DSN is required; production DSN is never selected implicitly')
 if not 1<=a.seconds<=3600 or not 1<=a.rate<=20000:raise ValueError('Invalid benchmark bounds')
 schema='pipeline_bench_'+uuid4().hex;directory=Path(tempfile.mkdtemp(prefix='pipeline-bench-'));children=[];passed=False
 with psycopg.connect(a.dsn,autocommit=True) as db:
  if db.execute('SELECT current_database()').fetchone()[0]!='get_wp_validation':raise ValueError('This benchmark requires the isolated get_wp_validation database')
  db.execute('CREATE SCHEMA '+schema);db.execute('SET search_path TO '+schema);db.execute(Path('get_control/schema.sql').read_text())
  db.execute('UPDATE get_pipeline_config SET enabled=true,soft_free_gib=1,hard_free_gib=1')
  count=max(400000,a.seconds*a.rate+(a.burst*a.burst_seconds if a.burst else 0)+8192)
  dataset=uuid4();db.execute("INSERT INTO get_datasets(id,name,source_type,state) VALUES(%s,'isolated pipeline benchmark','legacy','ready')",(dataset,))
  print(json.dumps({'phase':'seed','schema':schema,'targets':count,'directory':str(directory)}),flush=True)
  db.execute("INSERT INTO get_domains(host) SELECT 'h'||n||'.bench.example.org' FROM generate_series(1,%s) n",(count,))
  db.execute('INSERT INTO get_dataset_domains(dataset_id,domain_id) SELECT %s,id FROM get_domains ORDER BY id',(dataset,))
  db.execute('ANALYZE get_domains');db.execute('ANALYZE get_dataset_domains')
  tokens={f'bench-{n}':store.register_worker(db,f'bench-{n}') for n in range(8)}
  run=blocks.create_run(db,'isolated durable replay',[dataset],list(tokens),size=50000)
  childenv=dict(os.environ,GET_PIPELINE_TRACE_SQL='1' if a.trace else '',GET_DATABASE_URL=make_conninfo(a.dsn,options='-c search_path='+schema),PYTHONPATH=str(Path.cwd()))
  logfile=(directory/'services.log').open('w')
  # Use the exact admission application on a separate loopback fixture port.
  code="from psycopg_pool import ConnectionPool;from aiohttp import web;from pathlib import Path;import os;from get_control.ingestion import application;pool=ConnectionPool(os.environ['GET_DATABASE_URL'],min_size=2,max_size=8,kwargs={'autocommit':True});pool.wait();web.run_app(application(pool,Path('/var/lib/internet-map')),host='127.0.0.1',port=3512,access_log=None)"
  children.append(subprocess.Popen([sys.executable,'-c',code],env=childenv,stdout=logfile,stderr=logfile))
  for n in range(4):children.append(subprocess.Popen([sys.executable,'-m','get_control.projection','--worker',str(n)],env=childenv,stdout=logfile,stderr=logfile))
  try:
   import socket
   for _ in range(100):
    try:
     with socket.create_connection(('127.0.0.1',3512),timeout=.2):break
    except OSError:time.sleep(.1)
   else:raise RuntimeError('Fixture admission did not start')
   latencies=[];heartbeats=[];sql_times={};received=0;errors=[];start=time.monotonic();total_duration=a.seconds+(a.burst_seconds if a.burst else 0)
   async def exercise():
    import aiohttp
    async def sender(owner,token):
     nonlocal received
     with psycopg.connect(childenv['GET_DATABASE_URL'],autocommit=True) as own:
      block=None;cursor=0;scheduled=time.monotonic()
      async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
       while time.monotonic()-start<total_duration:
        if block is None or cursor>=len(block['targets']):
         if block:blocks.complete(own,owner,block['id'],block['generation'])
         block=blocks.claim(own,owner,[]);cursor=0
         if block is None:break
        rate=a.rate if time.monotonic()-start<a.seconds else a.burst
        size=min(1024,max(1,rate//8),len(block['targets'])-cursor)
        selected=block['targets'][cursor:cursor+size];now=__import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat();results=[]
        for item in selected:
         verified=item['id']%5==0
         r={'task_id':item['id'],'generation':block['generation'],'attempt':1,'attempt_id':str(uuid4()),'observed_at':now,'outcome':'http_response','status_code':200,'final_url':'https://'+item['host']+'/', 'headers':{'Content-Type':'text/html','Server':'fixture'},'timings':{'total_ms':100},'bytes_read':12000,'cms':{'name':'wordpress','verdict':'verified' if verified else 'no_evidence','version':'wordpress-homepage-v1','complete':True,'evidence':['WordPress generator metadata'] if verified else []}}
         results.append(r)
        t=time.perf_counter()
        async with http.post('http://127.0.0.1:3512/api/v2/agent/blocks-submit',json={'block_id':block['id'],'generation':block['generation'],'results':results},headers={'Authorization':'Bearer '+token}) as response:
         answer=await response.json()
         if response.status!=200 or len(answer.get('persisted',[]))!=len(results):raise RuntimeError('Fixture admission rejected: '+str(answer))
        latencies.append((time.perf_counter()-t)*1000);received+=len(results);cursor+=size
        for sql,ms in answer.get('_sql_ms',[]):sql_times.setdefault(sql,[]).append(ms)
        scheduled+=len(results)/(rate/8)
        # Independent heartbeat is measured while projections/ingest run.
        t=time.perf_counter();blocks.heartbeat(own,owner,[{'id':block['id'],'generation':block['generation']}],{});heartbeats.append((time.perf_counter()-t)*1000)
        await asyncio.sleep(max(0,scheduled-time.monotonic()))
    async def report():
     while time.monotonic()-start<total_duration:
      await asyncio.sleep(10)
      row=db.execute("SELECT count(*),coalesce(max(extract(epoch FROM now()-received_at)),0) FROM get_pipeline_inbox WHERE state='ready'").fetchone()
      print(json.dumps({'phase':'replay','seconds':round(time.monotonic()-start,1),'accepted':received,'mean_per_second':round(received/max(1,time.monotonic()-start),1),'pending':row[0],'oldest_seconds':float(row[1])}),flush=True)
    tasks=[asyncio.create_task(sender(owner,token)) for owner,token in tokens.items()];reporter=asyncio.create_task(report())
    try:await asyncio.gather(*tasks)
    finally:reporter.cancel();await asyncio.gather(reporter,return_exceptions=True)
   asyncio.run(exercise());elapsed=time.monotonic()-start
   deadline=time.monotonic()+120
   while time.monotonic()<deadline and db.execute("SELECT 1 FROM get_pipeline_inbox WHERE state='ready' LIMIT 1").fetchone():time.sleep(.2)
   projection.aggregate(db)
   accepted=db.execute('SELECT count(*) FROM get_pipeline_receipts WHERE authoritative AND terminal').fetchone()[0]
   projected=db.execute('SELECT persisted_terminal FROM get_run_commits WHERE run_id=%s',(run,)).fetchone()[0]
   quarantine=db.execute("SELECT count(*) FROM get_pipeline_inbox WHERE state='quarantined'").fetchone()[0]
   def p95(xs):return sorted(xs)[max(0,int(len(xs)*.95)-1)] if xs else 0
   passed=accepted==projected==received and quarantine==0
   result={'phase':'finished','schema':schema,'seconds':elapsed,'accepted':accepted,'projected':projected,'per_second':received/max(1,elapsed),'ack_p95_ms':p95(latencies),'heartbeat_p95_ms':p95(heartbeats),'quarantined':quarantine,'correct':passed,'requested_rate':a.rate,'requested_seconds':a.seconds,'directory':str(directory)}
   (directory/'result.json').write_text(json.dumps(result));print(json.dumps(result),flush=True)
   if a.trace:print(json.dumps({'sql_profile':[{'sql':sql,'mean_ms':sum(values)/len(values),'max_ms':max(values),'total_ms':sum(values)} for sql,values in sorted(sql_times.items(),key=lambda pair:sum(pair[1]),reverse=True)[:12]]}),flush=True)
   if not passed:raise RuntimeError('Correctness gate failed')
  finally:
   for child in children:child.terminate()
   for child in children:
    try:child.wait(timeout=10)
    except subprocess.TimeoutExpired:child.kill();child.wait()
   logfile.close()
   if passed:db.execute('SET search_path TO public');db.execute('DROP SCHEMA '+schema+' CASCADE')

if __name__=='__main__':main()
