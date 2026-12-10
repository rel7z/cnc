"""Strict, deduplicated successful-homepage WordPress observations.

These are live at observation time, not a promise of permanent availability.
Legacy origin inventory remains separate for backward compatibility.
"""
import asyncio
from uuid import uuid4

SCHEMA='''
CREATE TABLE IF NOT EXISTS get_wordpress_live (
 host text PRIMARY KEY,first_seen timestamptz NOT NULL,last_seen timestamptz NOT NULL,
 status_code integer NOT NULL CHECK(status_code BETWEEN 200 AND 299),origin text NOT NULL,birth_batch uuid NOT NULL
);
ALTER TABLE get_wordpress_live ADD COLUMN IF NOT EXISTS origin text;
CREATE TABLE IF NOT EXISTS get_wordpress_live_progress (
 id integer PRIMARY KEY CHECK(id=1),unique_hosts bigint NOT NULL DEFAULT 0,
 backfill_cursor bigint NOT NULL DEFAULT 0,backfill_complete boolean NOT NULL DEFAULT false,
 updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO get_wordpress_live_progress(id) VALUES (1) ON CONFLICT DO NOTHING;
'''

# r exposes outcome/status_code/cms/final_url/observed_at; d is the task's domain.
# Require successful HTTP and actual strong WP evidence, not just a verdict label.
PREDICATE="""r.outcome='http_response' AND r.status_code BETWEEN 200 AND 299
 AND r.cms->>'name'='wordpress' AND r.cms->>'verdict'='verified'
 AND jsonb_typeof(r.cms->'evidence')='array'
 AND (r.cms->'evidence' ? 'WordPress generator metadata'
      OR (r.cms->'evidence' ? 'wp-content resource' AND r.cms->'evidence' ? 'wp-includes resource'))
 AND regexp_replace(lower(substring(r.final_url FROM '^https?://([^/:?#]+)')),'^www\\.','')=regexp_replace(d.host,'^www\\.','')"""


def save(db,select,args=(),deferred=False):
    batch=uuid4()
    statement='''WITH candidates AS MATERIALIZED ('''+select+'''), latest AS (
        SELECT DISTINCT ON(host) host,min(observed_at) OVER(PARTITION BY host) AS first_seen,
            observed_at AS last_seen,status_code,origin FROM candidates ORDER BY host,observed_at DESC
    ), saved AS (
        INSERT INTO get_wordpress_live(host,first_seen,last_seen,status_code,origin,birth_batch)
        SELECT host,first_seen,last_seen,status_code,origin,%s::uuid FROM latest ORDER BY host
        ON CONFLICT(host) DO UPDATE SET
            first_seen=least(get_wordpress_live.first_seen,excluded.first_seen),
            last_seen=greatest(get_wordpress_live.last_seen,excluded.last_seen),
            origin=CASE WHEN excluded.last_seen>=get_wordpress_live.last_seen THEN excluded.origin ELSE get_wordpress_live.origin END,
            status_code=CASE WHEN excluded.last_seen>=get_wordpress_live.last_seen THEN excluded.status_code ELSE get_wordpress_live.status_code END
        RETURNING birth_batch=%s::uuid AS fresh
    ) '''
    if deferred:return db.execute(statement+'SELECT count(*) FROM saved WHERE fresh',tuple(args)+(batch,batch)).fetchone()[0]
    db.execute(statement+'''UPDATE get_wordpress_live_progress SET unique_hosts=unique_hosts+(SELECT count(*) FROM saved WHERE fresh),
        updated_at=now() WHERE id=1''',tuple(args)+(batch,batch))


def record(db,owner):
    # Same authoritative receipt/owner/generation fence as result acceptance,
    # before shared task completion. Replay/stale uploads cannot add hosts.
    save(db,'''SELECT regexp_replace(d.host,'^www\\.','') AS host,r.observed_at,r.status_code,lower(substring(r.final_url FROM '^https?://[^/?#]+'))||'/' AS origin
        FROM get_incoming i JOIN get_accepted_receipts a ON a.attempt_id=i.attempt_id
        JOIN get_tasks t ON t.id=i.id JOIN get_domains d ON d.id=t.domain_id
        CROSS JOIN LATERAL (SELECT i.outcome AS outcome,(i.payload->>'status_code')::int AS status_code,
            i.payload->'cms' AS cms,i.payload->>'final_url' AS final_url,
            (i.payload->>'observed_at')::timestamptz AS observed_at) r
        WHERE a.authoritative AND a.fresh AND t.state='leased' AND t.owner=%s AND t.generation=i.generation AND '''+PREDICATE,(owner,))


def backfill_step(db,size=5000):
    with db.transaction():
        if not db.execute("SELECT pg_try_advisory_xact_lock(hashtext('internet-map-wordpress-live-backfill'))").fetchone()[0]:return True
        row=db.execute('SELECT backfill_cursor,backfill_complete FROM get_wordpress_live_progress WHERE id=1').fetchone()
        if not row or row[1]:return False
        cursor=row[0]
        ids=db.execute('SELECT task_id FROM get_results WHERE task_id>%s ORDER BY task_id LIMIT %s',(cursor,size)).fetchall()
        if not ids:
            db.execute('UPDATE get_wordpress_live_progress SET backfill_complete=true,updated_at=now() WHERE id=1');return False
        upper=ids[-1][0]
        save(db,'''SELECT regexp_replace(d.host,'^www\\.','') AS host,r.observed_at,r.status_code,lower(substring(r.final_url FROM '^https?://[^/?#]+'))||'/' AS origin
            FROM get_results r JOIN get_tasks t ON t.id=r.task_id JOIN get_domains d ON d.id=t.domain_id
            WHERE r.task_id>%s AND r.task_id<=%s AND t.state='done' AND '''+PREDICATE,(cursor,upper))
        db.execute('UPDATE get_wordpress_live_progress SET backfill_cursor=%s,backfill_complete=%s,updated_at=now() WHERE id=1',(upper,len(ids)<size))
        return len(ids)==size


def attach(app,pool):
    def operation(fn):
        with pool.connection() as db:
            db.row_factory=__import__('psycopg').rows.tuple_row
            return fn(db)
    async def work():
        while True:
            task=asyncio.create_task(asyncio.to_thread(operation,backfill_step))
            try:more=await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise
            except Exception:
                app.logger.exception('Strict WordPress backfill failed')
                await asyncio.sleep(5);continue
            if not more:return
    async def lifecycle(app):
        if not app.get('schema_initialized',False):await asyncio.to_thread(operation,lambda db:db.execute(SCHEMA))
        task=asyncio.create_task(work())
        yield
        task.cancel();await asyncio.gather(task,return_exceptions=True)
    app.cleanup_ctx.append(lifecycle)
