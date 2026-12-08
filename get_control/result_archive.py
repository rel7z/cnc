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
from .service_health import Health,configure,infrastructure_error

MAX_ARCHIVE_BYTES=32*1024*1024

class ArchiveTooLarge(ValueError):pass


def reserve(db,limit=16000):
    with db.transaction():
        if not db.execute('SELECT pg_try_advisory_xact_lock(174983,0)').fetchone()[0]:return None
        pending=db.execute("SELECT id FROM get_pipeline_archives WHERE state='pending' ORDER BY created_at LIMIT 1 FOR UPDATE").fetchone()
        if pending:return pending[0]
        ids=[r[0] for r in db.execute('SELECT id FROM get_pipeline_inbox WHERE archive_id IS NULL AND payload IS NOT NULL ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED',(limit,)).fetchall()]
        if not ids:return None
        ident=uuid4()
        db.execute('INSERT INTO get_pipeline_archives(id,metadata) VALUES(%s,%s::jsonb)',(ident,json.dumps({'events':len(ids),'first_event':ids[0],'last_event':ids[-1],'format':'internet-map-result-events-v3'})))
        db.execute('UPDATE get_pipeline_inbox SET archive_id=%s WHERE id=ANY(%s)',(ident,ids))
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
            cursor.execute('SELECT e.id,e.partition,e.run_id,e.attempt_id,e.task_id,e.domain_id,e.host,e.owner,e.generation,e.outcome,e.terminal,e.payload,e.dataset_id,e.protocol,p.policy,e.received_at FROM get_pipeline_inbox e JOIN get_pipeline_run_profiles p ON p.run_id=e.run_id WHERE e.archive_id=%s ORDER BY e.id',(ident,))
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
        ids=[row[0] for row in db.execute('SELECT id FROM get_pipeline_inbox WHERE archive_id=%s ORDER BY id FOR UPDATE',(ident,)).fetchall()]
        if len(ids)<2:raise ValueError('Single event exceeds validated archive bound')
        child=uuid4();tail=ids[len(ids)//2:];head=ids[:len(ids)//2]
        def metadata(values):return json.dumps({'events':len(values),'first_event':values[0],'last_event':values[-1],'format':'internet-map-result-events-v3'})
        db.execute('INSERT INTO get_pipeline_archives(id,metadata) VALUES(%s,%s::jsonb)',(child,metadata(tail)))
        db.execute('UPDATE get_pipeline_inbox SET archive_id=%s WHERE id=ANY(%s)',(child,tail))
        db.execute('UPDATE get_pipeline_archives SET metadata=%s::jsonb,error=NULL WHERE id=%s',(metadata(head),ident))


def cleanup(db,limit=10000):
    with db.transaction():
        # Never reclaim an unprojected/quarantined or unverified payload. Hitting
        # the byte budget accelerates verified cleanup, never bypasses safety.
        hot_seconds,hot_bytes=db.execute('SELECT hot_seconds,hot_bytes FROM get_pipeline_config WHERE id=1').fetchone()
        size=db.execute("SELECT pg_total_relation_size('get_pipeline_inbox')").fetchone()[0]
        removed=db.execute('''WITH eligible AS (
            SELECT e.id FROM get_pipeline_inbox e JOIN get_pipeline_archives a ON a.id=e.archive_id
            WHERE e.state='projected' AND a.state='verified' AND e.payload IS NOT NULL
                AND (e.received_at<now()-(%s*interval '1 second') OR %s>%s)
            ORDER BY e.id LIMIT %s FOR UPDATE OF e SKIP LOCKED
        ) UPDATE get_pipeline_inbox e SET payload=NULL FROM eligible x WHERE e.id=x.id RETURNING e.task_id,e.generation''',(hot_seconds,size,hot_bytes,limit)).fetchall()
        if removed:
            with db.cursor() as cursor:
                cursor.execute('CREATE TEMP TABLE IF NOT EXISTS pipeline_expired_results(task_id bigint,generation bigint) ON COMMIT DELETE ROWS')
                with cursor.copy('COPY pipeline_expired_results FROM STDIN') as copy:
                    for row in removed:copy.write_row(row)
            db.execute('DELETE FROM get_results r USING pipeline_expired_results e WHERE r.task_id=e.task_id AND r.generation=e.generation')
        compact(db,limit)
        db.execute('''DELETE FROM get_pipeline_inbox WHERE id IN (SELECT e.id FROM get_pipeline_inbox e WHERE e.payload IS NULL AND e.state='projected' AND e.received_at<now()-(%s*interval '1 second') AND NOT EXISTS(SELECT 1 FROM get_tasks t WHERE t.id=e.task_id) ORDER BY e.id LIMIT %s)''',(hot_seconds,limit))
        db.execute("DELETE FROM get_pipeline_receipts a USING get_runs r WHERE a.run_id=r.id AND r.state IN ('completed','stopped') AND r.finished_at<now()-interval '7 days' AND a.received_at<now()-interval '7 days'")
        return len(removed)


def compact(db,limit=10000):
    # Compact only closed blocks whose complete event history has reached a
    # verified archive. Retain immutable receipt hashes for replay/collision
    # checking; they no longer depend on retaining heavy task/result rows.
    row=db.execute('''SELECT c.block_id,c.run_id,c.dataset_id,c.after_cursor,c.through_cursor FROM get_pipeline_closed_blocks c
        WHERE c.compacted_at IS NULL AND NOT EXISTS (
            SELECT 1 FROM get_pipeline_inbox e LEFT JOIN get_pipeline_archives a ON a.id=e.archive_id
            WHERE e.block_id=c.block_id
                AND (e.state!='projected' OR a.state IS DISTINCT FROM 'verified' OR e.payload IS NOT NULL))
        ORDER BY c.closed_at LIMIT 1 FOR UPDATE SKIP LOCKED''').fetchone()
    if not row:return
    ident,run,dataset,after,through=row
    ids=[r[0] for r in db.execute('''SELECT t.id FROM get_tasks t JOIN get_dataset_domains m ON m.domain_id=t.domain_id AND m.dataset_id=t.dataset_id
        WHERE t.run_id=%s AND t.dataset_id=%s AND m.id>%s AND m.id<=%s AND t.state IN ('done','failed')
        AND NOT EXISTS(SELECT 1 FROM get_attempt_receipts a WHERE a.task_id=t.id)
        AND EXISTS(SELECT 1 FROM get_pipeline_receipts a WHERE a.task_id=t.id AND a.authoritative)
        ORDER BY t.id LIMIT %s''',(run,dataset,after,through,limit)).fetchall()]
    if ids:
        db.execute('DELETE FROM get_results WHERE task_id=ANY(%s)',(ids,))
        db.execute('DELETE FROM get_tasks WHERE id=ANY(%s)',(ids,))
    remaining=db.execute('''SELECT 1 FROM get_tasks t JOIN get_dataset_domains m ON m.domain_id=t.domain_id AND m.dataset_id=t.dataset_id
        WHERE t.run_id=%s AND t.dataset_id=%s AND m.id>%s AND m.id<=%s AND EXISTS(SELECT 1 FROM get_pipeline_receipts a WHERE a.task_id=t.id AND a.authoritative) LIMIT 1''',(run,dataset,after,through)).fetchone()
    if not remaining:
        db.execute('DELETE FROM get_pipeline_members WHERE run_id=%s AND dataset_id=%s AND member_id>%s AND member_id<=%s',(run,dataset,after,through))
        db.execute('UPDATE get_pipeline_closed_blocks SET compacted_at=now() WHERE block_id=%s',(ident,))


def main():
    import psycopg
    parser=argparse.ArgumentParser();parser.add_argument('--directory',type=Path,default=Path('/var/lib/internet-map/result-archive'));args=parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    health=Health('archive')
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True,connect_timeout=5) as db:
        configure(db)
        while True:
            try:
                result=archive(db,args.directory,progress=health.pulse);cleanup(db)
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
