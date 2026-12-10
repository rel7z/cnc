"""Durable standalone public-homepage WordPress campaign; no cloud credentials.

One DB advisory-lock leader supplies bounded CC runs and one serialized crt.sh
expansion thread. Campaign-owned run creation and source cursors commit together.
"""
import argparse
import gzip
import hashlib
import itertools
import json
import logging
import os
from pathlib import Path
import shutil
import time
from urllib.parse import urlsplit
from urllib.request import urlopen
from uuid import uuid4
from . import blocks,commoncrawl,crtsh,ingest,wordpress_live,collection,pipeline
from .domain import normalize
from .service_health import Health,infrastructure_error,configure as configure_session

SOURCE='https://data.commoncrawl.org/projects/hyperlinkgraph/cc-main-2026-sep-oct-nov/domain/cc-main-2026-sep-oct-nov-domain-vertices.txt.gz'
SCHEMA='''
CREATE TABLE IF NOT EXISTS get_wp_campaign (
 id integer PRIMARY KEY CHECK(id=1),target bigint NOT NULL,state text NOT NULL DEFAULT 'running',
 worker text NOT NULL,canary_size integer NOT NULL DEFAULT 1000,batch_size integer NOT NULL DEFAULT 50000,
 error text,next_discovery timestamptz NOT NULL DEFAULT 'epoch',updated_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE get_wp_campaign ADD COLUMN IF NOT EXISTS collect_before_scan bigint NOT NULL DEFAULT 0;
ALTER TABLE get_wp_campaign ADD COLUMN IF NOT EXISTS collected_hosts bigint NOT NULL DEFAULT 0;
ALTER TABLE get_wp_campaign ADD COLUMN IF NOT EXISTS collected_initialized boolean NOT NULL DEFAULT false;
CREATE TABLE IF NOT EXISTS get_wp_campaign_sources (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,url text NOT NULL UNIQUE,kind text NOT NULL,
 cursor bigint NOT NULL DEFAULT 0,exhausted boolean NOT NULL DEFAULT false,retry_at timestamptz NOT NULL DEFAULT 'epoch',
 error text,sha256 text,created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS get_wp_campaign_batches (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,kind text NOT NULL,source_id bigint REFERENCES get_wp_campaign_sources(id),
 dataset_id uuid NOT NULL UNIQUE REFERENCES get_datasets(id),run_id uuid UNIQUE REFERENCES get_runs(id),
 parent_dataset uuid REFERENCES get_datasets(id),seed_after bigint,seed_through bigint,has_more boolean,
 error text,retry_at timestamptz NOT NULL DEFAULT 'epoch',created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE get_wp_campaign_batches ADD COLUMN IF NOT EXISTS prepared boolean NOT NULL DEFAULT false;
UPDATE get_wp_campaign_batches SET prepared=true WHERE NOT prepared AND (kind='cc' OR run_id IS NOT NULL);
CREATE INDEX IF NOT EXISTS get_wp_campaign_source_history ON get_wp_campaign_batches(source_id,id DESC);
CREATE TABLE IF NOT EXISTS get_wp_campaign_claims (
 domain_id bigint PRIMARY KEY REFERENCES get_domains(id),dataset_id uuid NOT NULL REFERENCES get_datasets(id)
);
CREATE INDEX IF NOT EXISTS get_wp_campaign_claim_owner ON get_wp_campaign_claims(dataset_id,domain_id);
CREATE TABLE IF NOT EXISTS get_wp_campaign_ct (
 dataset_id uuid PRIMARY KEY REFERENCES get_datasets(id),cursor bigint NOT NULL DEFAULT 0,exhausted boolean NOT NULL DEFAULT false,
 active_dataset uuid REFERENCES get_datasets(id)
);
CREATE TABLE IF NOT EXISTS get_wp_campaign_corpora (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,dataset_id uuid NOT NULL UNIQUE REFERENCES get_datasets(id),
 run_id uuid UNIQUE REFERENCES get_runs(id),target bigint NOT NULL,hosts bigint NOT NULL DEFAULT 0,
 state text NOT NULL DEFAULT 'collecting',created_at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE get_wp_campaign_claims ADD COLUMN IF NOT EXISTS corpus_id bigint REFERENCES get_wp_campaign_corpora(id);
CREATE INDEX IF NOT EXISTS get_wp_campaign_unassigned ON get_wp_campaign_claims(dataset_id,domain_id) WHERE corpus_id IS NULL;
ALTER TABLE get_wp_campaign_batches ADD COLUMN IF NOT EXISTS corpus_merged boolean NOT NULL DEFAULT false;
'''


def worker_ids(worker):
    return None if worker=='all' else [worker]


def configure(db,worker,target=10000000,canary=1000,batch=50000,allow_worker_change=False,collect_before_scan=None,managed=None):
    if managed is not None and type(managed) is not bool:raise ValueError('Invalid dispatch mode')
    if not 1<=target<=100000000 or not 1<=canary<=batch<=100000:raise ValueError('Invalid campaign limits')
    if collect_before_scan is not None and (type(collect_before_scan) is not int or not 0<=collect_before_scan<=1000000000):raise ValueError('Invalid candidate collection target')
    from .schema import initialize
    initialize(db)
    with db.transaction():
        old=db.execute('SELECT worker,target,canary_size,batch_size FROM get_wp_campaign WHERE id=1 FOR UPDATE').fetchone()
        if old:
            if old[1:]!=(target,canary,batch):raise ValueError('Existing target/canary/batch configuration differs; progress is never silently reset')
            if old[0]!=worker:
                if not allow_worker_change:raise ValueError('Worker selector differs; use --allow-worker-change explicitly')
                db.execute('UPDATE get_wp_campaign SET worker=%s,updated_at=now() WHERE id=1',(worker,))
                if worker=='all':
                    db.execute("UPDATE get_runs SET policy=policy-'worker_ids' WHERE state IN ('running','paused') AND id IN (SELECT run_id FROM get_wp_campaign_batches UNION SELECT run_id FROM get_wp_campaign_corpora)")
                else:
                    db.execute("UPDATE get_runs SET policy=policy||%s::jsonb WHERE state IN ('running','paused') AND id IN (SELECT run_id FROM get_wp_campaign_batches UNION SELECT run_id FROM get_wp_campaign_corpora)",(json.dumps({'worker_ids':[worker]}),))
                logging.info('Campaign worker selector changed %s -> %s; source cursors and completed runs preserved',old[0],worker)
        db.execute('INSERT INTO get_wp_campaign(id,target,worker,canary_size,batch_size) VALUES (1,%s,%s,%s,%s) ON CONFLICT DO NOTHING',(target,worker,canary,batch))
        if managed is not None:
            db.execute("UPDATE get_wp_campaign SET managed_dispatch=%s,state=CASE WHEN %s AND state='canary_failed' THEN 'running' ELSE state END WHERE id=1",(managed,managed))
        if collect_before_scan is not None:
            db.execute('UPDATE get_wp_campaign SET collect_before_scan=%s WHERE id=1',(collect_before_scan,))
        if not collection_ready(db):
            db.execute("UPDATE get_runs SET state='paused',policy=policy||'{\"campaign_staged_pause\":true}'::jsonb WHERE state='running' AND id IN (SELECT run_id FROM get_wp_campaign_batches UNION SELECT run_id FROM get_wp_campaign_corpora)")
        db.execute("INSERT INTO get_wp_campaign_sources(url,kind) VALUES (%s,'vertices') ON CONFLICT DO NOTHING",(SOURCE,))
    initialize_claim_count(db)


def initialize_claim_count(db):
    if db.execute('SELECT collected_initialized FROM get_wp_campaign WHERE id=1').fetchone()[0]:return
    key='internet-map-initialize-claims'
    db.execute('SELECT pg_advisory_lock(hashtext(%s))',(key,))
    total=0;after=0
    try:
        before=db.execute('SELECT collected_hosts FROM get_wp_campaign WHERE id=1').fetchone()[0]
        while True:
            maximum,count=db.execute('SELECT max(domain_id),count(*) FROM (SELECT domain_id FROM get_wp_campaign_claims WHERE domain_id>%s ORDER BY domain_id LIMIT 10000) s',(after,)).fetchone()
            if not count:break
            total+=count;after=maximum
            db.execute("INSERT INTO get_storage_progress(name,cursor,detail) VALUES('claims_initialization',%s,jsonb_build_object('counted',%s::bigint)) ON CONFLICT(name) DO UPDATE SET cursor=excluded.cursor,detail=excluded.detail,updated_at=now()",(after,total))
    finally:db.execute('SELECT pg_advisory_unlock(hashtext(%s))',(key,))
    # Writers use the shared advisory gate before inserting claims. After the
    # scan unlocks, account for any commits that reached the campaign row first.
    with db.transaction():
        current,initialized=db.execute('SELECT collected_hosts,collected_initialized FROM get_wp_campaign WHERE id=1 FOR UPDATE').fetchone()
        if not initialized:db.execute('UPDATE get_wp_campaign SET collected_hosts=%s,collected_initialized=true WHERE id=1',(total+current-before,))


def managed_dispatch(db):
    row=db.execute('SELECT managed_dispatch FROM get_wp_campaign WHERE id=1').fetchone()
    return bool(row and row[0])


def available_workers(db,worker):
    if worker!='all':return 1
    return db.execute("SELECT count(*) FROM get_workers WHERE NOT revoked AND heartbeat_at>now()-interval '30 seconds' AND resources->>'protocol'='dataset_blocks_v1'").fetchone()[0]


def collection_ready(db):
    if managed_dispatch(db):return True
    goal=db.execute('SELECT collect_before_scan FROM get_wp_campaign WHERE id=1').fetchone()[0]
    if not goal:return True
    return bool(db.execute("SELECT 1 FROM get_wp_campaign_corpora WHERE state IN ('ready','running') LIMIT 1").fetchone())


def collecting_allowed(db):
    if managed_dispatch(db):
        return db.execute("SELECT count(*)<4 OR coalesce(bool_or(state='collecting'),false) FROM get_wp_campaign_corpora WHERE state IN ('ready','collecting')").fetchone()[0]
    if not db.execute('SELECT collect_before_scan FROM get_wp_campaign WHERE id=1').fetchone()[0]:return True
    return db.execute("SELECT count(*)<2 OR coalesce(bool_or(state='collecting'),false) FROM get_wp_campaign_corpora WHERE state!='completed'").fetchone()[0]


def merge_corpus(db,batch_id,dataset):
    # Caller holds campaign row FOR UPDATE. Incoming set remains <=100k; only
    # the corpus is large. Its membership insert never rescans the whole corpus.
    goal=db.execute('SELECT collect_before_scan FROM get_wp_campaign WHERE id=1').fetchone()[0]
    if not goal:return
    db.execute("SET LOCAL work_mem='32MB'")
    while True:
        pending=db.execute('SELECT 1 FROM get_wp_campaign_claims WHERE dataset_id=%s AND corpus_id IS NULL LIMIT 1',(dataset,)).fetchone()
        if not pending:
            db.execute('UPDATE get_wp_campaign_batches SET corpus_merged=true WHERE id=%s',(batch_id,));return
        corpus=db.execute("SELECT id,dataset_id,target-hosts FROM get_wp_campaign_corpora WHERE state='collecting' ORDER BY id FOR UPDATE LIMIT 1").fetchone()
        if not corpus:
            if not collecting_allowed(db):return
            ident=uuid4()
            db.execute("INSERT INTO get_datasets(id,name,source_type,state,source_config) VALUES (%s,%s,'legacy','uploading',%s::jsonb)",(ident,'WordPress candidate corpus · '+str(goal),json.dumps({'system':'wordpress_campaign_corpus','candidate_target':goal,'scan_after_import':False})))
            corpus=db.execute('INSERT INTO get_wp_campaign_corpora(dataset_id,target) VALUES (%s,%s) RETURNING id,dataset_id,target',(ident,goal)).fetchone()
        ident,corpus_dataset,room=corpus
        chosen=db.execute('SELECT domain_id FROM get_wp_campaign_claims WHERE dataset_id=%s AND corpus_id IS NULL ORDER BY domain_id LIMIT %s',(dataset,room)).fetchall()
        ids=[row[0] for row in chosen]
        # IDs are the ordered prefix of this <=100k owner set. Direct indexed
        # predicates avoid a badly estimated semi-join against INSERT RETURNING
        # under the stale1k statistics seen on the real controller.
        db.execute('INSERT INTO get_dataset_domains(dataset_id,domain_id) SELECT %s,unnest(%s::bigint[])',(corpus_dataset,ids))
        inserted=db.execute('UPDATE get_wp_campaign_claims SET corpus_id=%s WHERE dataset_id=%s AND corpus_id IS NULL AND domain_id<=%s',(ident,dataset,ids[-1])).rowcount
        if inserted!=len(ids):raise RuntimeError('Corpus assignment changed during locked transaction')
        db.execute("UPDATE get_wp_campaign_corpora SET hosts=hosts+%s,state=CASE WHEN hosts+%s>=target THEN 'ready' ELSE 'collecting' END WHERE id=%s",(inserted,inserted,ident))
        db.execute('UPDATE get_datasets SET unique_domains=unique_domains+%s,valid_rows=valid_rows+%s WHERE id=%s',(inserted,inserted,corpus_dataset))


def dispatch_record(db):
    db.execute("INSERT INTO get_storage_progress(name,cursor) VALUES('continuous_dispatch',1) ON CONFLICT(name) DO UPDATE SET cursor=get_storage_progress.cursor+1,updated_at=now()")


def release_corpus(db,min_workers=1):
    with db.transaction():
        continuous=managed_dispatch(db)
        worker,state=db.execute('SELECT worker,state FROM get_wp_campaign WHERE id=1'+('' if continuous else ' FOR UPDATE')).fetchone()
        if state!='running':return
        db.execute("UPDATE get_wp_campaign_corpora c SET state='completed' FROM get_runs r WHERE r.id=c.run_id AND r.state='completed' AND c.state='running'")
        pending=db.execute('''SELECT b.id,b.dataset_id FROM get_wp_campaign_batches b WHERE b.prepared AND NOT b.corpus_merged AND b.run_id IS NULL ORDER BY b.id LIMIT 1 FOR UPDATE''').fetchone()
        if pending:merge_corpus(db,*pending)
        if continuous:
            # A pack size is not a minimum-work barrier. Freeze the current
            # membership snapshot and release it as soon as a worker is ready.
            db.execute("UPDATE get_wp_campaign_corpora SET state='ready',target=hosts WHERE state='collecting' AND hosts>0")
            pending_count=db.execute("SELECT count(*) FROM (SELECT 1 FROM get_run_datasets d JOIN get_runs r ON r.id=d.run_id WHERE r.state='running' AND NOT d.exhausted LIMIT 4) q").fetchone()[0]
            if pending_count>=4:return
        elif db.execute("SELECT 1 FROM get_wp_campaign_corpora WHERE state='running' LIMIT 1").fetchone():return
        if worker=='all':
            fresh=db.execute("SELECT count(*) FROM get_workers WHERE NOT revoked AND heartbeat_at>now()-interval '30 seconds' AND resources->>'protocol'='dataset_blocks_v1'").fetchone()[0]
            if fresh<(1 if continuous else min_workers):return
        corpus=db.execute("SELECT id,dataset_id,hosts FROM get_wp_campaign_corpora WHERE state='ready' ORDER BY id FOR UPDATE SKIP LOCKED LIMIT 1").fetchone()
        if not corpus:return
        ident,dataset,count=corpus
        if continuous:
            worker,state=db.execute('SELECT worker,state FROM get_wp_campaign WHERE id=1 FOR SHARE').fetchone()
            if state!='running':return
        db.execute("UPDATE get_datasets SET state='ready' WHERE id=%s",(dataset,))
        slots=max(1,available_workers(db,worker))*2
        size=max(64,min(5000,(count+slots-1)//slots)) if continuous else 50000
        run=blocks.create_run(db,'WordPress scan · '+str(count)+' hosts',[dataset],worker_ids(worker),size=size)
        db.execute("UPDATE get_wp_campaign_corpora SET run_id=%s,state='running' WHERE id=%s",(run,ident))
        if continuous:dispatch_record(db)


def release_staged(db,min_workers=1):
    if managed_dispatch(db):
        with db.transaction():
            db.execute("UPDATE get_runs SET state='running',policy=policy-'campaign_staged_pause' WHERE state='paused' AND policy->>'campaign_staged_pause'='true' AND EXISTS(SELECT 1 FROM get_wp_campaign c WHERE c.id=1 AND c.state='running')")
    if db.execute('SELECT collect_before_scan FROM get_wp_campaign WHERE id=1').fetchone()[0]:
        if not target_gate(db):release_corpus(db,min_workers)
        return
    if not collection_ready(db) or target_gate(db):return
    worker,state=db.execute('SELECT worker,state FROM get_wp_campaign WHERE id=1').fetchone()
    if state!='running':return
    continuous=managed_dispatch(db)
    if worker=='all':
        fresh=db.execute("SELECT count(*) FROM get_workers WHERE NOT revoked AND heartbeat_at>now()-interval '30 seconds' AND resources->>'protocol'='dataset_blocks_v1'").fetchone()[0]
        if fresh<(1 if continuous else min_workers):return
    with db.transaction():
        db.execute("UPDATE get_runs SET state='running',policy=policy-'campaign_staged_pause' WHERE state='paused' AND policy->>'campaign_staged_pause'='true' AND id IN (SELECT run_id FROM get_wp_campaign_batches UNION SELECT run_id FROM get_wp_campaign_corpora)")
    if not continuous and not canary_ready(db):return
    for kind in ('cc','ct'):
        if continuous:
            pending=db.execute("SELECT count(*) FROM (SELECT 1 FROM get_wp_campaign_batches b JOIN get_runs r ON r.id=b.run_id WHERE b.kind=%s AND r.state='running' AND EXISTS(SELECT 1 FROM get_run_datasets d WHERE d.run_id=r.id AND NOT d.exhausted) LIMIT 4) q",(kind,)).fetchone()[0]
            if pending>=4:continue
        elif not capacity(db,kind):continue
        with db.transaction():
            # Serialize releasing with target/config changes; the batch row and
            # new run link commit together, including after a scheduler crash.
            worker,state=db.execute('SELECT worker,state FROM get_wp_campaign WHERE id=1 FOR SHARE').fetchone()
            if state!='running':return
            row=db.execute('''SELECT b.id,b.dataset_id,d.unique_domains FROM get_wp_campaign_batches b JOIN get_datasets d ON d.id=b.dataset_id
                WHERE b.kind=%s AND b.prepared AND b.run_id IS NULL AND d.state='ready' AND d.unique_domains>0
                ORDER BY b.id FOR UPDATE OF b SKIP LOCKED LIMIT 1''',(kind,)).fetchone()
            if row:
                ident,dataset,count=row
                run=blocks.create_run(db,'Staged '+kind+' WordPress homepage collection',[dataset],worker_ids(worker),size=max(64,min(5000,(count+max(1,available_workers(db,worker))*2-1)//(max(1,available_workers(db,worker))*2))) if continuous else min(5000,count))
                db.execute('UPDATE get_wp_campaign_batches SET run_id=%s WHERE id=%s',(run,ident))
                if continuous:dispatch_record(db)


def target_gate(db):
    with db.transaction():
        row=db.execute('SELECT target,state FROM get_wp_campaign WHERE id=1 FOR UPDATE').fetchone()
        count=db.execute('SELECT unique_hosts FROM get_wordpress_live_progress WHERE id=1').fetchone()[0]
        if count>=row[0]:
            db.execute("UPDATE get_wp_campaign SET state='target_reached',error=NULL,updated_at=now() WHERE id=1")
            # Paused runs accept in-flight uploads, but suppress new dispatch.
            db.execute("UPDATE get_runs SET state='paused' WHERE state='running' AND id IN (SELECT run_id FROM get_wp_campaign_batches WHERE run_id IS NOT NULL UNION SELECT run_id FROM get_wp_campaign_corpora WHERE run_id IS NOT NULL)")
            return True
        return row[1]=='target_reached'


def capacity(db,kind):
    return db.execute('''SELECT count(*) FROM get_wp_campaign_batches b JOIN get_runs r ON r.id=b.run_id
        WHERE b.kind=%s AND r.state IN ('running','paused','stopping')''',(kind,)).fetchone()[0]<2


def canary_ready(db):
    if not collection_ready(db):return True
    row=db.execute('''SELECT r.state,c.http_responses FROM get_wp_campaign_batches b JOIN get_runs r ON r.id=b.run_id
        JOIN get_run_commits c ON c.run_id=r.id WHERE b.kind='cc' ORDER BY b.id LIMIT 1''').fetchone()
    if not row:return True
    if row[0]!='completed':return False
    if not row[1]:
        db.execute("UPDATE get_wp_campaign SET state='canary_failed',error='Canary completed without HTTP responses; inspect DNS/network before widening',updated_at=now() WHERE id=1")
        return False
    return True


# domain_id is a non-null PK. Materialize this dataset's bounded ownership set
# once, then hash membership tests; never correlate a fresh 50k claim table
# against every candidate when planner statistics still describe 1k old rows.
PRUNE_CLAIMS_SQL='''WITH owned AS MATERIALIZED (
    SELECT domain_id FROM get_wp_campaign_claims WHERE dataset_id=%s
), pruned AS (
    DELETE FROM get_dataset_domains WHERE dataset_id=%s
    AND domain_id NOT IN (SELECT domain_id FROM owned) RETURNING domain_id
) UPDATE get_datasets SET unique_domains=(SELECT count(*) FROM owned)
    WHERE id=%s RETURNING unique_domains'''


def claim_members(db,dataset):
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock_shared(hashtext('internet-map-initialize-claims'))")
        # At most100k candidates per batch; bounded hash memory avoids a
        # disk-materialized NOT IN subplan under a low server work_mem default.
        db.execute("SET LOCAL work_mem='32MB'")
        db.execute('''INSERT INTO get_wp_campaign_claims(domain_id,dataset_id)
            SELECT domain_id,dataset_id FROM get_dataset_domains WHERE dataset_id=%s ORDER BY domain_id
            ON CONFLICT DO NOTHING''',(dataset,))
        return db.execute(PRUNE_CLAIMS_SQL,(dataset,dataset,dataset)).fetchone()[0]


def add_batch(db,source,after,values,consumed,eof=False):
    """Transactional source checkpoint + memberships + run: no crash gap."""
    with db.transaction():
        row=db.execute('SELECT cursor FROM get_wp_campaign_sources WHERE id=%s FOR UPDATE',(source,)).fetchone()
        if row[0]!=after:raise ValueError('Source checkpoint changed')
        continuous=managed_dispatch(db)
        campaign=db.execute('SELECT worker,canary_size,batch_size,state FROM get_wp_campaign WHERE id=1'+('' if continuous else ' FOR UPDATE')).fetchone()
        if campaign[3]!='running':return None
        dataset=uuid4();hosts=[];invalid=0
        for v in values:
            try:hosts.append(normalize(v).removeprefix('www.'))
            except (ValueError,UnicodeError):invalid+=1
        config={'provider':'wordpress_campaign','source_id':source,'after':after,'through':after+consumed,'content':'domains-only','scan_after_import':False}
        db.execute("INSERT INTO get_datasets(id,name,source_type,state,source_config) VALUES (%s,%s,'legacy','ready',%s::jsonb)",(dataset,'Common Crawl batch '+str(source)+':'+str(after),json.dumps(config)))
        ingest.commit_batch(db,dataset,hosts,invalid,consumed,new_only=False)
        added=claim_members(db,dataset)
        run=blocks.create_run(db,'CC WordPress homepage collection',[dataset],worker_ids(campaign[0]),size=min(5000,max(1,added))) if added and not managed_dispatch(db) and collection_ready(db) and not db.execute('SELECT collect_before_scan>0 FROM get_wp_campaign WHERE id=1').fetchone()[0] else None
        batch_id=db.execute("INSERT INTO get_wp_campaign_batches(kind,source_id,dataset_id,run_id,prepared) VALUES ('cc',%s,%s,%s,true) RETURNING id",(source,dataset,run)).fetchone()[0]
        merge_corpus(db,batch_id,dataset)
        if added:db.execute('INSERT INTO get_wp_campaign_ct(dataset_id) VALUES (%s)',(dataset,))
        db.execute('UPDATE get_wp_campaign_sources SET cursor=%s,exhausted=%s,error=NULL WHERE id=%s',(after+consumed,eof,source))
        db.execute('UPDATE get_wp_campaign SET collected_hosts=collected_hosts+%s WHERE id=1',(added,))
        return str(run) if run else None


class Reader:
    def __init__(self,root,progress=None):self.root=Path(root);self.current=None;self.iterator=None;self.position=0;self.handle=None;self.progress=progress or (lambda amount=1:None)
    def close(self):
        if self.handle:self.handle.close()
        self.current=None;self.iterator=None;self.position=0;self.handle=None
    def path(self,url):return self.root/(hashlib.sha256(url.encode()).hexdigest()+('.gz' if url.endswith('.gz') else '.parquet'))
    def download(self,url):
        parsed=urlsplit(url)
        if parsed.scheme!='https' or parsed.hostname!='data.commoncrawl.org' or parsed.query or parsed.fragment:raise ValueError('Expected official public Common Crawl source')
        if not (parsed.path.startswith('/projects/hyperlinkgraph/') and parsed.path.endswith('domain-vertices.txt.gz') or parsed.path.startswith('/cc-index/table/cc-main/warc/') and parsed.path.endswith('.parquet')):raise ValueError('Unexpected source path')
        self.root.mkdir(parents=True,exist_ok=True);path=self.path(url)
        if path.is_file():return path
        temp=path.with_suffix(path.suffix+'.partial');sha=hashlib.sha256();size=0
        with urlopen(url,timeout=60) as response,temp.open('wb') as out:
            if urlsplit(response.url).hostname!='data.commoncrawl.org':raise ValueError('Unexpected source redirect')
            while block:=response.read(1024*1024):
                size+=len(block)
                if size>4*1024**3:raise ValueError('Source exceeds 4 GiB cache budget')
                sha.update(block);out.write(block);self.progress(len(block))
            out.flush();os.fsync(out.fileno())
        os.replace(temp,path)
        meta=path.with_suffix(path.suffix+'.json');meta.write_text(json.dumps({'source_url':url,'bytes':size,'sha256':sha.hexdigest()}))
        return path
    def read(self,url,kind,cursor,count):
        if self.current!=url or self.position!=cursor:
            self.close();path=self.download(url)
            if kind=='vertices':
                self.iterator=ingest.records(path,'commoncrawl_vertices',None)
                for n,_ in enumerate(itertools.islice(self.iterator,cursor)):
                    if n%10000==0:self.progress(10000)
            else:
                import duckdb
                self.handle=duckdb.connect(config={'memory_limit':'256MB','threads':'1'})
                self.handle.execute('SELECT url_host_name FROM read_parquet(?) WHERE url_host_name IS NOT NULL OFFSET ?',(str(path),cursor))
                def rows():
                    while chunk:=self.handle.fetchmany(10000):
                        for row in chunk:yield row[0]
                self.iterator=rows()
            self.current=url;self.position=cursor
        values=list(itertools.islice(self.iterator,count));self.position+=len(values);self.progress(len(values))
        return values,len(values)<count


def discover(db):
    # Avoid rediscovering/restarting finished collections; URLs are durable keys.
    if not db.execute('SELECT next_discovery<=now() FROM get_wp_campaign WHERE id=1').fetchone()[0]:return
    try:
        available=commoncrawl.collections()
        # Add at most one new collection per refresh. Manifest partition URLs are
        # queued, not all downloaded/imported before the first run.
        for collection in available:
            prefix='https://data.commoncrawl.org/cc-index/table/cc-main/warc/crawl='+collection['id']+'/'
            if db.execute('SELECT 1 FROM get_wp_campaign_sources WHERE url LIKE %s LIMIT 1',(prefix+'%',)).fetchone():continue
            listing=commoncrawl.manifest(collection['id'])
            with db.transaction():
                with db.cursor() as c:
                    c.executemany("INSERT INTO get_wp_campaign_sources(url,kind) VALUES (%s,'parquet') ON CONFLICT DO NOTHING",[('https://data.commoncrawl.org/'+p,) for p in listing['paths']])
            break
        db.execute("UPDATE get_wp_campaign SET next_discovery=now()+interval '6 hours',error=NULL,updated_at=now() WHERE id=1")
    except Exception as error:
        if infrastructure_error(error):raise
        db.execute("UPDATE get_wp_campaign SET next_discovery=now()+interval '5 minutes',error='Common Crawl discovery unavailable; retrying',updated_at=now() WHERE id=1")
        logging.exception('CC manifest discovery failed')


def cc_tick(db,reader):
    if pipeline.enabled(db) and pipeline.admission_credit(db,Path('/var/lib/internet-map'))['reason'] in ('disk_soft','disk_hard'):return
    continuous=managed_dispatch(db)
    if target_gate(db) or not collecting_allowed(db) or (not continuous and ((not db.execute('SELECT collect_before_scan FROM get_wp_campaign WHERE id=1').fetchone()[0] and not capacity(db,'cc')) or not canary_ready(db))):return
    state,canary,batch=db.execute('SELECT state,canary_size,batch_size FROM get_wp_campaign WHERE id=1').fetchone()
    if state!='running':return
    first=not db.execute("SELECT 1 FROM get_wp_campaign_batches WHERE kind='cc' LIMIT 1").fetchone()
    source=db.execute("SELECT id,url,kind,cursor FROM get_wp_campaign_sources WHERE NOT exhausted AND retry_at<=now() AND NOT EXISTS(SELECT 1 FROM get_collection_jobs j WHERE j.source_id=get_wp_campaign_sources.id) AND (kind!='dataset' OR EXISTS(SELECT 1 FROM get_datasets d WHERE d.id::text=substring(url FROM 9) AND d.state='ready')) ORDER BY CASE WHEN %s THEN CASE WHEN kind='dataset' THEN 0 ELSE 1 END ELSE 0 END,coalesce((SELECT max(b.id) FROM get_wp_campaign_batches b WHERE b.source_id=get_wp_campaign_sources.id),0),id LIMIT 1",(first,)).fetchone()
    if not source:
        discover(db)
        if collection.enabled(db):collection.enqueue(db)
        return
    ident,url,kind,cursor=source
    try:
        size=canary if first else batch
        if kind=='dataset':
            rows=db.execute('''SELECT m.id,d.host FROM get_dataset_domains m JOIN get_domains d ON d.id=m.domain_id
                WHERE m.dataset_id=%s AND m.id>%s ORDER BY m.id LIMIT %s''',(url[8:],cursor,size)).fetchall()
            values=[r[1] for r in rows];consumed=rows[-1][0]-cursor if rows else 0;eof=len(rows)<size
        else:
            values,eof=reader.read(url,kind,cursor,size);consumed=len(values)
        add_batch(db,ident,cursor,values,consumed,eof)
        if eof and kind!='dataset':
            reader.close();reader.path(url).unlink(missing_ok=True)
    except Exception as error:
        from .capacity import CapacityHeld,hold
        if isinstance(error,CapacityHeld):hold(db,error);return
        if infrastructure_error(error):raise
        reader.close()
        db.execute("UPDATE get_wp_campaign_sources SET error=%s,retry_at=now()+interval '5 minutes' WHERE id=%s",(type(error).__name__+': '+str(error)[:200],ident))
        logging.exception('CC source failed; checkpoint retained')
        # A blocked vertices endpoint should not prevent trying official indexes.
        discover(db)


def ct_tick(db,root,client=None):
    if pipeline.enabled(db) and pipeline.admission_credit(db,Path('/var/lib/internet-map'))['reason'] in ('disk_soft','disk_hard'):return
    continuous=managed_dispatch(db)
    if target_gate(db) or not collecting_allowed(db) or (not continuous and ((not db.execute('SELECT collect_before_scan FROM get_wp_campaign WHERE id=1').fetchone()[0] and not capacity(db,'ct')) or not canary_ready(db))):return
    if db.execute('SELECT state FROM get_wp_campaign WHERE id=1').fetchone()[0]!='running':return
    parent=db.execute('''SELECT p.dataset_id,p.cursor,p.active_dataset FROM get_wp_campaign_ct p
        LEFT JOIN get_wp_campaign_batches b ON b.dataset_id=p.active_dataset
        WHERE NOT p.exhausted AND (b.retry_at IS NULL OR b.retry_at<=now()) ORDER BY p.dataset_id LIMIT 1''').fetchone()
    if not parent:return
    dataset,after,active=parent
    if not active:
        with db.transaction():
            db.execute('SELECT dataset_id FROM get_wp_campaign_ct WHERE dataset_id=%s FOR UPDATE',(dataset,))
            result=crtsh.create(db,dataset,seed_limit=1,after=after,new_only=False)
            active=result['id']
            db.execute("INSERT INTO get_wp_campaign_batches(kind,dataset_id,parent_dataset,seed_after,seed_through,has_more) VALUES ('ct',%s,%s,%s,%s,%s)",(active,dataset,after,result['next_seed_cursor'],result['has_more_seeds']))
            db.execute('UPDATE get_wp_campaign_ct SET active_dataset=%s WHERE dataset_id=%s',(active,dataset))
    try:
        state=db.execute('SELECT state FROM get_datasets WHERE id=%s',(active,)).fetchone()[0]
        if state!='ready':crtsh.finish(db,active,ingest.Storage('local'),root,client)
        # The controller's startup importer may own this same dataset lock. A
        # no-op lock acquisition is not successful completion or a bad seed.
        if db.execute('SELECT state FROM get_datasets WHERE id=%s',(active,)).fetchone()[0]!='ready':return
        with db.transaction():
            row=db.execute('SELECT seed_through,has_more,run_id FROM get_wp_campaign_batches WHERE dataset_id=%s FOR UPDATE',(active,)).fetchone()
            if row[2] is None:
                continuous=managed_dispatch(db)
                campaign=db.execute('SELECT worker,state FROM get_wp_campaign WHERE id=1'+('' if continuous else ' FOR UPDATE')).fetchone()
                if campaign[1]!='running':return
                worker=campaign[0]
                count=claim_members(db,active)
                run=blocks.create_run(db,'crt.sh WordPress homepage collection',[active],worker_ids(worker),size=5000) if count and not managed_dispatch(db) and collection_ready(db) and not db.execute('SELECT collect_before_scan>0 FROM get_wp_campaign WHERE id=1').fetchone()[0] else None
                batch_id=db.execute('UPDATE get_wp_campaign_batches SET run_id=%s,error=NULL,prepared=true WHERE dataset_id=%s RETURNING id',(run,active)).fetchone()[0]
                merge_corpus(db,batch_id,active)
                db.execute('UPDATE get_wp_campaign SET collected_hosts=collected_hosts+%s WHERE id=1',(count,))
            db.execute('UPDATE get_wp_campaign_ct SET cursor=%s,exhausted=%s,active_dataset=NULL WHERE dataset_id=%s',(row[0],not row[1],dataset))
    except Exception as error:
        from .capacity import CapacityHeld,hold
        if isinstance(error,CapacityHeld):hold(db,error);return
        if infrastructure_error(error):raise
        db.execute("UPDATE get_wp_campaign_batches SET error=%s,retry_at=now()+interval '5 minutes' WHERE dataset_id=%s",(type(error).__name__+': '+str(error)[:200],active))
        if isinstance(error,ValueError):
            # One oversized/invalid seed must not permanently block all later
            # seeds. Retain its failed dataset and explicit error audit.
            with db.transaction():
                through,more=db.execute('SELECT seed_through,has_more FROM get_wp_campaign_batches WHERE dataset_id=%s',(active,)).fetchone()
                db.execute('UPDATE get_wp_campaign_ct SET cursor=%s,exhausted=%s,active_dataset=NULL WHERE dataset_id=%s',(through,not more,dataset))
        logging.exception('crt.sh batch failed; retained for resume')


def main():
    import psycopg
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--worker',default='get-internet-map-local')
    parser.add_argument('--resume-settings',action='store_true',help='Use saved campaign settings on service restart')
    parser.add_argument('--allow-worker-change',action='store_true',help='Explicitly migrate only the worker selector/pending run affinity; preserve all progress')
    parser.add_argument('--collect-before-scan',type=int,default=None,help='Collect this many globally unique candidate hosts before releasing GET runs; explicit value updates only this gate')
    parser.add_argument('--min-workers',type=int,default=1,help='Minimum fresh block workers required at all-pool startup')
    parser.add_argument('--target',type=int,default=10000000);parser.add_argument('--canary-size',type=int,default=1000);parser.add_argument('--batch-size',type=int,default=50000)
    parser.add_argument('--adopt-dataset',action='append',default=[],help='Ready/importing existing source dataset to consume in bounded chunks without starting its own duplicate run')
    parser.add_argument('--root',type=Path,default=Path('/var/lib/internet-map/campaign'));parser.add_argument('--min-free-gib',type=int,default=25);parser.add_argument('--once',action='store_true')
    args=parser.parse_args();args.root.mkdir(parents=True,exist_ok=True)
    dsn=os.environ['GET_DATABASE_URL'];logging.basicConfig(level=logging.INFO)
    health=Health('campaign')
    with psycopg.connect(dsn,autocommit=True,connect_timeout=5) as db:
        configure_session(db)
        if not db.execute("SELECT pg_try_advisory_lock(hashtext('internet-map-wp-campaign'))").fetchone()[0]:raise RuntimeError('Campaign leader already running')
        if args.resume_settings:
            saved=db.execute('SELECT worker,target,canary_size,batch_size FROM get_wp_campaign WHERE id=1').fetchone()
            if saved:
                previous_worker,args.target,args.canary_size,args.batch_size=saved
                # The current service selects the live pool. A stale saved
                # single-worker alias must not fence a replacement deployment.
                args.allow_worker_change=args.allow_worker_change or previous_worker!=args.worker
        configure(db,args.worker,args.target,args.canary_size,args.batch_size,args.allow_worker_change,args.collect_before_scan,managed=True)
        from uuid import UUID
        for dataset in args.adopt_dataset:
            dataset=str(UUID(dataset))
            if not db.execute('SELECT 1 FROM get_datasets WHERE id=%s',(dataset,)).fetchone():raise ValueError('Unknown adopted dataset')
            db.execute("INSERT INTO get_wp_campaign_sources(url,kind) VALUES (%s,'dataset') ON CONFLICT DO NOTHING",('dataset:'+dataset,))
        from .source_lane import Lane
        lanes=[Lane(kind,dsn,args.root) for kind in ('cc','ct')]
        try:
            while True:
                if target_gate(db):return
                statuses={lane.kind:lane.tick() for lane in lanes}
                health.report(progress=statuses)
                if args.once:return
                time.sleep(1)
        finally:
            for lane in lanes:lane.close()



if __name__=='__main__':main()
