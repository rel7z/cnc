"""Verified cold storage for result detail and redundant source memberships.

Archive manifests and byte offsets are durable checkpoints. Deletion always
matches the archived row identity; work queues and deduplication are not pruned.
"""
import argparse
from contextlib import contextmanager
import gzip
import hashlib
import json
import logging
import os
import shutil
from pathlib import Path
import time
from uuid import UUID,uuid4
from s3_datasets import client,upload,restore
from .service_health import Health,configure,infrastructure_error

SCHEMA='''
CREATE TABLE IF NOT EXISTS get_storage_archives (
 id uuid PRIMARY KEY,kind text NOT NULL CHECK(kind IN ('results','membership')),
 dataset_id uuid,after_key bigint NOT NULL DEFAULT 0,through_key bigint NOT NULL DEFAULT 0,
 cutoff timestamptz NOT NULL DEFAULT now(),state text NOT NULL DEFAULT 'pending',
 receipt jsonb,metadata jsonb NOT NULL DEFAULT '{}',cleanup_offset bigint NOT NULL DEFAULT 0,
 archived_rows bigint NOT NULL DEFAULT 0,cleaned_rows bigint NOT NULL DEFAULT 0,
 created_at timestamptz NOT NULL DEFAULT now(),verified_at timestamptz,cleaned_at timestamptz,error text
);
CREATE INDEX IF NOT EXISTS get_storage_pending ON get_storage_archives(kind,created_at) WHERE state='pending';
CREATE INDEX IF NOT EXISTS get_storage_gc ON get_storage_archives(created_at) WHERE state='verified';
CREATE INDEX IF NOT EXISTS get_storage_dataset ON get_storage_archives(dataset_id,after_key);
CREATE TABLE IF NOT EXISTS get_storage_progress (
 name text PRIMARY KEY,cursor bigint NOT NULL DEFAULT 0,updated_at timestamptz NOT NULL DEFAULT now(),
 detail jsonb NOT NULL DEFAULT '{}'
);
ALTER TABLE get_pipeline_config ADD COLUMN IF NOT EXISTS resume_free_gib integer NOT NULL DEFAULT 40;
ALTER TABLE get_pipeline_config ADD COLUMN IF NOT EXISTS disk_paused boolean NOT NULL DEFAULT false;
'''

MAX_COMPRESSED=32*1024*1024
class ColdArchiveTooLarge(ValueError):pass

@contextmanager
def ownership(db,key):
    acquired=db.execute('SELECT pg_try_advisory_lock(174990,%s)',(key,)).fetchone()[0]
    try:yield acquired
    finally:
        if acquired and not db.closed:db.execute('SELECT pg_advisory_unlock(174990,%s)',(key,))


def source_safe(db,dataset):
    # New runs hold FOR SHARE on the dataset: this row lock serializes eviction
    # with run creation. The corpus membership, domain catalog and claims remain.
    row=db.execute('SELECT state FROM get_datasets WHERE id=%s FOR UPDATE',(dataset,)).fetchone()
    if not row or row[0] not in ('ready','archived'):return False
    return db.execute('''SELECT
        EXISTS(SELECT 1 FROM get_wp_campaign_batches WHERE dataset_id=%s AND corpus_merged)
        AND NOT EXISTS(SELECT 1 FROM get_run_datasets WHERE dataset_id=%s)
        AND NOT EXISTS(SELECT 1 FROM get_wp_campaign_corpora WHERE dataset_id=%s)
        AND NOT EXISTS(SELECT 1 FROM get_wp_campaign_ct WHERE (dataset_id=%s AND NOT exhausted) OR active_dataset=%s)
        AND NOT EXISTS(SELECT 1 FROM get_wp_campaign_claims WHERE dataset_id=%s AND corpus_id IS NULL)
        ''',(dataset,)*6).fetchone()[0]


def reserve(db,kind,limit=64000):
    if kind not in ('results','membership') or not 1<=limit<=64000:raise ValueError('Invalid archive selection')
    with db.transaction():
        row=db.execute("SELECT id FROM get_storage_archives WHERE kind=%s AND state='pending' ORDER BY created_at LIMIT 1 FOR UPDATE",(kind,)).fetchone()
        if row:return row[0]
        if db.execute("SELECT count(*)>=2 FROM get_storage_archives WHERE kind=%s AND state='verified'",(kind,)).fetchone()[0]:return None
        dataset=None;after=0
        if kind=='results':
            db.execute("INSERT INTO get_storage_progress(name) VALUES('results_scan') ON CONFLICT DO NOTHING")
            after=db.execute("SELECT cursor FROM get_storage_progress WHERE name='results_scan' FOR UPDATE").fetchone()[0]
            rows=db.execute('''SELECT r.task_id FROM get_results r JOIN get_tasks t ON t.id=r.task_id
                WHERE r.task_id>%s AND r.received_at<now()-(SELECT hot_seconds*interval '1 second' FROM get_pipeline_config WHERE id=1)
                AND t.state<>'leased' ORDER BY r.task_id LIMIT %s''',(after,limit)).fetchall()
            if not rows:
                if not db.execute("SELECT 1 FROM get_storage_archives WHERE kind='results' AND state IN ('pending','verified') LIMIT 1").fetchone():
                    db.execute("UPDATE get_storage_progress SET cursor=0,updated_at=now() WHERE name='results_scan'")
                return None
            through=rows[-1][0]
        else:
            choices=db.execute('''SELECT d.id FROM get_datasets d WHERE d.state='ready' AND d.source_config->>'membership_storage' IS DISTINCT FROM 'restored'
                AND EXISTS(SELECT 1 FROM get_wp_campaign_batches b WHERE b.dataset_id=d.id AND b.corpus_merged)
                AND NOT EXISTS(SELECT 1 FROM get_run_datasets r WHERE r.dataset_id=d.id)
                AND NOT EXISTS(SELECT 1 FROM get_storage_archives a WHERE a.dataset_id=d.id AND a.state IN ('pending','verified'))
                AND EXISTS(SELECT 1 FROM get_dataset_domains m WHERE m.dataset_id=d.id)
                ORDER BY d.created_at LIMIT 32''').fetchall()
            for choice in choices:
                if source_safe(db,choice[0]):dataset=choice[0];break
            if dataset is None:return None
            # No membership may disappear until every source member is in the
            # persistent global claim set and assigned to a retained corpus.
            if db.execute('''SELECT 1 FROM get_dataset_domains m LEFT JOIN get_wp_campaign_claims c ON c.domain_id=m.domain_id
                WHERE m.dataset_id=%s AND (c.domain_id IS NULL OR c.corpus_id IS NULL) LIMIT 1''',(dataset,)).fetchone():return None
            row=db.execute('SELECT min(id),max(id),count(*) FROM get_dataset_domains WHERE dataset_id=%s',(dataset,)).fetchone()
            after=row[0]-1;through=row[1]
            # Source batches are <=100k; reject an unexpectedly large dataset.
            if row[2]>100000:raise ValueError('Source dataset exceeds bounded archive size')
        ident=uuid4()
        db.execute('''INSERT INTO get_storage_archives(id,kind,dataset_id,after_key,through_key,cutoff)
            VALUES (%s,%s,%s,%s,%s,now()-(SELECT hot_seconds*interval '1 second' FROM get_pipeline_config WHERE id=1))''',(ident,kind,dataset,after,through))
        if kind=='results':db.execute("UPDATE get_storage_progress SET cursor=%s,updated_at=now() WHERE name='results_scan'",(through,))
        return ident


def archive(db,directory,kind='results',s3=None,progress=None,limit=64000):
    with ownership(db,1 if kind=='results' else 2) as acquired:
        if not acquired:return {'state':'busy'}
        ident=reserve(db,kind,limit)
        if ident is None:return {'state':'idle'}
        row=db.execute('SELECT kind,dataset_id,after_key,through_key,cutoff FROM get_storage_archives WHERE id=%s',(ident,)).fetchone()
        kind,dataset,after,through,cutoff=row
        directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
        path=directory/(str(ident)+'.jsonl.gz');temp=path.with_suffix('.partial');count=0
        if kind=='results':
            query='''SELECT json_build_object('kind','results','result',row_to_json(r),'run_id',t.run_id,'dataset_id',t.dataset_id,'domain_id',t.domain_id) FROM get_results r
                JOIN get_tasks t ON t.id=r.task_id
                WHERE r.task_id>%s AND r.task_id<=%s AND r.received_at<%s AND t.state<>'leased' ORDER BY r.task_id'''
            args=(after,through,cutoff)
        else:
            query="SELECT json_build_object('kind','membership','member',row_to_json(m),'host',d.host) FROM get_dataset_domains m JOIN get_domains d ON d.id=m.domain_id WHERE m.dataset_id=%s AND m.id>%s AND m.id<=%s ORDER BY m.id"
            args=(dataset,after,through)
        try:
            with db.transaction(),temp.open('wb') as output,gzip.GzipFile(filename='',fileobj=output,mode='wb',mtime=0,compresslevel=1) as compressed,db.cursor(name='cold_archive') as cursor:
                if kind=='results':
                    db.execute('SET LOCAL enable_hashjoin=off');db.execute('SET LOCAL enable_mergejoin=off')
                cursor.execute(query,args)
                for (event,) in cursor:
                    compressed.write((json.dumps(event,sort_keys=True,separators=(',',':'))+'\n').encode());count+=1
                    if progress:progress()
                    if output.tell()>MAX_COMPRESSED:raise ColdArchiveTooLarge('Cold archive exceeds compressed size budget')
            if temp.stat().st_size>MAX_COMPRESSED:raise ColdArchiveTooLarge('Cold archive exceeds compressed size budget')
            os.replace(temp,path)
            with path.open('rb') as stream:os.fsync(stream.fileno())
            s3=s3 or client();options={'progress':progress} if progress else {}
            receipt=upload(path,s3=s3,**options)
            checked=path.with_suffix('.verified');checked.unlink(missing_ok=True)
            try:restore(receipt,checked,s3=s3,**options)
            finally:checked.unlink(missing_ok=True)
            db.execute("UPDATE get_storage_archives SET state='verified',receipt=%s::jsonb,archived_rows=%s,verified_at=now(),error=NULL WHERE id=%s",(json.dumps(receipt),count,ident))
            return {'state':'verified','id':str(ident),'rows':count}
        except ColdArchiveTooLarge:
            if kind!='results' or through-after<=1:raise
            with db.transaction():
                middle=(after+through)//2
                db.execute('UPDATE get_storage_archives SET through_key=%s WHERE id=%s',(middle,ident))
                db.execute('INSERT INTO get_storage_archives(id,kind,after_key,through_key,cutoff) VALUES(%s,%s,%s,%s,%s)',(uuid4(),kind,middle,through,cutoff))
            return {'state':'split','id':str(ident)}
        except Exception as error:
            if not infrastructure_error(error):db.execute('UPDATE get_storage_archives SET error=%s WHERE id=%s',(type(error).__name__,ident))
            raise
        finally:temp.unlink(missing_ok=True)


_trusted={}
_readers={}
def local_archive(receipt,directory,ident,s3=None):
    path=Path(directory)/(str(ident)+'.jsonl.gz');path.parent.mkdir(parents=True,exist_ok=True)
    if not path.exists():restore(receipt,path,s3=s3)
    stamp=(path.stat().st_size,path.stat().st_mtime_ns,receipt['sha256'])
    if _trusted.get(path)!=stamp:
        with path.open('rb') as stream:digest=hashlib.file_digest(stream,'sha256').hexdigest()
        if digest!=receipt['sha256'] or path.stat().st_size!=receipt['bytes']:raise RuntimeError('Cold archive integrity mismatch; local rows retained')
        _trusted[path]=stamp
    return path


def cleanup_archive(db,directory,limit=1000,s3=None):
    if not 1<=limit<=1000:raise ValueError('Cleanup batch must be <=1000')
    row=db.execute("SELECT id,kind,dataset_id,receipt,cleanup_offset FROM get_storage_archives WHERE state='verified' AND (kind='results' OR NOT EXISTS(SELECT 1 FROM get_run_datasets d WHERE d.dataset_id=get_storage_archives.dataset_id)) ORDER BY created_at LIMIT 1").fetchone()
    if not row:return 0
    ident,kind,dataset,receipt,offset=row;path=local_archive(receipt,directory,ident,s3)
    # Keep the decompressor at its committed byte offset. Reopening and seeking
    # from zero for every 1k rows made each 64k-row archive quadratic to read.
    stamp=(path.stat().st_size,path.stat().st_mtime_ns,receipt['sha256'])
    cached=_readers.get(path)
    if not cached or cached[1]!=stamp or cached[0].closed:
        if cached:cached[0].close()
        for other,(reader,_) in list(_readers.items()):
            if other!=path:reader.close();_readers.pop(other,None)
        stream=gzip.open(path,'rb');_readers[path]=(stream,stamp)
    else:stream=cached[0]
    if stream.tell()!=offset:stream.seek(offset)
    events=[]
    for _ in range(limit):
        line=stream.readline()
        if not line:break
        events.append(json.loads(line))
    end=stream.tell();finished=not stream.peek(1)
    with db.transaction():
        current=db.execute("SELECT cleanup_offset FROM get_storage_archives WHERE id=%s AND state='verified' FOR UPDATE",(ident,)).fetchone()
        if not current or current[0]!=offset:return 0
        if kind=='membership':
            if not source_safe(db,dataset):raise RuntimeError('Source dataset is still in use; membership retained')
            db.execute("UPDATE get_datasets SET state='archived',source_config=source_config||'{\"membership_storage\":\"s3\"}'::jsonb WHERE id=%s",(dataset,))
            ids=[e['member']['id'] for e in events]
            changed=db.execute('DELETE FROM get_dataset_domains WHERE dataset_id=%s AND id=ANY(%s)',(dataset,ids)).rowcount
        else:
            # Generation and attempt identity protect results replaced after the
            # archival snapshot; tasks and immutable receipts remain untouched.
            db.execute('CREATE TEMP TABLE IF NOT EXISTS cold_gc(task_id bigint,attempt_id uuid,generation bigint,snapshot jsonb) ON COMMIT DELETE ROWS')
            with db.cursor() as cursor:
                with cursor.copy('COPY cold_gc FROM STDIN') as copy:
                    for event in events:
                        r=event['result'];copy.write_row((r['task_id'],r['attempt_id'],r['generation'],json.dumps(r)))
            changed=db.execute('''DELETE FROM get_results r USING cold_gc c,get_tasks t
                WHERE r.task_id=c.task_id AND r.attempt_id=c.attempt_id AND r.generation=c.generation
                AND t.id=r.task_id AND t.state<>'leased' AND to_jsonb(r)=c.snapshot ''').rowcount
        db.execute('''UPDATE get_storage_archives SET cleanup_offset=%s,cleaned_rows=cleaned_rows+%s,
            state=CASE WHEN %s THEN 'compacted' ELSE state END,cleaned_at=CASE WHEN %s THEN now() ELSE cleaned_at END,error=NULL WHERE id=%s''',(end,changed,finished,finished,ident))
    if finished:
        stream.close();_readers.pop(path,None);path.unlink(missing_ok=True);_trusted.pop(path,None)
    return changed


def restore_membership(db,dataset,directory,s3=None):
    """Explicit recovery only: never schedules a run or changes corpus ownership."""
    dataset=UUID(str(dataset))
    archives=db.execute("SELECT id,receipt FROM get_storage_archives WHERE dataset_id=%s AND kind='membership' AND state='compacted' ORDER BY after_key",(dataset,)).fetchall()
    if not archives:raise ValueError('No verified membership archive')
    for ident,receipt in archives:
        path=local_archive(receipt,directory,ident,s3)
        with gzip.open(path,'rt') as stream:
            batch=[]
            for line in stream:
                batch.append(json.loads(line)['member'])
                if len(batch)>=1000:_restore_batch(db,dataset,batch);batch=[]
            if batch:_restore_batch(db,dataset,batch)
    with db.transaction():
        expected=db.execute("SELECT sum(archived_rows) FROM get_storage_archives WHERE dataset_id=%s AND kind='membership' AND state='compacted'",(dataset,)).fetchone()[0]
        actual=db.execute('SELECT count(*) FROM get_dataset_domains WHERE dataset_id=%s',(dataset,)).fetchone()[0]
        if actual!=expected:raise RuntimeError('Restored membership count mismatch')
        db.execute("UPDATE get_datasets SET state='ready',source_config=source_config||'{\"membership_storage\":\"restored\"}'::jsonb WHERE id=%s",(dataset,))


def _restore_batch(db,dataset,rows):
    with db.transaction():
        db.execute('SELECT id FROM get_datasets WHERE id=%s FOR UPDATE',(dataset,))
        for row in rows:
            if str(row['dataset_id'])!=str(dataset):raise ValueError('Archive dataset mismatch')
            existing=db.execute('SELECT dataset_id,domain_id FROM get_dataset_domains WHERE id=%s',(row['id'],)).fetchone()
            if existing and (str(existing[0]),existing[1])!=(str(dataset),row['domain_id']):raise RuntimeError('Restored member identity collision')
            db.execute('INSERT INTO get_dataset_domains(id,dataset_id,domain_id) OVERRIDING SYSTEM VALUE VALUES(%s,%s,%s) ON CONFLICT(dataset_id,domain_id) DO NOTHING',(row['id'],dataset,row['domain_id']))


def status(db):
    return db.execute('''SELECT json_build_object('verified_archives',count(*) FILTER(WHERE state IN ('verified','compacted')),
        'pending_archives',count(*) FILTER(WHERE state='pending'),'cleanup_pending',count(*) FILTER(WHERE state='verified'),
        'archived_rows',coalesce(sum(archived_rows),0),'cleaned_rows',coalesce(sum(cleaned_rows),0),
        'last_verified_at',max(verified_at),'last_cleanup_at',max(cleaned_at),
        'cleanup_error',(SELECT detail FROM get_storage_progress WHERE name LIKE 'gc_%' AND detail->>'state'='retrying' ORDER BY updated_at DESC LIMIT 1),
        'maintenance',(SELECT detail FROM get_storage_progress WHERE name='disk_reclaim'),
        'last_error',(SELECT error FROM get_storage_archives WHERE error IS NOT NULL ORDER BY created_at DESC LIMIT 1)) FROM get_storage_archives''').fetchone()[0]


def background_ready(db,root):
    """Yield cold I/O to foreground projection except during disk recovery."""
    soft,paused=db.execute('SELECT soft_free_gib,disk_paused FROM get_pipeline_config WHERE id=1').fetchone()
    root=Path(root)
    if not root.exists():root=root.parent if root.parent.exists() else Path('/')
    if paused or shutil.disk_usage(root).free<soft*1024**3:return True
    health=db.execute('SELECT projection_lag_seconds,extract(epoch FROM now()-observed_at) FROM get_pipeline_health WHERE id=1').fetchone()
    return bool(health and float(health[0])<=30 and float(health[1])<=30)


def main():
    import psycopg
    parser=argparse.ArgumentParser();parser.add_argument('--kind',choices=['results','membership'],default='results')
    parser.add_argument('--directory',type=Path,default=Path('/var/lib/internet-map/cold-archive'));parser.add_argument('--once',action='store_true');parser.add_argument('--restore-membership');args=parser.parse_args()
    logging.basicConfig(level=logging.INFO);health=Health('cold-'+args.kind)
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True,connect_timeout=5) as db:
        configure(db)
        if args.restore_membership:return restore_membership(db,args.restore_membership,args.directory)
        while True:
            try:
                if not background_ready(db,args.directory):
                    health.report(progress={'state':'waiting_for_projection'})
                    if args.once:return
                    time.sleep(5);continue
                result=archive(db,args.directory,args.kind,progress=health.pulse)
                health.report(progress=result)
                if args.once:return
                if result['state'] in ('idle','busy'):time.sleep(5)
            except Exception as error:
                if infrastructure_error(error):raise
                health.report('retrying',type(error).__name__);logging.exception('Cold archive retained for retry')
                if args.once:raise
                time.sleep(10)

if __name__=='__main__':main()
