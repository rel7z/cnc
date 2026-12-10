"""Deduplicated all-time WordPress dataset and run-scoped plugin searches."""
import asyncio
import json
from uuid import UUID
from aiohttp import web
from .domain import normalize

DATASET=UUID('9b920962-1457-4c85-8a1f-f6568d04b114')
SCHEMA=f'''
INSERT INTO get_datasets(id,name,source_type,state,source_config)
 VALUES ('{DATASET}','WordPress — All-time','legacy','ready','{{"system":"wordpress_all_time"}}') ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_wordpress_dataset_sync (
 id integer PRIMARY KEY CHECK(id=1),phase text NOT NULL DEFAULT 'results',result_cursor bigint NOT NULL DEFAULT 0,
 origin_cursor text NOT NULL DEFAULT '',processed bigint NOT NULL DEFAULT 0,error text,updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO get_wordpress_dataset_sync(id) VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_wordpress_dataset_pending(host text PRIMARY KEY);
CREATE TABLE IF NOT EXISTS get_plugin_search_results (
 run_id uuid NOT NULL REFERENCES get_runs(id),domain_id bigint NOT NULL REFERENCES get_domains(id),
 state text NOT NULL CHECK(state IN ('detected','not_detected','inconclusive')),
 matches jsonb NOT NULL,observed_at timestamptz NOT NULL,PRIMARY KEY(run_id,domain_id)
);
CREATE INDEX IF NOT EXISTS get_plugin_search_state ON get_plugin_search_results(run_id,state,domain_id);
CREATE TABLE IF NOT EXISTS get_plugin_search_progress (
 run_id uuid PRIMARY KEY REFERENCES get_runs(id),completed bigint NOT NULL DEFAULT 0,detected bigint NOT NULL DEFAULT 0,
 not_detected bigint NOT NULL DEFAULT 0,inconclusive bigint NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS get_plugin_search_counts (
 run_id uuid NOT NULL REFERENCES get_runs(id),slug text NOT NULL,domains bigint NOT NULL DEFAULT 0,PRIMARY KEY(run_id,slug)
);
'''


def canonical(value):
    return normalize(value).removeprefix('www.')


def add_hosts(db,values):
    hosts=set()
    for value in values:
        try:hosts.add(canonical(value))
        except (ValueError,UnicodeError):continue
    if not hosts:return 0
    # Serialize membership insertion with run creation's dataset share lock:
    # no membership with an older sequence ID can commit into a started snapshot.
    db.execute('SELECT id FROM get_datasets WHERE id=%s FOR NO KEY UPDATE',(DATASET,))
    ordered=sorted(hosts)
    db.execute('INSERT INTO get_domains(host) SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING',(ordered,))
    added=db.execute('''INSERT INTO get_dataset_domains(dataset_id,domain_id)
        SELECT %s,d.id FROM unnest(%s::text[]) h(host) JOIN get_domains d USING(host)
        ORDER BY d.id ON CONFLICT DO NOTHING''',(DATASET,ordered)).rowcount
    db.execute('UPDATE get_datasets SET unique_domains=unique_domains+%s,valid_rows=valid_rows+%s,updated_at=now() WHERE id=%s',(added,added,DATASET))
    return added


def backfill_step(db,size=5000):
    """Each bounded page and its checkpoint commit together; safe to resume."""
    with db.transaction():
        row=db.execute('SELECT phase,result_cursor,origin_cursor,error FROM get_wordpress_dataset_sync WHERE id=1 FOR UPDATE SKIP LOCKED').fetchone()
        if not row:return False
        phase,cursor,origin,error=row
        if phase=='ready':
            if error:db.execute('UPDATE get_wordpress_dataset_sync SET error=NULL,updated_at=now() WHERE id=1')
            return False
        if phase=='results':
            rows=db.execute('''SELECT r.task_id,CASE WHEN r.outcome='http_response' AND r.cms->>'name'='wordpress'
                AND r.cms->>'verdict'='verified' THEN r.final_url END FROM get_results r
                WHERE r.task_id>%s ORDER BY r.task_id LIMIT %s''',(cursor,size)).fetchall()
            add_hosts(db,[r[1] for r in rows if r[1]])
            db.execute('''UPDATE get_wordpress_dataset_sync SET result_cursor=%s,phase=%s,
                processed=processed+%s,error=NULL,updated_at=now() WHERE id=1''',(rows[-1][0] if rows else cursor,'results' if len(rows)==size else 'origins',len(rows)))
        else:
            rows=db.execute('SELECT origin FROM get_wordpress_origins WHERE origin>%s ORDER BY origin LIMIT %s',(origin,size)).fetchall()
            add_hosts(db,[r[0] for r in rows])
            db.execute('''UPDATE get_wordpress_dataset_sync SET origin_cursor=%s,phase=%s,
                processed=processed+%s,error=NULL,updated_at=now() WHERE id=1''',(rows[-1][0] if rows else origin,'origins' if len(rows)==size else 'ready',len(rows)))
        return True


def drain(db,size=5000):
    with db.transaction():
        rows=db.execute('SELECT host FROM get_wordpress_dataset_pending ORDER BY host FOR UPDATE SKIP LOCKED LIMIT %s',(size,)).fetchall()
        if not rows:return 0
        add_hosts(db,[r[0] for r in rows])
        db.execute("UPDATE get_wordpress_dataset_sync SET error=NULL,updated_at=now() WHERE id=1")
        db.execute('DELETE FROM get_wordpress_dataset_pending WHERE host=ANY(%s)',([r[0] for r in rows],))
        return len(rows)


def selection(db,datasets,slugs):
    if not isinstance(slugs,list) or not 1<=len(slugs)<=1000 or any(not isinstance(s,str) for s in slugs):raise ValueError('Choose 1..1,000 catalog plugins')
    selected=sorted(set(slugs))
    if list(map(str,datasets))!=[str(DATASET)]:raise ValueError('Plugin searches use the WordPress all-time dataset')
    if db.execute('SELECT phase FROM get_wordpress_dataset_sync WHERE id=1').fetchone()[0]!='ready':raise ValueError('WordPress all-time backfill is still running')
    if db.execute('SELECT count(*) FROM get_plugin_catalog WHERE slug=ANY(%s)',(selected,)).fetchone()[0]!=len(selected):raise ValueError('Unknown plugin selection')
    return selected


def record(db,owner):
    """Uses the shared accepted-receipt fence, before leased tasks transition."""
    accepted='''FROM get_incoming i JOIN get_accepted_receipts a ON a.attempt_id=i.attempt_id
        JOIN get_tasks t ON t.id=i.id JOIN get_runs run ON run.id=t.run_id JOIN get_domains d ON d.id=t.domain_id
        WHERE a.authoritative AND a.fresh AND t.state='leased' AND t.owner=%s AND t.generation=i.generation'''
    rows=db.execute('''SELECT DISTINCT i.payload->>'final_url' '''+accepted+'''
        AND i.outcome='http_response' AND i.payload->'cms'->>'name'='wordpress'
        AND i.payload->'cms'->>'verdict'='verified' ''',(owner,)).fetchall()
    hosts=set()
    for row in rows:
        try:hosts.add(canonical(row[0]))
        except (ValueError,UnicodeError):continue
    if hosts:db.execute('''INSERT INTO get_wordpress_dataset_pending(host)
        SELECT h.host FROM unnest(%s::text[]) h(host) WHERE NOT EXISTS (
            SELECT 1 FROM get_domains d JOIN get_dataset_domains m ON m.domain_id=d.id
            WHERE d.host=h.host AND m.dataset_id=%s) ON CONFLICT DO NOTHING''',(sorted(hosts),DATASET))
    # A plugin search has one dataset, so one terminal row is one unique domain.
    # Insert-only projections make receipt replays and late results count-safe.
    db.execute('''WITH candidates AS MATERIALIZED (
        SELECT DISTINCT ON(t.run_id,t.domain_id) t.run_id,t.domain_id,i.payload,i.outcome,d.host
        '''+accepted+''' AND run.policy ? 'plugin_slugs'
        AND (i.outcome NOT IN ('dns_temporary','timeout','transport','rate_limited') OR t.attempts>=3 OR run.state NOT IN ('running','paused'))
        ORDER BY t.run_id,t.domain_id,i.generation DESC
    ), evidence AS (
        SELECT c.*,coalesce((SELECT jsonb_agg(p) FROM jsonb_array_elements(coalesce(c.payload->'plugin_scan'->'plugins','[]'::jsonb)) p
            JOIN get_runs r ON r.id=c.run_id WHERE r.policy->'plugin_slugs' ? (p->>'slug')
            AND c.outcome='http_response' AND c.payload->'plugin_scan'->>'state' IN ('complete','partial')
            AND regexp_replace(lower(substring(c.payload->>'final_url' from '^https?://([^/:?#]+)')),'^www\\.','')=regexp_replace(c.host,'^www\\.','')),'[]'::jsonb) AS matches
        FROM candidates c
    ), saved AS (
        INSERT INTO get_plugin_search_results(run_id,domain_id,state,matches,observed_at)
        SELECT run_id,domain_id,CASE WHEN jsonb_array_length(matches)>0 THEN 'detected'
            WHEN outcome='http_response' AND payload->'plugin_scan'->>'state'='complete'
            AND NOT coalesce((payload->>'body_truncated')::boolean,false)
            AND regexp_replace(lower(substring(payload->>'final_url' from '^https?://([^/:?#]+)')),'^www\\.','')=regexp_replace(host,'^www\\.','') THEN 'not_detected'
            ELSE 'inconclusive' END,matches,(payload->>'observed_at')::timestamptz FROM evidence
        ON CONFLICT DO NOTHING RETURNING *
    ), counts AS (
        INSERT INTO get_plugin_search_counts(run_id,slug,domains)
        SELECT run_id,p->>'slug',count(*) FROM saved CROSS JOIN LATERAL jsonb_array_elements(matches) p GROUP BY run_id,p->>'slug' ORDER BY run_id,p->>'slug'
        ON CONFLICT(run_id,slug) DO UPDATE SET domains=get_plugin_search_counts.domains+excluded.domains
    ) INSERT INTO get_plugin_search_progress(run_id,completed,detected,not_detected,inconclusive)
        SELECT run_id,count(*),count(*) FILTER(WHERE state='detected'),count(*) FILTER(WHERE state='not_detected'),count(*) FILTER(WHERE state='inconclusive')
        FROM saved GROUP BY run_id ORDER BY run_id ON CONFLICT(run_id) DO UPDATE SET
        completed=get_plugin_search_progress.completed+excluded.completed,detected=get_plugin_search_progress.detected+excluded.detected,
        not_detected=get_plugin_search_progress.not_detected+excluded.not_detected,inconclusive=get_plugin_search_progress.inconclusive+excluded.inconclusive''',(owner,))


def attach(app,pool):
    def operation(fn,*args):
        with pool.connection() as db:
            db.row_factory=__import__('psycopg').rows.tuple_row
            return fn(db,*args)
    def response(value):return web.Response(text=json.dumps(value,default=str),content_type='application/json',headers={'Cache-Control':'no-store'})
    async def dataset(request):
        def read(db):
            db.row_factory=__import__('psycopg').rows.dict_row
            return db.execute('SELECT d.id,d.name,d.unique_domains,s.phase,s.processed,s.error,s.updated_at FROM get_datasets d CROSS JOIN get_wordpress_dataset_sync s WHERE d.id=%s AND s.id=1',(DATASET,)).fetchone()
        return response(await asyncio.to_thread(operation,read))
    async def choices(request):
        search=request.query.get('search','')[:100]
        rows=await asyncio.to_thread(operation,lambda db:db.execute('SELECT slug,name FROM get_plugin_catalog WHERE popular_rank IS NOT NULL AND (slug ILIKE %s OR name ILIKE %s) ORDER BY popular_rank LIMIT 1001',('%'+search+'%','%'+search+'%')).fetchall())
        return response({'items':[{'slug':s,'name':n} for s,n in rows[:1000]],'has_more':len(rows)>1000})
    def read_run(db,ident):
        db.row_factory=__import__('psycopg').rows.dict_row
        row=db.execute("SELECT r.id,r.name,r.state,r.created_at,r.policy,p.completed,p.detected,p.not_detected,p.inconclusive FROM get_runs r LEFT JOIN get_plugin_search_progress p ON p.run_id=r.id WHERE r.id=%s AND r.policy ? 'plugin_slugs'",(ident,)).fetchone()
        if not row:raise web.HTTPNotFound(text='Plugin search not found')
        row['plugins']=db.execute('SELECT c.slug,c.name,coalesce(n.domains,0) AS domains FROM get_plugin_catalog c LEFT JOIN get_plugin_search_counts n ON n.slug=c.slug AND n.run_id=%s WHERE c.slug=ANY(%s) ORDER BY c.slug',(ident,row['policy']['plugin_slugs'])).fetchall()
        return row
    def require_run(db,ident):
        if not db.execute("SELECT 1 FROM get_runs WHERE id=%s AND policy ? 'plugin_slugs'",(ident,)).fetchone():raise web.HTTPNotFound(text='Plugin search not found')
    async def status(request):return response(await asyncio.to_thread(operation,read_run,UUID(request.match_info['id'])))
    def filters(request):
        after=int(request.query.get('after','0'));state=request.query.get('state','detected');slug=request.query.get('slug','')
        from .plugins import SLUG
        if after<0 or state not in ('detected','not_detected','inconclusive') or slug and not SLUG.fullmatch(slug):raise ValueError('Invalid search filter')
        return after,state,slug
    async def results(request):
        ident=UUID(request.match_info['id']);after,state,slug=filters(request)
        def read(db):
            require_run(db,ident)
            db.row_factory=__import__('psycopg').rows.dict_row
            return db.execute('''SELECT s.*,d.host FROM get_plugin_search_results s JOIN get_domains d ON d.id=s.domain_id
                WHERE s.run_id=%s AND s.state=%s AND s.domain_id>%s AND (%s='' OR EXISTS(SELECT 1 FROM jsonb_array_elements(s.matches) p WHERE p->>'slug'=%s))
                ORDER BY s.domain_id LIMIT 51''',(ident,state,after,slug,slug)).fetchall()
        rows=await asyncio.to_thread(operation,read)
        return response({'items':rows[:50],'next':rows[49]['domain_id'] if len(rows)>50 else None})
    async def download(request):
        ident=UUID(request.match_info['id']);_,_,slug=filters(request)
        await asyncio.to_thread(operation,require_run,ident)
        out=web.StreamResponse(headers={'Content-Type':'text/plain; charset=utf-8','Cache-Control':'no-store','Content-Disposition':f'attachment; filename="plugin-matches-{ident}.txt"'})
        await out.prepare(request)
        after=0
        while True:
            rows=await asyncio.to_thread(operation,lambda db:db.execute('''SELECT s.domain_id,d.host FROM get_plugin_search_results s JOIN get_domains d ON d.id=s.domain_id
                WHERE s.run_id=%s AND s.state='detected' AND s.domain_id>%s AND (%s='' OR EXISTS(SELECT 1 FROM jsonb_array_elements(s.matches) p WHERE p->>'slug'=%s))
                ORDER BY s.domain_id LIMIT 5000''',(ident,after,slug,slug)).fetchall())
            if not rows:break
            await out.write((''.join(host+'\n' for _,host in rows)).encode());after=rows[-1][0]
        await out.write_eof();return out
    async def step(fn):
        # asyncio cancellation cannot stop a DB thread. Finish its bounded page
        # before releasing the pool during application shutdown.
        task=asyncio.create_task(asyncio.to_thread(operation,fn))
        try:return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
    async def sync_loop():
        while True:
            try:
                more=await step(backfill_step)
                drained=await step(drain)
                if not more and not drained:await asyncio.sleep(2)
            except asyncio.CancelledError:raise
            except Exception:
                app.logger.exception('WordPress all-time synchronization failed')
                try:await step(lambda db:db.execute("UPDATE get_wordpress_dataset_sync SET error='Dataset synchronization failed; retrying',updated_at=now() WHERE id=1"))
                except asyncio.CancelledError:raise
                except Exception:app.logger.exception('Cannot record dataset synchronization error')
                await asyncio.sleep(5)
    async def lifecycle(app):
        if not app.get('schema_initialized',False):await asyncio.to_thread(operation,lambda db:db.execute(SCHEMA))
        task=asyncio.create_task(sync_loop())
        yield
        task.cancel();await asyncio.gather(task,return_exceptions=True)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get('/api/v2/plugins/dataset',dataset)
    app.router.add_get('/api/v2/plugins/choices',choices)
    async def run_list(request):
        def read(db):
            db.row_factory=__import__('psycopg').rows.dict_row
            return db.execute("SELECT id,name,state,policy FROM get_runs WHERE policy ? 'plugin_slugs' ORDER BY created_at DESC LIMIT 100").fetchall()
        return response({'items':await asyncio.to_thread(operation,read)})
    app.router.add_get('/api/v2/plugins/searches',run_list)
    app.router.add_get('/api/v2/plugins/searches/{id}',status)
    app.router.add_get('/api/v2/plugins/searches/{id}/results',results)
    app.router.add_get('/api/v2/plugins/searches/{id}/download',download)
