"""Crash-resumable, verified S3 event archives and bounded hot SQL retention."""
import argparse
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path
import time
from uuid import uuid4
from s3_datasets import client,upload,restore
from .pipeline import decode_payload
from . import journal
from .service_health import Health,configure,infrastructure_error

MAX_ARCHIVE_BYTES=32*1024*1024

class ArchiveTooLarge(ValueError):pass


def reserve(db,limit=16000):
    with db.transaction():
        if not db.execute('SELECT pg_try_advisory_xact_lock(174983,0)').fetchone()[0]:return None
        pending=db.execute("SELECT id FROM get_pipeline_archives WHERE state='pending' ORDER BY created_at LIMIT 1 FOR UPDATE").fetchone()
        if pending:return pending[0]
        ids=[r[0] for r in db.execute('SELECT id FROM get_journal_rows WHERE archive_id IS NULL AND payload IS NOT NULL ORDER BY id LIMIT %s',(limit,)).fetchall()]
        if not ids:return None
        ident=uuid4()
        db.execute('INSERT INTO get_pipeline_archives(id,metadata) VALUES(%s,%s::jsonb)',(ident,json.dumps({'events':len(ids),'first_event':ids[0],'last_event':ids[-1],'format':'internet-map-result-events-v3'})))
        journal.set_archive(db,ids,ident)
        return ident


def archive(db,directory,s3=None,progress=None):
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    if not db.execute('SELECT pg_try_advisory_lock(174984,0)').fetchone()[0]:return {'state':'busy'}
    ident=None
    try:
        ident=reserve(db)
        if ident is None:return {'state':'idle'}
        path=directory/(str(ident)+'.jsonl.gz');temp=path.with_suffix('.partial')
        # Stable event IDs/order and deterministic gzip permit exact retry after
        # an upload/manifest failure without changing the object hash.
        with db.transaction(),temp.open('wb') as output,gzip.GzipFile(filename='',fileobj=output,mode='wb',mtime=0,compresslevel=6) as compressed,db.cursor(name='event_archive') as cursor:
            cursor.execute('SELECT e.id,e.partition,e.run_id,e.attempt_id,e.task_id,e.domain_id,e.host,e.owner,e.generation,e.outcome,e.terminal,e.payload,e.dataset_id,e.protocol,p.policy,e.received_at FROM get_journal_rows e JOIN get_pipeline_run_profiles p ON p.run_id=e.run_id WHERE e.archive_id=%s ORDER BY e.id',(ident,))
            keys=[c.name for c in cursor.description] if cursor.description else None
            for row in cursor:
                if keys is None:keys=[c.name for c in cursor.description]
                event=dict(zip(keys,row));event['payload']=decode_payload(event['payload'])
                if progress:progress()
                compressed.write((json.dumps(event,sort_keys=True,separators=(',',':'),default=str)+'\n').encode())
                if output.tell()>MAX_ARCHIVE_BYTES:raise ArchiveTooLarge('Archive compressed size limit')
        if temp.stat().st_size>MAX_ARCHIVE_BYTES:raise ArchiveTooLarge('Archive compressed size limit')
        os.replace(temp,path)
        with path.open('rb') as stream:os.fsync(stream.fileno())
        s3=s3 or client();receipt=upload(path,s3=s3,**({'progress':progress} if progress else {}))
        verified=directory/(str(ident)+'.restore');verified.unlink(missing_ok=True)
        try:restore(receipt,verified,s3=s3,**({'progress':progress} if progress else {}))
        finally:verified.unlink(missing_ok=True)
        db.execute("UPDATE get_pipeline_archives SET state='verified',receipt=%s::jsonb,error=NULL,verified_at=now() WHERE id=%s",(json.dumps(receipt),ident))
        path.unlink(missing_ok=True)
        return {'state':'verified','id':str(ident),'receipt':receipt}
    except ArchiveTooLarge:
        split_pending(db,ident)
        temp.unlink(missing_ok=True)
        return {'state':'split','id':str(ident)}
    except Exception as error:
        if infrastructure_error(error):raise
        if ident:db.execute('UPDATE get_pipeline_archives SET error=%s WHERE id=%s',(type(error).__name__,ident))
        raise
    finally:
        # A lost session already released its advisory lock; preserve the cause.
        if not db.closed:db.execute('SELECT pg_advisory_unlock(174984,0)')


def split_pending(db,ident):
    with db.transaction():
        ids=[row[0] for row in db.execute('SELECT id FROM get_journal_rows WHERE archive_id=%s ORDER BY id',(ident,)).fetchall()]
        if len(ids)<2:raise ValueError('Single event exceeds validated archive bound')
        child=uuid4();tail=ids[len(ids)//2:];head=ids[:len(ids)//2]
        def metadata(values):return json.dumps({'events':len(values),'first_event':values[0],'last_event':values[-1],'format':'internet-map-result-events-v3'})
        db.execute('INSERT INTO get_pipeline_archives(id,metadata) VALUES(%s,%s::jsonb)',(child,metadata(tail)))
        journal.set_archive(db,tail,child,ident)
        db.execute('UPDATE get_pipeline_archives SET metadata=%s::jsonb,error=NULL WHERE id=%s',(metadata(head),ident))


def cleanup_phase(db,name,limit=1000):
    """Commit one bounded phase; later failure cannot undo earlier progress."""
    if not 1<=limit<=1000:raise ValueError('Cleanup batch must be <=1000')
    with db.transaction():
        db.execute("SET LOCAL statement_timeout='5s'");db.execute("SET LOCAL lock_timeout='1s'")
        db.execute('INSERT INTO get_storage_progress(name) VALUES(%s) ON CONFLICT DO NOTHING',('gc_'+name,))
        after=db.execute('SELECT cursor FROM get_storage_progress WHERE name=%s FOR UPDATE',('gc_'+name,)).fetchone()[0]
        scanned=[];removed=0
        if name=='payload':
            scanned=[r[0] for r in db.execute("SELECT id FROM get_journal_rows WHERE id>%s AND storage='legacy' AND state='projected' AND payload IS NOT NULL ORDER BY id LIMIT %s",(after,limit)).fetchall()]
            rows=db.execute('''UPDATE get_pipeline_inbox e SET payload=NULL FROM get_pipeline_archives a,get_pipeline_config c
                WHERE e.id=ANY(%s) AND a.id=e.archive_id AND a.state='verified' AND c.id=1
                AND e.received_at<now()-(c.hot_seconds*interval '1 second') RETURNING e.task_id,e.generation''',(scanned,)).fetchall()
            if rows:
                db.execute('CREATE TEMP TABLE IF NOT EXISTS pipeline_expired_results(task_id bigint,generation bigint) ON COMMIT DELETE ROWS')
                with db.cursor() as cursor:
                    with cursor.copy('COPY pipeline_expired_results FROM STDIN') as copy:
                        for row in rows:copy.write_row(row)
                db.execute('DELETE FROM get_results r USING pipeline_expired_results e WHERE r.task_id=e.task_id AND r.generation=e.generation')
            removed=len(rows)
        elif name=='inbox':
            scanned=[r[0] for r in db.execute("SELECT id FROM get_journal_rows WHERE id>%s AND storage='legacy' AND state='projected' AND payload IS NULL ORDER BY id LIMIT %s",(after,limit)).fetchall()]
            removed=db.execute('''DELETE FROM get_pipeline_inbox e USING get_pipeline_archives a,get_pipeline_config c
                WHERE e.id=ANY(%s) AND a.id=e.archive_id AND a.state='verified' AND c.id=1
                AND e.received_at<now()-(c.hot_seconds*interval '1 second') AND (
                    NOT EXISTS(SELECT 1 FROM get_tasks t WHERE t.id=e.task_id) OR
                    EXISTS(SELECT 1 FROM get_block_lifecycle p WHERE p.block_id=e.block_id AND p.run_id=e.run_id))''',(scanned,)).rowcount
        elif name=='compact':
            removed=compact(db,limit)
        elif name=='receipts':
            writer=db.execute('SELECT writer FROM get_receipt_control WHERE id=1 FOR SHARE').fetchone()[0]
            db.execute("DELETE FROM get_admission_seconds WHERE second<now()-interval '1 hour'")
            if writer=='compact':
                from .receipt_retention import expire
                removed=expire(db)
            else:
                removed=db.execute('''DELETE FROM get_pipeline_receipts WHERE (run_id,attempt_id) IN (
                    SELECT a.run_id,a.attempt_id FROM get_pipeline_receipts a JOIN get_runs r ON r.id=a.run_id
                    WHERE r.state IN ('completed','stopped') AND r.finished_at<now()-interval '7 days'
                    AND a.received_at<now()-interval '7 days' ORDER BY a.received_at LIMIT %s FOR UPDATE OF a SKIP LOCKED)''',(limit,)).rowcount
                db.execute('''DELETE FROM get_attempt_receipts WHERE attempt_id IN (SELECT a.attempt_id FROM get_attempt_receipts a
                    JOIN get_tasks t ON t.id=a.task_id JOIN get_runs r ON r.id=t.run_id
                    WHERE r.state IN ('completed','stopped') AND r.finished_at<now()-interval '7 days'
                    AND a.received_at<now()-interval '7 days' ORDER BY a.received_at LIMIT %s FOR UPDATE OF a SKIP LOCKED)''',(limit,))
        else:raise ValueError('Unknown cleanup phase')
        db.execute('''UPDATE get_storage_progress SET cursor=%s,updated_at=now(),detail=jsonb_build_object(
            'batch',%s,'removed',%s,'total_removed',coalesce((detail->>'total_removed')::bigint,0)+%s) WHERE name=%s''',(scanned[-1] if scanned else 0,limit,removed,removed,'gc_'+name))
        return removed


def cleanup(db,limit=1000):
    # Compatibility entry point; production supervises this in its own service.
    total=cleanup_phase(db,'payload',min(limit,1000))
    for name in ('compact','inbox','receipts'):cleanup_phase(db,name,min(limit,1000))
    return total


def compact(db,limit=1000):
    # Walk closed blocks rather than repeatedly selecting the first legacy block
    # whose immutable receipts must survive until its run has finished.
    db.execute("INSERT INTO get_storage_progress(name) VALUES('compact_scan') ON CONFLICT DO NOTHING")
    state=db.execute("SELECT detail FROM get_storage_progress WHERE name='compact_scan' FOR UPDATE").fetchone()[0]
    row=db.execute('''SELECT block_id,run_id,dataset_id,after_cursor,through_cursor,closed_at
        FROM get_pipeline_closed_blocks WHERE compacted_at IS NULL
        AND (block_id=%s::uuid OR (closed_at,block_id)>(%s::timestamptz,%s::uuid)) ORDER BY (block_id=%s::uuid) DESC,closed_at,block_id LIMIT 1''',
        (state.get('building_block','00000000-0000-0000-0000-000000000000'),state.get('closed_at','1970-01-01T00:00:00Z'),state.get('block_id','00000000-0000-0000-0000-000000000000'),state.get('building_block','00000000-0000-0000-0000-000000000000'))).fetchone()
    if not row:
        db.execute("UPDATE get_storage_progress SET detail='{}'::jsonb,updated_at=now() WHERE name='compact_scan'");return 0
    ident,run,dataset,after,through,closed_at=row
    db.execute("UPDATE get_storage_progress SET detail=%s::jsonb,updated_at=now() WHERE name='compact_scan'",(json.dumps({'closed_at':str(closed_at),'block_id':str(ident)}),))
    from .block_lifecycle import seal
    if not seal(db,ident):
        scan=db.execute('SELECT NOT blocked FROM get_block_proof_scan WHERE block_id=%s',(ident,)).fetchone()
        if scan and scan[0]:db.execute("UPDATE get_storage_progress SET detail=detail||jsonb_build_object('building_block',%s::text) WHERE name='compact_scan'",(str(ident),))
        return 0
    # The immutable proof survives inbox cleanup. Select only this block's
    # bounded source range; a legacy receipt FK still protects unmigrated tasks.
    db.execute('SET LOCAL enable_hashjoin=off');db.execute('SET LOCAL enable_mergejoin=off')
    ids=[r[0] for r in db.execute("""SELECT t.id FROM get_dataset_domains m
        JOIN get_tasks t ON t.run_id=%s AND t.dataset_id=m.dataset_id AND t.domain_id=m.domain_id
        LEFT JOIN get_pipeline_members p ON p.run_id=t.run_id AND p.member_id=m.id
        WHERE m.dataset_id=%s AND m.id>%s AND m.id<=%s AND t.state IN ('done','failed')
        AND NOT EXISTS(SELECT 1 FROM get_attempt_receipts a WHERE a.task_id=t.id)
        AND NOT EXISTS(SELECT 1 FROM get_results r WHERE r.task_id=t.id)
        AND (p.task_id=t.id OR EXISTS(SELECT 1 FROM get_pipeline_receipts a WHERE a.task_id=t.id AND a.authoritative))
        ORDER BY m.id LIMIT %s""",(run,dataset,after,through,limit)).fetchall()]
    if ids:db.execute('DELETE FROM get_tasks WHERE id=ANY(%s)',(ids,))
    remaining=db.execute("""SELECT 1 FROM get_dataset_domains m JOIN get_tasks t
        ON t.run_id=%s AND t.dataset_id=m.dataset_id AND t.domain_id=m.domain_id
        WHERE m.dataset_id=%s AND m.id>%s AND m.id<=%s LIMIT 1""",(run,dataset,after,through)).fetchone()
    if not remaining:
        db.execute('DELETE FROM get_pipeline_members WHERE run_id=%s AND dataset_id=%s AND member_id>%s AND member_id<=%s',(run,dataset,after,through))
        db.execute('UPDATE get_pipeline_closed_blocks SET compacted_at=now() WHERE block_id=%s',(ident,))
    return len(ids)


def main():
    import psycopg
    parser=argparse.ArgumentParser();parser.add_argument('--directory',type=Path,default=Path('/var/lib/internet-map/result-archive'));args=parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    health=Health('archive')
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True,connect_timeout=5) as db:
        configure(db)
        while True:
            try:
                result=archive(db,args.directory,progress=health.pulse)
                health.report(progress=result['state'])
                if result['state']=='idle':time.sleep(5)
            except (psycopg.OperationalError,psycopg.InterfaceError):
                health.report('database_unavailable','database_connection_lost')
                logging.exception('Database session lost; supervisor will reconnect')
                raise
            except Exception as error:
                health.report('retrying',type(error).__name__)
                logging.exception('Archive retained for verified retry');time.sleep(5)


if __name__=='__main__':main()
