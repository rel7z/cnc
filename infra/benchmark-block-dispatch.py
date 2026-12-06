#!/usr/bin/env python3
"""Offline dispatch comparison: isolated schema, synthetic results, no website requests."""
import argparse
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import tempfile
import time
from uuid import uuid4
import psycopg
from get_control import blocks,ingest,store


class TimedDB:
 def __init__(self,db):self.db=db;self.timings={}
 def __getattr__(self,name):return getattr(self.db,name)
 def execute(self,sql,*args,**kwargs):
  started=time.perf_counter()
  try:return self.db.execute(sql,*args,**kwargs)
  finally:
   key=' '.join(sql.split())[:120];self.timings[key]=self.timings.get(key,0)+time.perf_counter()-started


def benchmark(dsn,count,profile=False):
 schema='block_bench_'+uuid4().hex
 with psycopg.connect(dsn,autocommit=True) as db,tempfile.TemporaryDirectory() as folder:
  if profile:db=TimedDB(db)
  db.execute('CREATE SCHEMA '+schema);db.execute('SET search_path TO '+schema)
  try:
   db.execute(Path('get_control/schema.sql').read_text());dataset=uuid4()
   db.execute("INSERT INTO get_datasets(id,name,source_type,state) VALUES (%s,'fixture','txt','importing')",(dataset,))
   path=Path(folder)/'domains.txt';path.write_text(''.join(f'host{i}.example.org\n' for i in range(count)))
   ingest.import_file(db,dataset,path,'txt');db.execute("UPDATE get_datasets SET state='ready'");store.register_worker(db,'fixture')
   reports=[]
   for mode in ['tasks','dataset_blocks']:
    create=blocks.create_run if mode=='dataset_blocks' else store.create_run
    run=create(db,mode,[dataset])
    if profile:db.timings.clear()
    started=time.perf_counter();claims=0;total=0
    if mode=='tasks':
     while store.produce(db):pass
    while total<count:
     claims+=1
     if mode=='tasks':targets=store.claim(db,'fixture',1024)
     else:
      block=blocks.claim(db,'fixture');targets=block['targets']
     for offset in range(0,len(targets),1024):
      results=[dict(task_id=t['id'],generation=t.get('generation',1),attempt=t.get('attempt',1),attempt_id=str(uuid4()),observed_at=datetime.now(timezone.utc).isoformat(),outcome='http_response',status_code=200) for t in targets[offset:offset+1024]]
      if mode=='tasks':store.submit(db,'fixture',results)
      else:blocks.submit(db,'fixture',block['id'],block['generation'],results)
     total+=len(targets)
     if mode=='dataset_blocks':assert blocks.complete(db,'fixture',block['id'],block['generation'])['complete']
    elapsed=time.perf_counter()-started
    committed=db.execute('SELECT persisted_terminal FROM get_run_commits WHERE run_id=%s',(run,)).fetchone()[0]
    assert committed==count
    reports.append(dict(mode=mode,rows=count,seconds=round(elapsed,3),persisted_per_second=round(count/elapsed,1),claims=claims,domain_lease_heartbeat_entries=count if mode=='tasks' else 0))
    if profile:reports[-1]['sql_seconds']=sorted(db.timings.items(),key=lambda item:-item[1])[:10]
   return {'kind':'synthetic-controller-only','website_requests':0,'reports':reports}
  finally:db.execute('DROP SCHEMA '+schema+' CASCADE')

if __name__=='__main__':
 parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--count',type=int,default=10000);parser.add_argument('--profile',action='store_true');args=parser.parse_args()
 if not 1<=args.count<=100000:parser.error('count must be 1..100000')
 print(json.dumps(benchmark(os.environ['GET_TEST_DSN'],args.count,args.profile),indent=2))
