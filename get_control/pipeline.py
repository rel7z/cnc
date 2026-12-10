"""Durable result admission, independent of lease renewal and projections."""
import hashlib
import json
import shutil
import zlib
from datetime import datetime,timezone,timedelta
from pathlib import Path
from uuid import UUID
from . import store

SCHEMA='''
CREATE TABLE IF NOT EXISTS get_pipeline_config (
 id integer PRIMARY KEY CHECK(id=1),enabled boolean NOT NULL DEFAULT false,worker_ids jsonb,
 soft_free_gib integer NOT NULL DEFAULT 35,hard_free_gib integer NOT NULL DEFAULT 25,
 hot_seconds integer NOT NULL DEFAULT 1800,hot_bytes bigint NOT NULL DEFAULT 8589934592
);
INSERT INTO get_pipeline_config(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_pipeline_health(id integer PRIMARY KEY CHECK(id=1),projection_lag_seconds double precision NOT NULL DEFAULT 0,quarantined bigint NOT NULL DEFAULT 0,archive_lag_seconds double precision NOT NULL DEFAULT 0,observed_at timestamptz NOT NULL DEFAULT now());
INSERT INTO get_pipeline_health(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_block_leases (
 block_id uuid PRIMARY KEY REFERENCES get_blocks(id),owner text NOT NULL,generation bigint NOT NULL,expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS get_pipeline_members (
 run_id uuid NOT NULL,member_id bigint NOT NULL,dataset_id uuid NOT NULL,domain_id bigint NOT NULL,
 task_id bigint NOT NULL,state text NOT NULL DEFAULT 'new',attempts integer NOT NULL DEFAULT 0,
 generation bigint NOT NULL DEFAULT 0,due_at timestamptz NOT NULL DEFAULT 'epoch',
 PRIMARY KEY(run_id,member_id)
);
CREATE INDEX IF NOT EXISTS get_pipeline_member_task ON get_pipeline_members(task_id);
CREATE TABLE IF NOT EXISTS get_pipeline_receipts (
 run_id uuid NOT NULL,attempt_id uuid NOT NULL,task_id bigint NOT NULL,domain_id bigint NOT NULL,
 owner text NOT NULL,generation bigint NOT NULL,payload_sha256 text NOT NULL,outcome text NOT NULL,
 authoritative boolean NOT NULL,terminal boolean NOT NULL,received_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(run_id,attempt_id)
);
CREATE INDEX IF NOT EXISTS get_pipeline_receipt_identity ON get_pipeline_receipts(attempt_id);
CREATE INDEX IF NOT EXISTS get_pipeline_receipt_received ON get_pipeline_receipts(received_at) INCLUDE(authoritative,terminal);
CREATE INDEX IF NOT EXISTS get_pipeline_receipt_task ON get_pipeline_receipts(task_id,attempt_id);
CREATE TABLE IF NOT EXISTS get_pipeline_run_profiles(run_id uuid PRIMARY KEY,policy jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS get_pipeline_inbox (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,partition integer NOT NULL CHECK(partition BETWEEN 0 AND 63),
 run_id uuid NOT NULL,attempt_id uuid NOT NULL,task_id bigint NOT NULL,domain_id bigint NOT NULL,
 host text NOT NULL,owner text NOT NULL,generation bigint NOT NULL,outcome text NOT NULL,terminal boolean NOT NULL,block_id uuid,
 payload bytea,dataset_id uuid NOT NULL,protocol integer NOT NULL DEFAULT 2,received_at timestamptz NOT NULL DEFAULT now(),
 state text NOT NULL DEFAULT 'ready',failures integer NOT NULL DEFAULT 0,error text,projected_at timestamptz,archive_id uuid,
 UNIQUE(run_id,attempt_id)
);
ALTER TABLE get_pipeline_inbox SET (autovacuum_vacuum_scale_factor=0.02,autovacuum_analyze_scale_factor=0.02);
CREATE INDEX IF NOT EXISTS get_pipeline_ready ON get_pipeline_inbox(partition,id) WHERE state='ready';
CREATE INDEX IF NOT EXISTS get_pipeline_pending_archive ON get_pipeline_inbox(id) WHERE archive_id IS NULL AND payload IS NOT NULL;
CREATE INDEX IF NOT EXISTS get_pipeline_quarantine ON get_pipeline_inbox(id) WHERE state='quarantined';
CREATE INDEX IF NOT EXISTS get_pipeline_ready_age ON get_pipeline_inbox(received_at) WHERE state='ready';
CREATE INDEX IF NOT EXISTS get_pipeline_received ON get_pipeline_inbox(received_at);
CREATE INDEX IF NOT EXISTS get_pipeline_inbox_block ON get_pipeline_inbox(block_id,id);
CREATE INDEX IF NOT EXISTS get_pipeline_inbox_run ON get_pipeline_inbox(run_id,id);
CREATE INDEX IF NOT EXISTS get_pipeline_archive_rows ON get_pipeline_inbox(archive_id,id);
CREATE TABLE IF NOT EXISTS get_pipeline_counts (
 run_id uuid NOT NULL,partition integer NOT NULL,terminal bigint NOT NULL DEFAULT 0,responses bigint NOT NULL DEFAULT 0,
 attempts bigint NOT NULL DEFAULT 0,temporary bigint NOT NULL DEFAULT 0,wp_added bigint NOT NULL DEFAULT 0,
 verified bigint NOT NULL DEFAULT 0,probable bigint NOT NULL DEFAULT 0,
 applied_terminal bigint NOT NULL DEFAULT 0,applied_responses bigint NOT NULL DEFAULT 0,applied_attempts bigint NOT NULL DEFAULT 0,
 applied_temporary bigint NOT NULL DEFAULT 0,applied_wp bigint NOT NULL DEFAULT 0,applied_verified bigint NOT NULL DEFAULT 0,applied_probable bigint NOT NULL DEFAULT 0,
 PRIMARY KEY(run_id,partition)
);
CREATE TABLE IF NOT EXISTS get_pipeline_plugin_counts (
 run_id uuid NOT NULL,partition integer NOT NULL,slug text NOT NULL,sites bigint NOT NULL DEFAULT 0,matches bigint NOT NULL DEFAULT 0,
 applied_sites bigint NOT NULL DEFAULT 0,applied_matches bigint NOT NULL DEFAULT 0,PRIMARY KEY(run_id,partition,slug)
);
CREATE TABLE IF NOT EXISTS get_pipeline_search_counts (
 run_id uuid NOT NULL,partition integer NOT NULL,completed bigint NOT NULL DEFAULT 0,detected bigint NOT NULL DEFAULT 0,
 not_detected bigint NOT NULL DEFAULT 0,inconclusive bigint NOT NULL DEFAULT 0,
 applied_completed bigint NOT NULL DEFAULT 0,applied_detected bigint NOT NULL DEFAULT 0,applied_not_detected bigint NOT NULL DEFAULT 0,applied_inconclusive bigint NOT NULL DEFAULT 0,
 PRIMARY KEY(run_id,partition)
);
CREATE TABLE IF NOT EXISTS get_pipeline_archives (
 id uuid PRIMARY KEY,state text NOT NULL DEFAULT 'pending',receipt jsonb,metadata jsonb NOT NULL DEFAULT '{}',
 error text,created_at timestamptz NOT NULL DEFAULT now(),verified_at timestamptz
);
CREATE INDEX IF NOT EXISTS get_pipeline_archive_verified ON get_pipeline_archives(verified_at DESC);
CREATE TABLE IF NOT EXISTS get_pipeline_closed_blocks (
 block_id uuid PRIMARY KEY,run_id uuid NOT NULL,dataset_id uuid NOT NULL,after_cursor bigint NOT NULL,through_cursor bigint NOT NULL,
 owner text NOT NULL,generation bigint NOT NULL,closed_at timestamptz NOT NULL DEFAULT now(),compacted_at timestamptz
);
'''


def enabled(db,owner=None):
    return bool(db.execute('SELECT enabled AND (%s::text IS NULL OR worker_ids IS NULL OR worker_ids ? %s) FROM get_pipeline_config WHERE id=1',(owner,owner)).fetchone()[0])


def admission_credit(db,root):
    soft,hard,resume,paused=db.execute('SELECT soft_free_gib,hard_free_gib,resume_free_gib,disk_paused FROM get_pipeline_config WHERE id=1').fetchone()
    free=shutil.disk_usage(root).free/(1024**3)
    # Hysteresis persists across services/reboots; update only on transitions.
    target=free<soft or (paused and free<max(resume,soft))
    if target!=paused:
        db.execute('UPDATE get_pipeline_config SET disk_paused=%s WHERE id=1',(target,))
    state={'free_gib':round(free,1),'pause_below_gib':soft,'resume_at_gib':max(resume,soft),'disk_paused':target}
    if free<hard:return dict(state,credit=0,reason='disk_hard',new_blocks_allowed=False)
    health=db.execute('SELECT projection_lag_seconds,extract(epoch FROM now()-observed_at),quarantined,archive_lag_seconds FROM get_pipeline_health WHERE id=1').fetchone()
    lag=float(health[0]) if health else 0
    if health and (float(health[1])>30 or health[2]>1000 or health[3]>300):lag=max(31,lag)
    credit=32 if lag>120 else 128 if target or lag>30 else 8192
    return dict(state,credit=credit,reason='disk_soft' if target else 'projection_lag' if lag>30 else 'healthy',projection_lag_seconds=round(lag,2),new_blocks_allowed=not target)


def admit(db,owner,results,protocol=2):
    prepared=store.prepare_results(results)
    acknowledged=[r[2] for r in prepared]
    # Preserve receipt semantics across payload retries. Hashing/JSON work occurs
    # before the transaction; no projection joins or shared counter writes here.
    with db.transaction():
        db.execute('SET LOCAL synchronous_commit=on')
        from .receipt_ledger import filter_replays
        prepared=filter_replays(db,owner,prepared,protocol)
        if not prepared:return acknowledged
        db.execute('CREATE TEMP TABLE IF NOT EXISTS pipeline_incoming(id bigint,generation bigint,attempt_id uuid,outcome text,payload bytea,payload_sha256 text) ON COMMIT DELETE ROWS')
        with db.cursor() as cursor:
            with cursor.copy('COPY pipeline_incoming FROM STDIN') as copy:
                for row in prepared:copy.write_row((*row[:4],encode_payload(row[4]),row[5]))
        db.execute('ANALYZE pipeline_incoming')
        db.execute('INSERT INTO get_pipeline_run_profiles(run_id,policy) SELECT DISTINCT r.id,r.policy FROM get_runs r JOIN get_tasks t ON t.run_id=r.id JOIN pipeline_incoming i ON i.id=t.id ON CONFLICT DO NOTHING')
        db.execute('SELECT t.id FROM get_tasks t JOIN pipeline_incoming i ON i.id=t.id ORDER BY t.id FOR UPDATE OF t').fetchall()
        if db.execute('SELECT count(*) FROM pipeline_incoming i JOIN get_tasks t ON t.id=i.id').fetchone()[0]!=len(prepared):raise ValueError('Unknown task')
        collision=db.execute('''SELECT 1 FROM pipeline_incoming i JOIN get_tasks t ON t.id=i.id
            JOIN get_pipeline_receipts a ON a.attempt_id=i.attempt_id AND (a.run_id=t.run_id OR %s=2)
            WHERE a.run_id!=t.run_id OR a.task_id!=i.id OR a.owner!=%s OR a.generation!=i.generation OR a.outcome!=i.outcome OR a.payload_sha256!=i.payload_sha256 LIMIT 1''',(protocol,owner)).fetchone()
        legacy=db.execute('''SELECT 1 FROM pipeline_incoming i JOIN get_attempt_receipts a ON a.attempt_id=i.attempt_id
            WHERE a.task_id!=i.id OR a.owner!=%s OR a.generation!=i.generation OR a.outcome!=i.outcome OR a.payload_sha256!=i.payload_sha256 LIMIT 1''',(owner,)).fetchone()
        if collision or legacy:raise ValueError('Attempt identity reused')
        db.execute('''WITH fresh AS (
            INSERT INTO get_pipeline_receipts(run_id,attempt_id,task_id,domain_id,owner,generation,payload_sha256,outcome,authoritative,terminal)
            SELECT t.run_id,i.attempt_id,t.id,t.domain_id,%s,i.generation,i.payload_sha256,i.outcome,
                t.state='leased' AND t.owner=%s AND t.generation=i.generation AND t.expires_at>now(),
                i.outcome NOT IN ('dns_temporary','timeout','transport','rate_limited') OR t.attempts>=3
            FROM pipeline_incoming i JOIN get_tasks t ON t.id=i.id
            WHERE NOT EXISTS(SELECT 1 FROM get_attempt_receipts a WHERE a.attempt_id=i.attempt_id)
            ORDER BY t.run_id,i.attempt_id ON CONFLICT DO NOTHING RETURNING *
        ) INSERT INTO get_pipeline_inbox(partition,run_id,attempt_id,task_id,domain_id,host,owner,generation,outcome,terminal,payload,dataset_id,protocol)
            SELECT (get_byte(decode(md5(regexp_replace(d.host,'^www\\.','')),'hex'),0)::integer %% 64),
                a.run_id,a.attempt_id,a.task_id,a.domain_id,d.host,a.owner,a.generation,a.outcome,a.terminal,i.payload,t.dataset_id,%s
            FROM fresh a JOIN pipeline_incoming i USING(attempt_id) JOIN get_tasks t ON t.id=a.task_id
            JOIN get_runs r ON r.id=t.run_id JOIN get_domains d ON d.id=t.domain_id WHERE a.authoritative''',(owner,owner,protocol))
        # Only this transaction's newly admitted events transition tasks. Journal
        # projection cannot later depend on live task ownership or lease expiry.
        db.execute('''UPDATE get_tasks t SET
            state=CASE WHEN i.outcome IN ('dns_temporary','timeout','transport','rate_limited')
                THEN CASE WHEN r.state NOT IN ('running','paused') THEN 'cancelled' WHEN t.attempts<3 THEN 'ready' ELSE 'failed' END ELSE 'done' END,
            due_at=now()+(least(1800,10*power(2,least(t.attempts,7)))*interval '1 second'),owner=NULL,expires_at=NULL
            FROM pipeline_incoming i JOIN get_pipeline_receipts a ON a.attempt_id=i.attempt_id AND a.task_id=i.id
            JOIN get_runs r ON r.id=a.run_id WHERE t.id=i.id AND a.task_id=t.id AND a.run_id=t.run_id AND a.authoritative
                AND t.state='leased' AND t.owner=%s AND t.generation=i.generation''',(owner,))
        return acknowledged


def status(db):
    row=db.execute('''SELECT
        (SELECT extract(epoch FROM now()-received_at) FROM get_pipeline_inbox WHERE state='ready' ORDER BY received_at LIMIT 1),
        (SELECT count(*) FROM get_pipeline_inbox WHERE state='quarantined'),
        (SELECT count(*) FROM get_pipeline_archives WHERE state='pending'),
        (SELECT max(verified_at) FROM get_pipeline_archives),
        (SELECT extract(epoch FROM now()-created_at) FROM get_pipeline_archives WHERE state='pending' ORDER BY created_at LIMIT 1),
        (SELECT coalesce(sum(completed_count),0) FROM get_blocks),
        (SELECT count(*) FROM get_pipeline_receipts WHERE received_at>now()-interval '60 seconds' AND authoritative AND terminal),
        (SELECT count(*) FROM get_pipeline_receipts WHERE received_at>now()-interval '60 seconds' AND authoritative),
        pg_total_relation_size('get_pipeline_inbox')''').fetchone()
    names=('projection_lag_seconds','quarantined','pending_archives','last_archive_verified_at','archive_lag_seconds','durable_terminal_total','durable_terminal_last_60s','accepted_attempts_last_60s','inbox_bytes')
    result=dict(zip(names,row),enabled=enabled(db),ack_stage='durable')
    for key in names:
        if key!='last_archive_verified_at' and result[key] is not None:result[key]=float(result[key]) if key in ('projection_lag_seconds','archive_lag_seconds') else int(result[key])
    config=db.execute('SELECT hot_seconds,hot_bytes,worker_ids FROM get_pipeline_config WHERE id=1').fetchone()
    from .service_health import statuses
    disk_root=Path('/var/lib/internet-map')
    admission=admission_credit(db,disk_root if disk_root.exists() else Path('/'))
    scheduling=admission
    from .storage_retention import status as storage_status
    return dict(result,hot_seconds=config[0],hot_bytes=config[1],canary_workers=config[2],consumers=statuses(),scheduling=scheduling,storage=storage_status(db))


def admit_block(db,owner,ident,run,dataset,after,through,generation,results,protocol=2):
    """One compact state upsert, immutable receipts and a compressed journal.

    Block ownership is locked by the caller. Fresh members do not create/update
    legacy task rows, nor insert an intermediate state just to update it again.
    """
    store.prepare_results(results)
    db.execute('SET LOCAL plan_cache_mode=force_custom_plan')
    db.execute('INSERT INTO get_pipeline_run_profiles(run_id,policy) SELECT id,policy FROM get_runs WHERE id=%s ON CONFLICT DO NOTHING',(run,))
    members=[int(r['task_id']) for r in results]
    source=db.execute("""SELECT m.id,m.domain_id,d.host,t.id,t.state,t.attempts,t.generation,t.due_at
        FROM get_dataset_domains m JOIN get_domains d ON d.id=m.domain_id
        LEFT JOIN get_tasks t ON t.run_id=%s AND t.dataset_id=m.dataset_id AND t.domain_id=m.domain_id
        WHERE m.dataset_id=%s AND m.id=ANY(%s) AND m.id>%s AND m.id<=%s ORDER BY m.id""",(run,dataset,members,after,through)).fetchall()
    if len(source)!=len(members):raise ValueError('Member outside block')
    hostmap={row[0]:(row[1],row[2]) for row in source}
    states={row[0]:row for row in db.execute('SELECT member_id,task_id,state,attempts,generation,due_at FROM get_pipeline_members WHERE run_id=%s AND member_id=ANY(%s) ORDER BY member_id FOR UPDATE',(run,members)).fetchall()}
    missing=[row for row in source if row[0] not in states and row[3] is None]
    ids=iter(row[0] for row in db.execute("SELECT nextval(pg_get_serial_sequence('get_tasks','id')) FROM generate_series(1,%s)",(len(missing),)).fetchall())
    epoch=datetime.fromtimestamp(0,timezone.utc)
    for row in source:
        if row[0] not in states:states[row[0]]=(row[0],row[3] if row[3] is not None else next(ids),row[4] or 'new',row[5] or 0,row[6] or 0,row[7] or epoch)
    mapped=[dict(raw,task_id=states[int(raw['task_id'])][1],generation=generation*4+raw.get('attempt',1)) for raw in results]
    prepared=store.prepare_results(mapped)
    attempt_ids=[item[2] for item in prepared];receipt_map={}
    for row in db.execute('SELECT attempt_id,task_id,owner,generation,outcome,payload_sha256,authoritative FROM get_pipeline_receipts WHERE attempt_id=ANY(%s::uuid[]) AND (run_id=%s OR %s=2)',(attempt_ids,run,protocol)).fetchall():receipt_map.setdefault(str(row[0]),[]).append(row[1:])
    for row in db.execute('SELECT a.attempt_id,a.task_id,a.owner,a.generation,a.outcome,a.payload_sha256,a.authoritative FROM get_attempt_receipts a JOIN get_tasks t ON t.id=a.task_id WHERE a.attempt_id=ANY(%s::uuid[]) AND (%s=2 OR t.run_id=%s)',(attempt_ids,protocol,run)).fetchall():receipt_map.setdefault(str(row[0]),[]).append(row[1:])
    from . import receipt_ledger
    compact_receipts=receipt_ledger.find(db,attempt_ids,protocol,run)
    current=datetime.now(timezone.utc);persisted=[];discarded=[];retry=[];candidates=[];terminals=0
    for raw,item in zip(results,prepared):
        member=int(raw['task_id']);state=states[member];taskid=state[1];attempt=raw.get('attempt',1)
        if type(attempt) is not int or not 1<=attempt<=3:raise ValueError('Invalid attempt')
        receipts=receipt_map.get(item[2],[])
        compact=compact_receipts.get(item[2],[])
        if compact:
            expected=receipt_ledger.Receipt.from_legacy(run,item[2],taskid,owner,item[1],item[3],item[5],True,False,True)
            receipt_ledger.match(compact,expected)
        if receipts or compact:
            if any((r[0],r[1],r[2],r[3],r[4])!=(taskid,owner,item[1],item[3],item[5]) for r in receipts):raise ValueError('Attempt identity reused')
            persisted.append(item[2])
            if state[2]=='ready':retry.append({'id':member,'host':hostmap[member][1],'attempt':state[3]+1,'due_at':state[5].timestamp()})
            continue
        if state[2] in ('done','failed','cancelled'):
            discarded.append(item[2]);continue
        allowed=state[2]=='new' and attempt==1 or state[2]=='ready' and attempt==state[3]+1 and state[5]<=current or state[2]=='leased' and attempt==state[3] and state[4]==generation*4+attempt
        if not allowed:raise ValueError('Attempt sequence mismatch')
        terminal=item[3] not in ('dns_temporary','timeout','transport','rate_limited') or attempt>=3
        due=current+timedelta(seconds=min(1800,10*2**attempt))
        candidates.append((member,taskid,item[1],attempt,UUID(item[2]),item[3],encode_payload(item[4]),item[5],hostmap[member][0],hostmap[member][1],terminal,due))
        persisted.append(item[2]);terminals+=int(terminal)
        if not terminal:retry.append({'id':member,'host':hostmap[member][1],'attempt':attempt+1,'due_at':due.timestamp()})
    if candidates:
        db.execute('SET LOCAL synchronous_commit=on')
        db.execute('CREATE TEMP TABLE IF NOT EXISTS pipeline_block_input(member bigint,task_id bigint,generation bigint,attempt integer,attempt_id uuid,outcome text,payload bytea,sha256 text,domain_id bigint,host text,terminal boolean,due_at timestamptz) ON COMMIT DELETE ROWS')
        with db.cursor() as cursor:
            with cursor.copy('COPY pipeline_block_input FROM STDIN (FORMAT BINARY)') as copy:
                copy.set_types(['int8','int8','int8','int4','uuid','text','bytea','text','int8','text','bool','timestamptz'])
                for row in candidates:copy.write_row(row)
        db.execute('INSERT INTO get_pipeline_receipts(run_id,attempt_id,task_id,domain_id,owner,generation,payload_sha256,outcome,authoritative,terminal) SELECT %s,attempt_id,task_id,domain_id,%s,generation,sha256,outcome,true,terminal FROM pipeline_block_input ORDER BY attempt_id',(run,owner))
        db.execute("""INSERT INTO get_pipeline_inbox(partition,run_id,attempt_id,task_id,domain_id,host,owner,generation,outcome,terminal,payload,dataset_id,protocol,block_id)
            SELECT get_byte(decode(md5(regexp_replace(i.host,'^www\\.','')),'hex'),0)::integer %% 64,%s,i.attempt_id,i.task_id,i.domain_id,i.host,%s,
                i.generation,i.outcome,i.terminal,i.payload,%s,%s,%s FROM pipeline_block_input i""",(run,owner,dataset,protocol,ident))
        db.execute("""INSERT INTO get_pipeline_members(run_id,member_id,dataset_id,domain_id,task_id,state,attempts,generation,due_at)
            SELECT %s,member,%s,domain_id,task_id,CASE WHEN terminal THEN CASE WHEN outcome IN ('dns_temporary','timeout','transport','rate_limited') THEN 'failed' ELSE 'done' END ELSE 'ready' END,
                attempt,generation,due_at FROM pipeline_block_input ORDER BY member
            ON CONFLICT(run_id,member_id) DO UPDATE SET state=excluded.state,attempts=excluded.attempts,generation=excluded.generation,due_at=excluded.due_at""",(run,dataset))
        db.execute('UPDATE get_blocks SET completed_count=completed_count+%s WHERE id=%s',(terminals,ident))
    return {'ack_stage':'durable','persisted':persisted,'discarded':discarded,'retry':retry}


def encode_payload(text):return zlib.compress(text.encode('utf-8'),1)

def decode_payload(data):return json.loads(zlib.decompress(bytes(data)))
