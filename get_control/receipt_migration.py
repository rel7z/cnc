"""Bounded verified S3 backfill. No legacy identity is pruned before restore checks."""
import gzip,json,os
from pathlib import Path
from uuid import UUID,uuid4
from . import receipt_ledger as ledger
from .storage_retention import ownership
from s3_datasets import client,upload,restore

SCHEMA='''
CREATE TABLE IF NOT EXISTS get_receipt_archives (
 id uuid PRIMARY KEY,source text NOT NULL CHECK(source IN ('legacy','pipeline')),
 state text NOT NULL DEFAULT 'pending',keys jsonb NOT NULL DEFAULT '[]',
 receipt jsonb,rows bigint NOT NULL DEFAULT 0,error text,
 created_at timestamptz NOT NULL DEFAULT now(),verified_at timestamptz,committed_at timestamptz
);
CREATE INDEX IF NOT EXISTS get_receipt_archive_pending ON get_receipt_archives(created_at) WHERE state='pending';
'''
TRANSIENT="('dns_temporary','timeout','transport','rate_limited')"


def activate(db,readers,guard_verified=False):
    required={'controller','ingest','archive','cleanup',*('projector-'+str(i) for i in range(4))}
    if not guard_verified or not required<=set(readers) or any(v<ledger.READER_VERSION for v in readers.values()):
        raise RuntimeError('All readers and the persistent rollback guard must be verified before cutover')
    ledger.reader_guard(db)
    if db.execute('SELECT hot_seconds FROM get_pipeline_config WHERE id=1').fetchone()[0]<1800:
        raise RuntimeError('Journal detail retention must be at least 30 minutes before cutover')
    from . import journal
    journal.ensure_windows(db)
    with db.transaction():
        for (run,) in db.execute('SELECT id FROM get_runs ORDER BY id').fetchall():ledger.ensure_partition(db,run)
        db.execute('SELECT id FROM get_receipt_control WHERE id=1 FOR UPDATE').fetchone()
        db.execute('UPDATE get_receipt_control SET writer=\'compact\',minimum_reader=greatest(minimum_reader,%s) WHERE id=1',(ledger.READER_VERSION,))
        db.execute('UPDATE get_journal_config SET enabled=true WHERE id=1')


def events(db,source,keys=None,limit=1024):
    if source not in ('legacy','pipeline'):raise ValueError('Unknown receipt source')
    table='get_attempt_receipts' if source=='legacy' else 'get_pipeline_receipts'
    where='WHERE a.attempt_id=ANY(%s::uuid[])' if keys else ''
    if source=='pipeline':
        query="SELECT json_build_object('source','pipeline','run_id',a.run_id,'domain_id',a.domain_id,'terminal',a.terminal,'receipt',row_to_json(a)) FROM "+table+' a '+where+' ORDER BY a.run_id,a.attempt_id'
    else:
        query="SELECT json_build_object('source','legacy','run_id',t.run_id,'domain_id',t.domain_id,'terminal',a.outcome NOT IN "+TRANSIENT+" OR (t.state='failed' AND t.generation=a.generation),'receipt',row_to_json(a)) FROM "+table+' a JOIN get_tasks t ON t.id=a.task_id '+where+' ORDER BY a.attempt_id'
    rows=db.execute(query+('' if keys else ' LIMIT %s'),([k[1] for k in keys],) if keys else (limit,)).fetchall()
    result=[r[0] for r in rows]
    if keys:
        selected={tuple(k) for k in keys};result=[e for e in result if (e['run_id'],e['receipt']['attempt_id']) in selected]
    return result


def record(event):
    r=event['receipt']
    return ledger.Receipt.from_legacy(event['run_id'],r['attempt_id'],r['task_id'],r['owner'],r['generation'],r['outcome'],r['payload_sha256'],r['authoritative'],event['terminal'],event['source']=='pipeline' and r.get('origin_pipeline',True))


def canonical(rows):return json.dumps(rows,sort_keys=True,separators=(',',':'),default=str)


def step(db,directory,s3=None,limit=1024):
    if not 1<=limit<=1024:raise ValueError('Receipt migration batch must be <=1024')
    if db.execute('SELECT writer FROM get_receipt_control WHERE id=1').fetchone()[0]!='compact':
        raise RuntimeError('Compact writer must be active before metadata backfill')
    with ownership(db,8) as owned:
        if not owned:return {'state':'busy'}
        pending=db.execute("SELECT id,source,keys FROM get_receipt_archives WHERE state='pending' ORDER BY created_at LIMIT 1").fetchone()
        if pending:ident,source,keys=pending;rows=events(db,source,keys)
        else:
            source='legacy';rows=events(db,source,limit=limit)
            if not rows:source='pipeline';rows=events(db,source,limit=limit)
            if not rows:return {'state':'complete'}
            ident=uuid4();keys=[[e['run_id'],e['receipt']['attempt_id']] for e in rows]
            db.execute('INSERT INTO get_receipt_archives(id,source,keys,rows) VALUES(%s,%s,%s::jsonb,%s)',(ident,source,json.dumps(keys),len(rows)))
        if len(rows)!=len(keys):raise RuntimeError('Legacy receipt changed before verified archive; retain source')
        directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
        path=directory/(str(ident)+'.jsonl.gz');checked=directory/(str(ident)+'.restore')
        with path.open('wb') as output,gzip.GzipFile(filename='',fileobj=output,mode='wb',mtime=0,compresslevel=1) as compressed:
            for row in rows:compressed.write((canonical(row)+'\n').encode())
        if path.stat().st_size>32*1024**2:raise RuntimeError('Receipt archive exceeds batch byte bound; source retained')
        s3=s3 or client();receipt=upload(path,s3=s3)
        try:
            restore(receipt,checked,s3=s3)
            with gzip.open(checked,'rt') as stream:restored=[json.loads(line) for line in stream]
            if canonical(restored)!=canonical(rows):raise RuntimeError('Restored receipt metadata mismatch')
            with db.transaction():
                db.execute("SET LOCAL statement_timeout='10s'");db.execute("SET LOCAL lock_timeout='2s'")
                ledger.lock_attempts(db,[r['receipt']['attempt_id'] for r in rows])
                current=events(db,source,keys)
                if canonical(current)!=canonical(restored):raise RuntimeError('Receipt source changed during archive; retain source')
                records=[record(e) for e in restored]
                ledger.insert(db,records,protocol=3)
                verified=ledger.find(db,[r.attempt_id for r in records],2)
                for expected in records:
                    prior=[r for r in verified[str(expected.attempt_id)] if r.run_id==expected.run_id]
                    ledger.match(prior,expected)
                    if not prior or (prior[0].flags&3)!=(expected.flags&3):raise RuntimeError('Receipt flag verification failed')
                    if expected.flags&ledger.PIPELINE:
                        db.execute('UPDATE get_receipt_ledger SET flags=flags|4 WHERE run_id=%s AND attempt_id=%s',(expected.run_id,expected.attempt_id))
                table='get_attempt_receipts' if source=='legacy' else 'get_pipeline_receipts'
                removed=0
                for event in restored:
                    r=event['receipt']
                    if source=='legacy':removed+=db.execute('DELETE FROM '+table+' WHERE attempt_id=%s AND payload_sha256=%s',(r['attempt_id'],r['payload_sha256'])).rowcount
                    else:removed+=db.execute('DELETE FROM '+table+' WHERE run_id=%s AND attempt_id=%s AND payload_sha256=%s',(event['run_id'],r['attempt_id'],r['payload_sha256'])).rowcount
                if removed!=len(restored):raise RuntimeError('Receipt prune count mismatch; transaction rolled back')
                db.execute("UPDATE get_receipt_archives SET state='committed',receipt=%s::jsonb,keys='[]',verified_at=now(),committed_at=now(),error=NULL WHERE id=%s",(json.dumps(receipt),ident))
            return {'state':'committed','rows':len(rows),'archive':str(ident)}
        finally:path.unlink(missing_ok=True);checked.unlink(missing_ok=True)


def reclaim_empty(db):
    with db.transaction():
        db.execute("SET LOCAL lock_timeout='1s'");db.execute("SET LOCAL statement_timeout='5s'")
        # Share the writer gate with admission. Empty shells remain for old SQL
        # readers, but their old heap/index storage is released without rewrite.
        if db.execute('SELECT writer FROM get_receipt_control WHERE id=1 FOR UPDATE').fetchone()[0]!='compact':return False
        if db.execute("SELECT 1 FROM get_receipt_archives WHERE state!='committed' LIMIT 1").fetchone():return False
        for table in ('get_attempt_receipts','get_pipeline_receipts'):
            if db.execute('SELECT 1 FROM '+table+' LIMIT 1').fetchone():return False
        db.execute('TRUNCATE get_attempt_receipts,get_pipeline_receipts');return True


def readiness(root=Path('/var/lib/internet-map')):
    import time,urllib.request
    from .service_health import statuses
    readers={}
    for name,value in statuses(root/'service-health').items():
        if value.get('age_seconds',999)>60:continue
        readers[name]=value.get('reader_version',0)
    token=os.environ.get('INTERNET_MAP_V2_KEY','').strip('"')
    for name,url in [('controller','http://127.0.0.1:3510/api/v2/health'),('ingest','http://127.0.0.1:3511/health')]:
        request=urllib.request.Request(url,headers={'Authorization':'Bearer '+token})
        with urllib.request.urlopen(request,timeout=5) as response:readers[name]=json.load(response).get('reader_version',0)
    guard=Path('/opt/internet-map/bin/reader-guard.py');source=Path(__file__).with_name('reader_guard.py')
    return readers,guard.is_file() and guard.read_bytes()==source.read_bytes()


def main():
    import argparse,time,psycopg
    from .service_health import Health,configure
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--activate',action='store_true');parser.add_argument('--backfill',action='store_true');parser.add_argument('--measure-run',type=UUID)
    parser.add_argument('--directory',type=Path,default=Path('/var/lib/internet-map/receipt-archive'));args=parser.parse_args()
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True,connect_timeout=5) as db:
        configure(db);ledger.reader_guard(db)
        if args.activate:
            readers,guard=readiness();activate(db,readers,guard)
            print(json.dumps({'writer':'compact','reader_floor':ledger.READER_VERSION}),flush=True)
        if args.measure_run:
            from .capacity import measure
            print(json.dumps(measure(db,args.measure_run)),flush=True)
        if args.backfill:
            health=Health('receipt-backfill')
            while True:
                try:
                    result=step(db,args.directory);health.report(progress=result)
                    print(json.dumps(result),flush=True)
                    if result['state']=='complete':reclaim_empty(db);break
                    time.sleep(.02)
                except Exception as error:
                    health.report('retrying',reason=type(error).__name__);raise
        if not any((args.activate,args.backfill,args.measure_run)):
            print(json.dumps({'writer':db.execute('SELECT writer FROM get_receipt_control').fetchone()[0],'reader_version':ledger.READER_VERSION,'mutation':False}))

if __name__=='__main__':main()
