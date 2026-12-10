"""Opt-in durable pipeline soak using synthetic public-host metadata and FakeS3.

Requires GET_TEST_DSN pointing to a disposable PostgreSQL cluster. No Internet
requests, cloud API, production input or private program is used.
"""
import argparse,hashlib,json,os,sys,tempfile,time
from pathlib import Path
from datetime import datetime,timezone
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
from get_control import blocks,store,ingest,pipeline,projection,result_archive,journal,receipt_migration,wordpress_export
from get_control.receipt_ledger import READER_VERSION
from test_s3_datasets import FakeS3


def run(seconds,report_path):
    import psycopg
    dsn=os.environ['GET_TEST_DSN']
    # A separate schema is not sufficient protection against a production DSN.
    if 'imap-soak-' not in dsn and os.environ.get('IMAP_ISOLATED_TEST')!='1':raise RuntimeError('Expected disposable soak PostgreSQL cluster')
    schema='soak_'+uuid4().hex;directory=Path(tempfile.mkdtemp(prefix='imap-soak-files-'))
    started=time.monotonic();cycles=0;acknowledged=0;expected_wp=0;replays=0;reconnects=0;publications=0;restored_outputs=0
    source_hash={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (ROOT/'get_control').glob('*.py')}
    s3=FakeS3()
    def connect():
        db=psycopg.connect(dsn,autocommit=True);db.execute('SET search_path TO '+schema);return db
    db=psycopg.connect(dsn,autocommit=True);db.execute('CREATE SCHEMA '+schema);db.execute('SET search_path TO '+schema)
    try:
        db.execute((ROOT/'get_control/schema.sql').read_text())
        for name in ('soak-1','soak-2'):store.register_worker(db,name)
        readers={name:READER_VERSION for name in ['controller','ingest','archive','cleanup',*['projector-'+str(i) for i in range(4)]]}
        receipt_migration.activate(db,readers,guard_verified=True);db.execute('UPDATE get_pipeline_config SET enabled=true')
        next_report=started
        while time.monotonic()-started<seconds:
            dataset=uuid4();path=directory/'input.txt'
            path.write_text(''.join('h'+str(cycles)+'-'+str(i)+'.example.org\n' for i in range(20)))
            db.execute("INSERT INTO get_datasets(id,name,source_type,state) VALUES(%s,'isolated soak','txt','importing')",(dataset,))
            ingest.import_file(db,dataset,path,'txt');db.execute("UPDATE get_datasets SET state='ready' WHERE id=%s",(dataset,))
            run=blocks.create_run(db,'isolated soak',[dataset],size=10)
            current=[]
            for worker in ('soak-1','soak-2'):
                block=blocks.claim(db,worker);values=[]
                for n,target in enumerate(block['targets']):
                    value={'task_id':target['id'],'attempt':1,'generation':block['generation'],'attempt_id':str(uuid4()),'outcome':'http_response','status_code':200,'final_url':'https://'+target['host']+'/','observed_at':datetime.now(timezone.utc).isoformat()}
                    if n%2==0:value['cms']={'name':'wordpress','verdict':'verified','version':'wordpress-homepage-v1','complete':True,'evidence':['WordPress generator metadata']}
                    values.append(value)
                spool=directory/(worker+'.json');spool.write_text(json.dumps({'block':block,'values':values}));spool.chmod(0o600)
                if cycles%20==0:
                    try:
                        with db.transaction():
                            blocks.submit(db,worker,block['id'],block['generation'],values,deferred=True,protocol=3);raise RuntimeError('simulated pre-commit crash')
                    except RuntimeError:pass
                answer=blocks.submit(db,worker,block['id'],block['generation'],values,deferred=True,protocol=3)
                assert set(answer['persisted'])=={v['attempt_id'] for v in values}
                if cycles%10==0:
                    # Lost response + worker restart: reconstruct the same outbox.
                    replay=json.loads(spool.read_text());blocks.submit(db,worker,block['id'],block['generation'],replay['values'],deferred=True,protocol=3);replays+=len(values)
                acknowledged+=len(values);expected_wp+=len(values)//2;spool.unlink();current.append((worker,block))
            while projection.step(db,0,1):pass
            projection.aggregate(db)
            for worker,block in current:assert blocks.complete(db,worker,block['id'],block['generation'])['complete']
            store.maintenance(db)
            result_archive.archive(db,directory/'archives',s3)
            for phase in ('payload','compact','inbox'):result_archive.cleanup_phase(db,phase)
            journal.ensure_windows(db);journal.reclaim(db)
            actual=db.execute('SELECT unique_hosts FROM get_wordpress_live_progress').fetchone()[0]
            assert actual==expected_wp,(actual,expected_wp)
            attempts,terminals=db.execute('SELECT sum(attempts),sum(persisted_terminal) FROM get_run_commits').fetchone()
            assert attempts==acknowledged and terminals==acknowledged,(attempts,terminals,acknowledged)
            if cycles%20==0:
                destination=directory/'wordpress.txt';state=directory/'wordpress-export.json'
                # Export the real projection, then test the same atomic publisher
                # used by the service. Periodically delete and regenerate output.
                if cycles%100==0 and destination.exists():destination.unlink();restored_outputs+=1
                candidate=directory/'wordpress.partial'
                with candidate.open('wb') as stream,db.cursor() as cursor:
                    with cursor.copy('COPY (SELECT origin FROM get_wordpress_live WHERE origin IS NOT NULL ORDER BY host) TO STDOUT') as copied:
                        for chunk in copied:stream.write(chunk)
                    stream.flush();os.fsync(stream.fileno())
                result=wordpress_export.publish(candidate,destination,state,'wordpress-live-hosts-v1')
                assert result['domains']==expected_wp
                with destination.open() as stream:lines=stream.read().splitlines()
                assert len(lines)==len(set(lines))==expected_wp
                publications+=1
            cycles+=1
            if cycles%30==0:db.close();db=connect();reconnects+=1
            if time.monotonic()>=next_report:
                value={'scope':'isolated SQL admission/projection/S3 archive/retention','elapsed_seconds':round(time.monotonic()-started,1),'requested_seconds':seconds,'cycles':cycles,'acknowledged':acknowledged,'unique_wordpress':actual,'replayed':replays,'reconnections':reconnects,'publications':publications,'restored_outputs':restored_outputs,'source_hashes':source_hash,'complete':False}
                report_path.write_text(json.dumps(value,indent=2));print(json.dumps({k:v for k,v in value.items() if k!='source_hashes'}),flush=True);next_report=time.monotonic()+60
            time.sleep(.5)
        value['complete']=True;value['elapsed_seconds']=round(time.monotonic()-started,1);value['cycles']=cycles;value['acknowledged']=acknowledged;value['unique_wordpress']=expected_wp
        report_path.write_text(json.dumps(value,indent=2));print(json.dumps({'complete':True,'elapsed_seconds':value['elapsed_seconds'],'acknowledged':acknowledged}),flush=True)
    finally:
        try:db.execute('DROP SCHEMA '+schema+' CASCADE')
        finally:db.close();__import__('shutil').rmtree(directory)

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--seconds',type=int,default=7200);parser.add_argument('--report',type=Path,required=True)
    args=parser.parse_args()
    if not 1<=args.seconds<=86400:parser.error('seconds must be 1..86400')
    run(args.seconds,args.report)
