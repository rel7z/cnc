"""Run the actual control plane against an isolated validation schema, never production."""
import argparse
import json
import os
from pathlib import Path
import secrets
from uuid import uuid4
import psycopg
from psycopg_pool import ConnectionPool
from aiohttp import web
from get_control import ingest,store
from get_control.server import application

p=argparse.ArgumentParser(description=__doc__)
p.add_argument('--directory',type=Path,required=True);p.add_argument('--count',type=int,default=60000)
p.add_argument('--host',required=True);p.add_argument('--port',type=int,default=13511);p.add_argument('--workers',type=int,default=1)
a=p.parse_args()
if not 1<=a.count<=1000000 or not 1<=a.workers<=7:raise ValueError('Invalid validation bounds')
a.directory.mkdir(parents=True,exist_ok=True);os.chmod(a.directory,0o700)
config_path=a.directory/'private.json'
dsn=os.environ['GET_TEST_DSN']
if config_path.exists():config=json.loads(config_path.read_text())
else:
 with psycopg.connect(dsn,autocommit=True) as db:
  if db.execute('SELECT current_database()').fetchone()[0]!='get_wp_validation':raise ValueError('Requires get_wp_validation database')
  schema='block_live_'+uuid4().hex
  db.execute('CREATE SCHEMA '+schema);db.execute('SET search_path TO '+schema)
  db.execute(Path('get_control/schema.sql').read_text())
  dataset=uuid4();source=a.directory/'fixture-domains.txt'
  source.write_text(''.join('h'+str(i)+'.bench.invalid\n' for i in range(a.count)))
  db.execute("INSERT INTO get_datasets(id,name,source_type,state) VALUES (%s,'Owned loopback TLS fixture','txt','importing')",(dataset,))
  ingest.import_file(db,dataset,source,'txt');db.execute("UPDATE get_datasets SET state='ready'")
  workers={}
  for i in range(1,a.workers+1):
   name='live-block-worker-'+str(i);token=store.register_worker(db,name);workers[name]=token
   env=a.directory/('worker-'+str(i)+'.env')
   env.write_text('GET_REAL_SERVER_TEST=1\nGET_LIVE_CONTROLLER=http://'+a.host+':'+str(a.port)+'\nGET_WORKER_TOKEN='+token+'\nGET_LIVE_COUNT='+str(a.count)+'\nGET_LIVE_CONCURRENCY=128\n')
   env.chmod(0o600)
  config={'schema':schema,'dataset_id':str(dataset),'admin_key':secrets.token_urlsafe(40),'workers':workers,'count':a.count,'origin':'http://127.0.0.1:'+str(a.port)}
  config_path.write_text(json.dumps(config));config_path.chmod(0o600)
with psycopg.connect(dsn,autocommit=True) as db:
 if db.execute('SELECT current_database()').fetchone()[0]!='get_wp_validation':raise ValueError('Requires get_wp_validation database')
with ConnectionPool(dsn,min_size=4,max_size=8,kwargs={'autocommit':True,'options':'-c search_path='+config['schema']}) as pool:
 pool.wait();app=application(pool,a.directory,config['admin_key'],ingest.Storage('local'))
 web.run_app(app,host=['127.0.0.1',a.host],port=a.port,access_log=None)
