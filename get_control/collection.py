"""Durable source leases shared by the CNC fleet; the controller owns dedup.

Workers download official CC partitions or perform one serialized CT request.
A fenced upload commits candidates and its checkpoint in the same transaction.
"""
import json
import time
import urllib.error
from .domain import normalize

SCHEMA='''
CREATE TABLE IF NOT EXISTS get_collection_config (
 id integer PRIMARY KEY CHECK(id=1),enabled boolean NOT NULL DEFAULT false
);
INSERT INTO get_collection_config(id) VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_collection_jobs (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,kind text NOT NULL CHECK(kind IN ('parquet','crtsh')),
 source_id bigint UNIQUE REFERENCES get_wp_campaign_sources(id),seed text,
 state text NOT NULL DEFAULT 'ready',owner text REFERENCES get_workers(id),generation bigint NOT NULL DEFAULT 0,
 expires_at timestamptz NOT NULL DEFAULT 'epoch',retry_at timestamptz NOT NULL DEFAULT 'epoch',
 result jsonb,error text,updated_at timestamptz NOT NULL DEFAULT now(),
 CHECK((kind='parquet' AND source_id IS NOT NULL AND seed IS NULL) OR (kind='crtsh' AND source_id IS NULL AND seed IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS get_collection_ct_seed ON get_collection_jobs(seed) WHERE kind='crtsh';
CREATE INDEX IF NOT EXISTS get_collection_pending ON get_collection_jobs(state,retry_at,id);
'''


def enabled(db):
    return bool(db.execute('SELECT enabled FROM get_collection_config WHERE id=1').fetchone()[0])


def enqueue(db):
    # Only untouched parquet sources use the distinct-host cursor format. The
    # existing vertices stream and every committed checkpoint remain unchanged.
    return db.execute("""INSERT INTO get_collection_jobs(kind,source_id)
        SELECT 'parquet',id FROM get_wp_campaign_sources
        WHERE kind='parquet' AND cursor=0 AND NOT exhausted
        ON CONFLICT(source_id) DO NOTHING""").rowcount


def claim(db,owner):
    from . import campaign
    with db.transaction():
        db.execute('SELECT id FROM get_workers WHERE id=%s FOR UPDATE',(owner,))
        if not enabled(db):return None
        row=db.execute("SELECT id,kind,source_id,seed,generation FROM get_collection_jobs WHERE owner=%s AND state='leased' AND expires_at>now() ORDER BY id LIMIT 1 FOR UPDATE",(owner,)).fetchone()
        if row:return describe(db,row)
        if campaign.target_gate(db) or not campaign.collecting_allowed(db):return None
        if db.execute('SELECT state FROM get_wp_campaign WHERE id=1').fetchone()[0]!='running':return None
        # Collection yields to the primary GET run once the first corpus is ready.
        # All eight coresets are available for scan; resume collection after it.
        if campaign.managed_dispatch(db):
            resources=db.execute('SELECT resources FROM get_workers WHERE id=%s',(owner,)).fetchone()[0] or {}
            if resources.get('cpu_percent',0)>90:return None
            available=resources.get('available_memory_bytes',0)
            if available and available<320*1024**2:return None
        elif db.execute("SELECT 1 FROM get_wp_campaign_corpora WHERE state IN ('ready','running') LIMIT 1").fetchone():return None
        row=db.execute("""SELECT id,kind,source_id,seed,generation FROM get_collection_jobs
            WHERE ((state='ready' AND retry_at<=now()) OR (state='leased' AND expires_at<=now()))
            ORDER BY CASE WHEN kind='crtsh' THEN 0 ELSE 1 END,id FOR UPDATE SKIP LOCKED LIMIT 1""").fetchone()
        if not row:return None
        ident,kind,source,seed,generation=row;generation+=1
        db.execute("UPDATE get_collection_jobs SET state='leased',owner=%s,generation=%s,expires_at=now()+interval '120 seconds',updated_at=now() WHERE id=%s",(owner,generation,ident))
        return describe(db,(ident,kind,source,seed,generation))


def describe(db,row):
    ident,kind,source,seed,generation=row
    value={'id':ident,'kind':kind,'generation':generation,'seed':seed,'limit':10000}
    if source:
        url,cursor=db.execute('SELECT url,cursor FROM get_wp_campaign_sources WHERE id=%s',(source,)).fetchone()
        value.update(url=url,cursor=cursor,format='distinct_hosts_v1')
    return value


def heartbeat(db,owner,ident,generation):
    return bool(db.execute("""UPDATE get_collection_jobs SET expires_at=now()+interval '120 seconds',updated_at=now()
        WHERE id=%s AND owner=%s AND generation=%s AND state='leased' AND expires_at>now() RETURNING id""",(ident,owner,generation)).fetchone())


def submit(db,owner,body):
    from . import campaign
    ident=int(body['id']);generation=int(body['generation'])
    with db.transaction():
        row=db.execute("SELECT kind,source_id,seed FROM get_collection_jobs WHERE id=%s AND owner=%s AND generation=%s AND state='leased' AND expires_at>now() FOR UPDATE",(ident,owner,generation)).fetchone()
        if not row:return {'accepted':False,'stale':True}
        kind,source,seed=row
        if body.get('error'):
            error=body['error']
            if not isinstance(error,dict):raise ValueError('Expected source error')
            code=error.get('http_status');code=code if type(code) is int and 400<=code<=599 else None
            db.execute("UPDATE get_collection_jobs SET state=%s,result=%s::jsonb,error=%s,retry_at=now()+interval '5 minutes',updated_at=now() WHERE id=%s",('done' if kind=='crtsh' else 'ready',json.dumps({'error':{'http_status':code,'invalid':error.get('invalid') is True,'worker':owner}}),'Remote source fetch failed',ident))
            return {'accepted':True,'finished':True}
        hosts=body.get('hosts')
        if not isinstance(hosts,list) or len(hosts)>(100000 if kind=='crtsh' else 10000) or any(not isinstance(h,str) or len(h)>253 for h in hosts):raise ValueError('Invalid source host list')
        if kind=='crtsh':
            names=sorted(set(normalize(h) for h in hosts))
            if any(h!=seed and not h.endswith('.'+seed) for h in names):raise ValueError('CT name outside seed scope')
            digest=body.get('sha256','')
            if len(digest)!=64 or any(c not in '0123456789abcdef' for c in digest):raise ValueError('Invalid CT source digest')
            result={'hosts':names,'sha256':digest,'stats':{'worker':owner}}
            db.execute("UPDATE get_collection_jobs SET state='done',result=%s::jsonb,error=NULL,updated_at=now() WHERE id=%s",(json.dumps(result),ident))
            return {'accepted':True,'finished':True}
        after=body.get('cursor');eof=body.get('eof')
        if type(after) is not int or after<0 or type(eof) is not bool or (not hosts and not eof):raise ValueError('Invalid source cursor')
        cursor=db.execute('SELECT cursor FROM get_wp_campaign_sources WHERE id=%s FOR UPDATE',(source,)).fetchone()[0]
        if cursor==after+len(hosts) and after<cursor:return {'accepted':True,'cursor':cursor,'finished':False,'replayed':True}
        if after!=cursor:raise ValueError('Source checkpoint changed')
        if not campaign.collecting_allowed(db) or db.execute("SELECT state FROM get_wp_campaign WHERE id=1").fetchone()[0]!='running':return {'accepted':False,'paused':True}
        campaign.add_batch(db,source,after,hosts,len(hosts),eof)
        db.execute("UPDATE get_collection_jobs SET state=%s,expires_at=now()+interval '120 seconds',updated_at=now(),error=NULL WHERE id=%s",('done' if eof else 'leased',ident))
        return {'accepted':True,'cursor':after+len(hosts),'finished':eof}


class RemoteCTClient:
    """One campaign CT thread schedules network work on the same CNC fleet."""
    def __init__(self,db,waiting=None):self.db=db;self.waiting=waiting or (lambda reason:None)
    def fetch(self,seed):
        seed=normalize(seed)
        self.db.execute("INSERT INTO get_collection_jobs(kind,seed) VALUES ('crtsh',%s) ON CONFLICT DO NOTHING",(seed,))
        # Failed requests can retry after the existing provider/cache backoff.
        self.db.execute("UPDATE get_collection_jobs SET state='ready',result=NULL,error=NULL,retry_at='epoch',owner=NULL WHERE seed=%s AND state='done' AND (result ? 'error' OR updated_at<now()-interval '24 hours')",(seed,))
        deadline=time.monotonic()+1200
        while time.monotonic()<deadline:
            state,result=self.db.execute("SELECT state,result FROM get_collection_jobs WHERE seed=%s",(seed,)).fetchone()
            if state=='done':
                if result.get('error'):
                    error=result['error']
                    if error.get('invalid'):raise ValueError('Remote CT response exceeds bounded source limits')
                    if error.get('http_status'):raise urllib.error.HTTPError('https://crt.sh/',error['http_status'],'Remote source error',{},None)
                    raise OSError('Remote CT source unavailable')
                return result['hosts'],result['sha256'],result['stats']
            self.waiting('waiting_worker');time.sleep(1)
        raise TimeoutError('Remote CT request remains queued; checkpoint retained')
