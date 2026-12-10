"""Dataset/run ownership and batched GET queue operations."""
from datetime import datetime
from uuid import UUID, uuid4
import hashlib
import json
import math
from . import plugins,plugin_search,wordpress_live


def create_run(db,name,datasets,worker_ids=None,ranges=None,follow_import=False,plugin_slugs=None):
    if type(follow_import) is not bool:raise ValueError('follow_import must be boolean')
    ids=list(dict.fromkeys(str(x) for x in datasets))
    if not name.strip() or not ids:raise ValueError('Choose at least one ready dataset')
    worker_ids=list(dict.fromkeys(worker_ids or []))
    if any(not isinstance(x,str) for x in worker_ids):raise ValueError('Invalid workers')
    ranges=ranges or {}
    if not isinstance(ranges,dict) or any(str(k) not in ids for k in ranges):raise ValueError('Invalid dataset ranges')
    with db.transaction():
        if worker_ids:
            workers=db.execute('SELECT id FROM get_workers WHERE id=ANY(%s) AND NOT revoked',(worker_ids,)).fetchall()
            if len(workers)!=len(worker_ids):raise ValueError('Unknown or revoked worker')
        ready=db.execute("SELECT id FROM get_datasets WHERE id=ANY(%s::uuid[]) AND (state='ready' OR (%s AND state='importing' AND source_config->>'pre_normalized'='true' AND source_config ? 'raw_receipt')) FOR SHARE",(ids,follow_import)).fetchall()
        if len(ready)!=len(ids):raise ValueError('All datasets must be ready')
        selected=None
        if plugin_slugs is not None:
            if ranges or follow_import:raise ValueError('Plugin searches scan the complete all-time snapshot')
            selected=plugin_search.selection(db,ids,plugin_slugs)
            if not db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(plugin_search.DATASET,)).fetchone()[0]:raise ValueError('WordPress all-time dataset is empty')
        ident=uuid4()
        db.execute("INSERT INTO get_runs(id,name,state) VALUES (%s,%s,'running')",(ident,name.strip()))
        if selected is not None:
            total=db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(plugin_search.DATASET,)).fetchone()[0]
            db.execute('UPDATE get_runs SET policy=policy || %s::jsonb WHERE id=%s',(json.dumps({'plugin_slugs':selected,'plugin_match':'any','snapshot_domains':total}),ident))
            db.execute('INSERT INTO get_plugin_search_progress(run_id) VALUES (%s)',(ident,))
        if worker_ids:db.execute("UPDATE get_runs SET policy=policy || %s::jsonb WHERE id=%s",(json.dumps({'worker_ids':worker_ids}),ident))
        if follow_import:db.execute("UPDATE get_runs SET policy=policy || '{\"follow_import\":true}'::jsonb WHERE id=%s",(ident,))
        db.execute('INSERT INTO get_run_commits(run_id) VALUES (%s)',(ident,))
        db.execute('''INSERT INTO get_run_datasets(run_id,dataset_id,upper_cursor,follow_import)
            SELECT %s,d.id,coalesce((SELECT m.id FROM get_dataset_domains m WHERE m.dataset_id=d.id ORDER BY m.id DESC LIMIT 1),0),%s
            FROM get_datasets d WHERE d.id=ANY(%s::uuid[])''',(ident,follow_import,ids))
        for dataset,bounds in ranges.items():
            after=int(bounds['after']);through=int(bounds['through'])
            if after<0 or through<=after:raise ValueError('Invalid cursor range')
            updated=db.execute('UPDATE get_run_datasets SET cursor=%s,upper_cursor=%s WHERE run_id=%s AND dataset_id=%s AND upper_cursor>=%s RETURNING dataset_id',(after,through,ident,dataset,through)).fetchone()
            if not updated:raise ValueError('Range exceeds dataset snapshot')
    return str(ident)


def produce(db,limit=10000,high_water=300000,budgets=None,low_water=100000):
    """Set-based producer; optional pump budget avoids recounting on each batch."""
    with db.transaction():
        selected=db.execute('''SELECT rd.run_id,rd.dataset_id,rd.cursor,rd.upper_cursor,rd.follow_import,d.state
            FROM get_run_datasets rd JOIN get_runs r ON r.id=rd.run_id JOIN get_datasets d ON d.id=rd.dataset_id
            WHERE r.state='running' AND coalesce(r.policy->>'dispatch','tasks')!='dataset_blocks' AND NOT rd.exhausted ORDER BY rd.last_produced_at,rd.dataset_id
            FOR UPDATE OF rd SKIP LOCKED LIMIT 1''').fetchone()
        if not selected:return 0
        run,dataset,cursor,upper,following,dataset_state=selected
        waiting_import=following and dataset_state=='importing'
        if following:
            latest=db.execute('SELECT id FROM get_dataset_domains WHERE dataset_id=%s ORDER BY id DESC LIMIT 1',(dataset,)).fetchone()
            upper=latest[0] if latest else 0
            db.execute('UPDATE get_run_datasets SET upper_cursor=%s WHERE run_id=%s AND dataset_id=%s',(upper,run,dataset))
        if budgets is None:
            pending=db.execute("SELECT count(*) FROM (SELECT id FROM get_tasks WHERE run_id=%s AND state IN ('ready','leased') LIMIT %s) p",(run,high_water)).fetchone()[0]
            room=min(limit,high_water-pending)
        else:
            key=str(run)
            if budgets.get(key,0)<=0:
                row=db.execute('SELECT greatest(0,produced-first_claimed) FROM get_run_commits WHERE run_id=%s',(run,)).fetchone()
                pending=row[0] if row else high_water
                budgets[key]=high_water-pending if pending<=low_water else 0
            room=min(limit,budgets[key])
        if room<=0:
            db.execute('UPDATE get_run_datasets SET last_produced_at=now() WHERE run_id=%s AND dataset_id=%s',(run,dataset))
            return 0
        count,last,created=db.execute('''WITH batch AS MATERIALIZED (
            SELECT id,domain_id FROM get_dataset_domains
            WHERE dataset_id=%s AND id>%s AND id<=%s ORDER BY id LIMIT %s
        ), inserted AS (
            INSERT INTO get_tasks(run_id,dataset_id,domain_id)
            SELECT %s,%s,domain_id FROM batch WHERE true ON CONFLICT DO NOTHING RETURNING id
        ) SELECT count(*),max(id),(SELECT count(*) FROM inserted) FROM batch''',(dataset,cursor,upper,room,run,dataset)).fetchone()
        if not count:
            db.execute('UPDATE get_run_datasets SET exhausted=%s,last_produced_at=now() WHERE run_id=%s AND dataset_id=%s',(not waiting_import,run,dataset));return 0
        db.execute('UPDATE get_run_commits SET produced=produced+%s WHERE run_id=%s',(created,run))
        if budgets is not None:budgets[str(run)]-=count
        db.execute('UPDATE get_run_datasets SET cursor=%s,exhausted=%s,last_produced_at=now() WHERE run_id=%s AND dataset_id=%s',(last,not waiting_import and (count<room or last==upper),run,dataset))
        db.execute("SELECT pg_notify('get_work','ready')")
        return count


def claim(db,owner,capacity,retry_capacity=None):
    if type(capacity) is not int or not 1<=capacity<=8192:raise ValueError('Invalid capacity')
    retry_capacity=max(1,capacity//10) if retry_capacity is None else retry_capacity
    if type(retry_capacity) is not int or not 0<=retry_capacity<=capacity:raise ValueError('Invalid retry capacity')
    eligible="coalesce(r.policy->>'dispatch','tasks')!='dataset_blocks' AND t.state='ready' AND t.due_at<=now() AND r.state='running' AND (r.policy->'worker_ids' IS NULL OR r.policy->'worker_ids' ? %s)"
    with db.transaction():
        rows=db.execute('''WITH retry AS MATERIALIZED (
            SELECT t.id FROM get_tasks t JOIN get_runs r ON r.id=t.run_id WHERE '''+eligible+''' AND t.attempts>0
            ORDER BY t.due_at,t.id FOR UPDATE OF t SKIP LOCKED LIMIT %s
        ), fresh AS MATERIALIZED (
            SELECT t.id FROM get_tasks t JOIN get_runs r ON r.id=t.run_id WHERE '''+eligible+''' AND t.attempts=0
            ORDER BY t.due_at,t.id FOR UPDATE OF t SKIP LOCKED LIMIT (%s-(SELECT count(*) FROM retry))
        ), extra_retry AS MATERIALIZED (
            SELECT t.id FROM get_tasks t JOIN get_runs r ON r.id=t.run_id WHERE '''+eligible+''' AND t.attempts>0
                AND t.id NOT IN (SELECT id FROM retry)
            ORDER BY t.due_at,t.id FOR UPDATE OF t SKIP LOCKED
            LIMIT (%s-(SELECT count(*) FROM retry)-(SELECT count(*) FROM fresh))
        ), pick AS (SELECT id FROM (SELECT id FROM retry UNION ALL SELECT id FROM fresh UNION ALL SELECT id FROM extra_retry) candidates LIMIT %s), claimed AS (
            UPDATE get_tasks t SET state='leased',owner=%s,generation=t.generation+1,
            attempts=t.attempts+1,expires_at=now()+interval '120 seconds' FROM pick p WHERE t.id=p.id
            RETURNING t.id,t.generation,t.domain_id,t.attempts,t.run_id
        ), issued AS (
            INSERT INTO get_run_commits(run_id,first_claimed)
            SELECT run_id,count(*) FROM claimed WHERE attempts=1 GROUP BY run_id ORDER BY run_id
            ON CONFLICT(run_id) DO UPDATE SET first_claimed=get_run_commits.first_claimed+excluded.first_claimed
        ) SELECT c.id,c.generation,d.host,c.attempts FROM claimed c JOIN get_domains d ON d.id=c.domain_id''',
            (owner,retry_capacity,owner,capacity,owner,capacity,capacity,owner)).fetchall()
        db.execute('UPDATE get_workers SET heartbeat_at=now() WHERE id=%s',(owner,))
    return [dict(id=r[0],generation=r[1],host=r[2],attempt=r[3]) for r in rows]


def heartbeat(db,owner,leases,resources):
    if len(leases)>16384:raise ValueError('Too many leases')
    with db.transaction():
        # A heartbeat acknowledges every current lease, but extends only leases
        # with less than a minute remaining. Do not block result uploads on
        # thousands of expiry-index writes every two seconds.
        db.execute('''WITH due AS MATERIALIZED (
            SELECT t.id FROM get_tasks t
            JOIN jsonb_to_recordset(%s::jsonb) AS x(id bigint,generation bigint)
                ON t.id=x.id AND t.generation=x.generation
            WHERE t.owner=%s AND t.state='leased' AND t.expires_at>now()
                AND t.expires_at<now()+interval '60 seconds'
            ORDER BY t.id FOR UPDATE OF t SKIP LOCKED
        ) UPDATE get_tasks t SET expires_at=now()+interval '120 seconds'
            FROM due WHERE t.id=due.id''',(json.dumps(leases),owner))
        renewed=db.execute('''SELECT t.id FROM get_tasks t
            JOIN jsonb_to_recordset(%s::jsonb) AS x(id bigint,generation bigint)
                ON t.id=x.id AND t.generation=x.generation
            WHERE t.owner=%s AND t.state='leased' AND t.expires_at>now()''',(json.dumps(leases),owner)).fetchall()
        db.execute('UPDATE get_workers SET heartbeat_at=now(),resources=%s::jsonb WHERE id=%s',(json.dumps(resources),owner))
    return [r[0] for r in renewed]


OUTCOMES={'http_response','rate_limited','nxdomain','nodata','dns_temporary','timeout','transport','blocked','invalid','redirect_limit'}
HEADERS={'Server','Content-Type','Content-Length','Location','Link','X-Powered-By','Retry-After'}

def prepare_results(results):
    if not isinstance(results,list) or not 1<=len(results)<=1024:raise ValueError('Expected 1..1024 results')
    seen=set();seen_tasks=set();prepared=[]
    for r in results:
        outcome=r['outcome'];attempt_id=str(UUID(r['attempt_id']))
        if outcome not in OUTCOMES or attempt_id in seen:raise ValueError('Invalid result outcome or duplicate ID')
        task_id=int(r['task_id']);generation=int(r['generation'])
        key=(task_id,generation)
        if key in seen_tasks:raise ValueError('Duplicate task generation')
        seen_tasks.add(key);seen.add(attempt_id)
        UUID(attempt_id)
        if datetime.fromisoformat(r['observed_at']).tzinfo is None:raise ValueError('Observation time needs timezone')
        headers=r.get('headers',{})
        if not isinstance(headers,dict) or any(k not in HEADERS or not isinstance(v,str) for k,v in headers.items()) or sum(len(v) for v in headers.values())>8192:raise ValueError('Invalid headers')
        redirects=r.get('redirects',[])
        timings=r.get('timings',{})
        if not isinstance(redirects,list) or len(redirects)>3 or any(not isinstance(x,str) or len(x)>4096 for x in redirects):raise ValueError('Invalid redirects')
        if not isinstance(timings,dict) or any(not isinstance(x,(int,float)) or not math.isfinite(x) or x<0 for x in timings.values()):raise ValueError('Invalid timings')
        cms=r.get('cms',{})
        if not isinstance(cms,dict):raise ValueError('Invalid CMS evidence')
        if cms:
            if cms.get('name')!='wordpress' or cms.get('verdict') not in {'unknown','no_evidence','probable','verified'}:raise ValueError('Invalid CMS classification')
            if cms.get('version')!='wordpress-homepage-v1' or not isinstance(cms.get('complete'),bool):raise ValueError('Invalid CMS version')
            evidence=cms.get('evidence')
            if not isinstance(evidence,list) or len(evidence)>8 or any(not isinstance(x,str) or len(x)>200 for x in evidence):raise ValueError('Invalid CMS evidence')
        plugins.validate(r.get('plugin_scan'))
        status=r.get('status_code',0)
        if type(status) is not int or (status!=0 and not 100<=status<=999):raise ValueError('Invalid HTTP status')
        # Pre-serialize and hash outside the PostgreSQL transaction to minimize DB lock hold time.
        payload=json.dumps(r,sort_keys=True,separators=(',',':'))
        prepared.append((task_id,generation,attempt_id,outcome,payload,hashlib.sha256(payload.encode()).hexdigest()))
    return prepared


def submit(db,owner,results):
    prepared=prepare_results(results)
    acknowledged=[r[2] for r in prepared]
    with db.transaction():
        from .receipt_ledger import filter_replays
        prepared=filter_replays(db,owner,prepared)
        if not prepared:return acknowledged
        db.execute('CREATE TEMP TABLE IF NOT EXISTS get_incoming(id bigint,generation bigint,attempt_id uuid,outcome text,payload jsonb,payload_sha256 text) ON COMMIT DELETE ROWS')
        with db.cursor() as c:
            with c.copy('COPY get_incoming FROM STDIN') as copy:
                for row in prepared:
                    copy.write_row(row)
        # Autovacuum does not analyze session-local staging tables. Metadata
        # width otherwise makes a 1,024-result batch look several times larger.
        db.execute('ANALYZE get_incoming')
        if db.execute('SELECT count(*) FROM get_incoming i JOIN get_tasks t ON t.id=i.id').fetchone()[0]!=len(prepared):raise ValueError('Unknown task')
        # All result transactions lock tasks in the same order.
        db.execute('SELECT t.id FROM get_tasks t JOIN get_incoming i ON i.id=t.id ORDER BY t.id FOR UPDATE OF t').fetchall()
        collision=db.execute('''SELECT 1 FROM get_incoming i JOIN get_attempt_receipts a ON a.attempt_id=i.attempt_id
            WHERE a.task_id!=i.id OR a.generation!=i.generation OR a.owner!=%s OR a.outcome!=i.outcome OR a.payload_sha256!=i.payload_sha256 LIMIT 1''',(owner,)).fetchone()
        if collision:raise ValueError('Attempt identity reused')
        db.execute('''INSERT INTO get_attempt_receipts(attempt_id,task_id,owner,generation,authoritative,outcome,payload_sha256)
            SELECT i.attempt_id,i.id,%s,i.generation,
            t.state='leased' AND t.owner=%s AND t.generation=i.generation AND t.expires_at>now(),i.outcome,i.payload_sha256
            FROM get_incoming i JOIN get_tasks t ON t.id=i.id ON CONFLICT DO NOTHING''',(owner,owner))
        db.execute('''INSERT INTO get_results(task_id,attempt_id,generation,outcome,status_code,final_url,connected_ip,
            headers,redirects,timings,bytes_read,body_truncated,http_fallback,tls_failure,observed_at,cms,plugin_scan)
            SELECT i.id,i.attempt_id,i.generation,i.outcome,(i.payload->>'status_code')::int,i.payload->>'final_url',
            i.payload->>'connected_ip',coalesce(i.payload->'headers','{}'::jsonb),coalesce(i.payload->'redirects','[]'::jsonb),
            coalesce(i.payload->'timings','{}'::jsonb),coalesce((i.payload->>'bytes_read')::bigint,0),
            coalesce((i.payload->>'body_truncated')::boolean,false),coalesce((i.payload->>'http_fallback')::boolean,false),
            left(i.payload->>'tls_failure',1024),(i.payload->>'observed_at')::timestamptz,coalesce(i.payload->'cms','{}'::jsonb),i.payload->'plugin_scan'
            FROM (SELECT DISTINCT ON(id) * FROM get_incoming ORDER BY id,generation DESC) i JOIN get_attempt_receipts a ON a.attempt_id=i.attempt_id WHERE a.authoritative
            ON CONFLICT(task_id) DO UPDATE SET attempt_id=excluded.attempt_id,generation=excluded.generation,
            outcome=excluded.outcome,status_code=excluded.status_code,final_url=excluded.final_url,connected_ip=excluded.connected_ip,
            headers=excluded.headers,redirects=excluded.redirects,timings=excluded.timings,bytes_read=excluded.bytes_read,
            body_truncated=excluded.body_truncated,http_fallback=excluded.http_fallback,tls_failure=excluded.tls_failure,
            cms=excluded.cms,plugin_scan=excluded.plugin_scan,observed_at=excluded.observed_at,received_at=now() WHERE get_results.generation<excluded.generation''')
        db.execute("""INSERT INTO get_wordpress_origins(origin)
            SELECT DISTINCT lower(substring(i.payload->>'final_url' from '^https?://[^/?#]+'))||'/' AS origin
            FROM get_incoming i JOIN get_attempt_receipts a ON a.attempt_id=i.attempt_id JOIN get_tasks t ON t.id=i.id
            WHERE a.authoritative AND t.state='leased' AND t.owner=%s AND t.generation=i.generation
                AND i.outcome='http_response' AND i.payload->'cms'->>'verdict'='verified'
                AND i.payload->>'final_url'~'^https?://'
            ORDER BY origin ON CONFLICT DO NOTHING""",(owner,))
        if any(r.get('plugin_scan') is not None for r in results):plugins.record(db,owner)
        wordpress_live.record(db,owner)
        plugin_search.record(db,owner)
        db.execute("""WITH updated AS (
            UPDATE get_tasks t SET
            state=CASE WHEN i.outcome IN ('dns_temporary','timeout','transport','rate_limited')
                THEN CASE WHEN NOT EXISTS(SELECT 1 FROM get_runs r WHERE r.id=t.run_id AND r.state IN ('running','paused')) THEN 'cancelled' WHEN t.attempts<3 THEN 'ready' ELSE 'failed' END ELSE 'done' END,
            due_at=now()+(least(1800,10*power(2,least(t.attempts,7))) * interval '1 second'),owner=NULL,expires_at=NULL
            FROM get_incoming i JOIN get_attempt_receipts a ON a.attempt_id=i.attempt_id
            WHERE t.id=i.id AND a.authoritative AND t.state='leased' AND t.owner=%s AND t.generation=i.generation
            RETURNING t.id,t.run_id,t.generation,t.state
        ), totals AS MATERIALIZED (
            SELECT u.run_id,count(*) FILTER(WHERE u.state IN ('done','failed')) AS terminals,
                count(*) AS attempts,count(*) FILTER(WHERE i.outcome IN ('dns_temporary','timeout','transport','rate_limited')) AS temporary,
                count(*) FILTER(WHERE u.state IN ('done','failed') AND (i.payload->>'status_code')::int BETWEEN 100 AND 599) AS responses,
                count(*) FILTER(WHERE u.state IN ('done','failed') AND i.payload->'cms'->>'verdict'='verified') AS verified,
                count(*) FILTER(WHERE u.state IN ('done','failed') AND i.payload->'cms'->>'verdict'='probable') AS probable
            FROM updated u JOIN get_incoming i ON i.id=u.id AND i.generation=u.generation
            GROUP BY u.run_id
        ), aggregate AS (
            INSERT INTO get_run_commits(run_id,persisted_terminal,http_responses,wordpress_verified,wordpress_probable,attempts,temporary_attempts)
            SELECT run_id,terminals,responses,verified,probable,attempts,temporary FROM totals ORDER BY run_id
            ON CONFLICT(run_id) DO UPDATE SET
                persisted_terminal=get_run_commits.persisted_terminal+excluded.persisted_terminal,
                attempts=get_run_commits.attempts+excluded.attempts,temporary_attempts=get_run_commits.temporary_attempts+excluded.temporary_attempts,
                http_responses=get_run_commits.http_responses+excluded.http_responses,
                wordpress_verified=get_run_commits.wordpress_verified+excluded.wordpress_verified,
                wordpress_probable=get_run_commits.wordpress_probable+excluded.wordpress_probable,updated_at=now()
            RETURNING run_id
        ) INSERT INTO get_commit_seconds(run_id,second,persisted_terminal,http_responses,attempts,temporary_attempts)
            SELECT t.run_id,date_trunc('second',now()),t.terminals,t.responses,t.attempts,t.temporary FROM totals t JOIN aggregate a ON a.run_id=t.run_id ORDER BY t.run_id
            ON CONFLICT(run_id,second) DO UPDATE SET
                persisted_terminal=get_commit_seconds.persisted_terminal+excluded.persisted_terminal,
                http_responses=get_commit_seconds.http_responses+excluded.http_responses,
                attempts=get_commit_seconds.attempts+excluded.attempts,temporary_attempts=get_commit_seconds.temporary_attempts+excluded.temporary_attempts""",(owner,))
        return acknowledged


def maintenance(db):
    with db.transaction():
        db.execute('''WITH expired AS (SELECT id FROM get_tasks WHERE state='leased' AND expires_at<now()
            ORDER BY expires_at FOR UPDATE SKIP LOCKED LIMIT 10000)
            UPDATE get_tasks t SET state='ready',owner=NULL,expires_at=NULL FROM expired e WHERE t.id=e.id''')
        db.execute('''UPDATE get_runs r SET state='completed',finished_at=now() WHERE r.state='running'
            AND NOT EXISTS(SELECT 1 FROM get_run_datasets d WHERE d.run_id=r.id AND NOT d.exhausted)
            AND NOT EXISTS(SELECT 1 FROM get_tasks t WHERE t.run_id=r.id AND t.state IN ('ready','leased'))
            AND NOT EXISTS(SELECT 1 FROM get_blocks b WHERE b.run_id=r.id AND b.state='leased')''')
        db.execute("""WITH pending AS (
            SELECT t.id FROM get_tasks t JOIN get_runs r ON r.id=t.run_id
            WHERE t.state='ready' AND r.state IN ('stopping','stopped')
            ORDER BY t.id FOR UPDATE OF t SKIP LOCKED LIMIT 10000
        ) UPDATE get_tasks t SET state='cancelled' FROM pending p WHERE t.id=p.id""")
        db.execute("UPDATE get_runs r SET state='stopped',finished_at=now() WHERE state='stopping' AND NOT EXISTS(SELECT 1 FROM get_tasks t WHERE t.run_id=r.id AND state IN ('ready','leased'))")
        db.execute("UPDATE get_blocks b SET state='cancelled',expires_at=NULL FROM get_runs r WHERE b.run_id=r.id AND r.state IN ('stopping','stopped')")
        db.execute("DELETE FROM get_commit_seconds WHERE second<now()-interval '7 days'")
        # Receipt retention belongs to result_archive.cleanup_phase. An active
        # run can last longer than seven days: deleting its identities here
        # breaks replay fencing and disagrees with the archive GC policy.


def register_worker(db,name):
    import secrets
    import re
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',name):raise ValueError('Worker name must use letters, digits, hyphens or underscores')
    token=secrets.token_urlsafe(32)
    with db.transaction():db.execute('INSERT INTO get_workers(id,token_hash) VALUES (%s,%s)',(name,hashlib.sha256(token.encode()).hexdigest()))
    return token
