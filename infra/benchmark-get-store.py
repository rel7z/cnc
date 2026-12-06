"""Synthetic durable-store ceiling, explicitly not public-internet scan throughput."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
import json
from pathlib import Path
import sys
import time
from uuid import uuid4


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--output',type=Path,required=True);p.add_argument('--count',type=int,default=50000);a=p.parse_args()
    if not 1<=a.count<=200000:raise ValueError('Expected 1..200000 fixture results')
    sys.path.insert(0,'/opt/internet-map')
    import psycopg
    from get_control import store
    schema='synthetic_'+uuid4().hex
    dsn='dbname=get_wp_validation user=internet-map host=/var/run/postgresql'
    with psycopg.connect(dsn,autocommit=True) as db:
        db.execute('CREATE SCHEMA '+schema);db.execute('SET search_path TO '+schema)
        try:
            db.execute(Path('/opt/internet-map/get_control/schema.sql').read_text())
            dataset=uuid4();db.execute("INSERT INTO get_datasets(id,name,source_type,state,unique_domains) VALUES (%s,'SYNTHETIC DB ONLY','txt','ready',%s)",(dataset,a.count))
            db.execute("INSERT INTO get_domains(host) SELECT 'fixture-'||i||'.example.org' FROM generate_series(1,%s) i",(a.count,))
            db.execute('INSERT INTO get_dataset_domains(dataset_id,domain_id) SELECT %s,id FROM get_domains',(dataset,))
            run=store.create_run(db,'SYNTHETIC NO NETWORK',[dataset])
            budgets={};start=time.monotonic()
            while store.produce(db,10000,300000,budgets):pass
            produced_seconds=time.monotonic()-start
            for i in range(4):store.register_worker(db,'fixture-'+str(i))
            def worker(i):
                total=0
                with psycopg.connect(dsn,autocommit=True,options='-c search_path='+schema) as connection:
                    while tasks:=store.claim(connection,'fixture-'+str(i),256):
                        results=[{'task_id':t['id'],'generation':t['generation'],'attempt_id':str(uuid4()),'outcome':'http_response','status_code':200,'observed_at':datetime.now(timezone.utc).isoformat(),'headers':{},'timings':{'total_ms':1},'cms':{'name':'wordpress','verdict':'no_evidence','version':'wordpress-homepage-v1','complete':True,'evidence':[]}} for t in tasks]
                        store.submit(connection,'fixture-'+str(i),results);total+=len(results)
                return total
            started=time.monotonic()
            with ThreadPoolExecutor(max_workers=4) as pool:counts=list(pool.map(worker,range(4)))
            elapsed=time.monotonic()-started
            terminal=db.execute('SELECT persisted_terminal FROM get_run_commits WHERE run_id=%s',(run,)).fetchone()[0]
            assert sum(counts)==terminal==a.count
            report={'scope':'Synthetic PostgreSQL store test only. No DNS, HTTP, Go agents, or public-internet throughput.','fixture_results':a.count,'producer_seconds':produced_seconds,'producer_rows_per_second':a.count/produced_seconds,'submit_seconds':elapsed,'committed_fixture_rows_per_second':a.count/elapsed,'worker_counts':counts,'durability':'normal PostgreSQL commit, production store code, isolated validation database/schema'}
            a.output.write_text(json.dumps(report,indent=2)+'\n');print(json.dumps(report),flush=True)
        finally:db.execute('DROP SCHEMA '+schema+' CASCADE')


if __name__=='__main__':main()
