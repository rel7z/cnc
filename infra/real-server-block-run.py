"""Start/inspect a real-worker run only in the isolated loopback-fixture catalog."""
import argparse
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import urllib.request
import urllib.error
import psycopg

p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['start','status','report']);p.add_argument('--directory',type=Path,required=True);p.add_argument('--mode',choices=['tasks','blocks'],required=True);a=p.parse_args()
config=json.loads((a.directory/'private.json').read_text());record=a.directory/(a.mode+'-run.json')
def api(path,body=None):
 req=urllib.request.Request(config['origin']+'/api/v2/'+path,data=None if body is None else json.dumps(body).encode(),headers={'Authorization':'Bearer '+config['admin_key'],'Content-Type':'application/json'})
 with urllib.request.urlopen(req,timeout=30) as response:return json.load(response)
if a.action=='start':
 if record.exists():raise ValueError('Run already started; inspect its existing record')
 import time
 deadline=time.monotonic()+30
 while True:
  try:api('datasets');break
  except urllib.error.URLError:
   if time.monotonic()>=deadline:raise
   time.sleep(1)
 result=api('runs',{'name':'Real server '+a.mode+' fixture benchmark','datasets':[config['dataset_id']],'worker_ids':list(config['workers']),'dispatch':'dataset_blocks' if a.mode=='blocks' else 'tasks','block_size':50000})
 result.update(mode=a.mode,started_at=datetime.now(timezone.utc).isoformat());record.write_text(json.dumps(result));print(json.dumps(result))
else:
 run=json.loads(record.read_text());metrics=api('runs/'+run['id']+'/metrics');workers=api('workers')['items']
 with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True,options='-c search_path='+config['schema']) as db:
  if db.execute('SELECT current_database()').fetchone()[0]!='get_wp_validation':raise ValueError('Validation database required')
  state=db.execute('SELECT state FROM get_runs WHERE id=%s',(run['id'],)).fetchone()[0]
  blocks=db.execute('SELECT state,count(*),sum(target_count),sum(completed_count) FROM get_blocks WHERE run_id=%s GROUP BY state',(run['id'],)).fetchall()
  outcomes=[];seconds=[];integrity=None
  if a.action=='report':
   seconds=db.execute('SELECT second,persisted_terminal,http_responses FROM get_commit_seconds WHERE run_id=%s ORDER BY second',(run['id'],)).fetchall()
   row=db.execute("SELECT count(*),count(DISTINCT t.domain_id),count(*) FILTER(WHERE r.connected_ip='127.0.0.1'),min(r.received_at),max(r.received_at) FROM get_results r JOIN get_tasks t ON t.id=r.task_id WHERE t.run_id=%s",(run['id'],)).fetchone()
   integrity=dict(zip(['result_rows','unique_domains','loopback_connections','first_received_at','last_received_at'],row))
   outcomes=db.execute("SELECT r.outcome,count(*),count(*) FILTER(WHERE r.cms->>'verdict'='verified') FROM get_results r JOIN get_tasks t ON t.id=r.task_id WHERE t.run_id=%s GROUP BY r.outcome",(run['id'],)).fetchall()
 report={'run':run,'state':state,'totals':metrics['totals'],'blocks':blocks,'workers':[{k:w.get(k) for k in ['id','heartbeat_at','resources']} for w in workers],'outcomes':outcomes,'seconds':seconds,'integrity':integrity}
 print(json.dumps(report,default=str))
 if a.action=='report':(a.directory/(a.mode+'-controller-report.json')).write_text(json.dumps(report,default=str,indent=2))
