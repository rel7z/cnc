"""Official popular-plugin catalog and evidence-only homepage plugin inventory."""
import asyncio
import html
import json
import re
import urllib.parse
import urllib.request
from uuid import uuid4
from aiohttp import web

SLUG=re.compile(r'[a-z0-9][a-z0-9_-]{0,199}\Z')
VERSION=re.compile(r'[0-9][A-Za-z0-9._+\-]{0,79}\Z')
API='https://api.wordpress.org/plugins/info/1.2/'
SCHEMA='''
ALTER TABLE get_results ADD COLUMN IF NOT EXISTS plugin_scan jsonb;
CREATE TABLE IF NOT EXISTS get_plugin_catalog (
 slug text PRIMARY KEY,name text NOT NULL,popular_rank integer,latest_version text NOT NULL DEFAULT '',
 active_installs bigint NOT NULL DEFAULT 0,downloaded bigint NOT NULL DEFAULT 0,
 last_updated text NOT NULL DEFAULT '',rating integer NOT NULL DEFAULT 0,synced_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS get_plugin_popular ON get_plugin_catalog(popular_rank) WHERE popular_rank IS NOT NULL;
CREATE TABLE IF NOT EXISTS get_site_plugins (
 domain_id bigint NOT NULL REFERENCES get_domains(id),slug text NOT NULL,
 first_seen timestamptz NOT NULL,last_seen timestamptz NOT NULL,
 asset_paths jsonb NOT NULL,version_hints jsonb NOT NULL,coverage_state text NOT NULL,
 PRIMARY KEY(domain_id,slug)
);
ALTER TABLE get_site_plugins ADD COLUMN IF NOT EXISTS birth_batch uuid;
CREATE INDEX IF NOT EXISTS get_site_plugins_slug ON get_site_plugins(slug,domain_id);
CREATE TABLE IF NOT EXISTS get_plugin_counts (slug text PRIMARY KEY,sites_observed bigint NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS get_plugin_sync (
 id integer PRIMARY KEY CHECK(id=1),target integer NOT NULL DEFAULT 1000,state text NOT NULL DEFAULT 'idle',
 processed integer NOT NULL DEFAULT 0,error text,last_success_at timestamptz,updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO get_plugin_sync(id) VALUES (1) ON CONFLICT DO NOTHING;
'''


def validate(scan):
    if scan is None:return
    if not isinstance(scan,dict) or set(scan)!={'version','mode','state','plugins'}:raise ValueError('Invalid plugin scan')
    if scan['version']!='wp-plugins-homepage-v1' or scan['mode']!='homepage_assets' or scan['state'] not in ('complete','partial','unsupported','cross_host'):raise ValueError('Invalid plugin scan version or state')
    items=scan['plugins']
    if not isinstance(items,list) or len(items)>32:raise ValueError('Too many observed plugins')
    if scan['state'] in ('unsupported','cross_host') and items:raise ValueError('Plugin evidence outside supported origin')
    seen=set()
    for item in items:
        if not isinstance(item,dict) or set(item)!={'slug','asset_paths','version_hints'}:raise ValueError('Invalid plugin observation')
        slug=item['slug']
        if not isinstance(slug,str) or not SLUG.fullmatch(slug) or slug in seen:raise ValueError('Invalid or duplicate plugin slug')
        seen.add(slug)
        paths=item['asset_paths'];versions=item['version_hints']
        if not isinstance(paths,list) or not 1<=len(paths)<=2 or any(not isinstance(p,str) or len(p)>512 or not p.startswith('/') or '?' in p or '#' in p or any(ord(c)<32 for c in p) or '/wp-content/plugins/'+slug+'/' not in urllib.parse.unquote(p).lower() for p in paths):raise ValueError('Invalid plugin asset evidence')
        if not isinstance(versions,list) or len(versions)>3 or any(not isinstance(v,str) or not VERSION.fullmatch(v) for v in versions):raise ValueError('Invalid asset version hint')


def record(db,owner):
    # Called before shared task completion, using its receipt/generation fence.
    # Immutable birth tokens distinguish inserts from concurrent updates without
    # per-host locks or a second table containing every observed pair.
    batch=uuid4()
    db.execute('''WITH observed AS MATERIALIZED (
        SELECT DISTINCT ON(t.domain_id,p->>'slug') t.domain_id,p->>'slug' AS slug,
            min((i.payload->>'observed_at')::timestamptz) OVER(PARTITION BY t.domain_id,p->>'slug') AS first_seen,
            (i.payload->>'observed_at')::timestamptz AS last_seen,p->'asset_paths' AS paths,p->'version_hints' AS hints,
            i.payload->'plugin_scan'->>'state' AS coverage
        FROM get_incoming i JOIN get_accepted_receipts a ON a.attempt_id=i.attempt_id
        JOIN get_tasks t ON t.id=i.id JOIN get_domains d ON d.id=t.domain_id
        CROSS JOIN LATERAL jsonb_array_elements(coalesce(i.payload->'plugin_scan'->'plugins','[]'::jsonb)) p
        WHERE a.authoritative AND a.fresh AND t.state='leased' AND t.owner=%s AND t.generation=i.generation
        AND i.outcome='http_response' AND i.payload->'plugin_scan'->>'state' IN ('complete','partial')
        AND regexp_replace(lower(substring(i.payload->>'final_url' from '^https?://([^/:?#]+)')),'^www\\.','')=regexp_replace(d.host,'^www\\.','')
        ORDER BY t.domain_id,p->>'slug',(i.payload->>'observed_at')::timestamptz DESC
    ), saved AS (
        INSERT INTO get_site_plugins(domain_id,slug,first_seen,last_seen,asset_paths,version_hints,coverage_state,birth_batch)
        SELECT domain_id,slug,first_seen,last_seen,paths,hints,coverage,%s::uuid FROM observed ORDER BY domain_id,slug
        ON CONFLICT(domain_id,slug) DO UPDATE SET
            first_seen=least(get_site_plugins.first_seen,excluded.first_seen),last_seen=greatest(get_site_plugins.last_seen,excluded.last_seen),
            asset_paths=CASE WHEN excluded.last_seen>=get_site_plugins.last_seen THEN excluded.asset_paths ELSE get_site_plugins.asset_paths END,
            version_hints=CASE WHEN excluded.last_seen>=get_site_plugins.last_seen THEN excluded.version_hints ELSE get_site_plugins.version_hints END,
            coverage_state=CASE WHEN excluded.last_seen>=get_site_plugins.last_seen THEN excluded.coverage_state ELSE get_site_plugins.coverage_state END
        RETURNING slug,birth_batch=%s::uuid AS fresh
    ) INSERT INTO get_plugin_counts(slug,sites_observed) SELECT slug,count(*) FROM saved WHERE fresh GROUP BY slug ORDER BY slug
        ON CONFLICT(slug) DO UPDATE SET sites_observed=get_plugin_counts.sites_observed+excluded.sites_observed''',(owner,batch,batch))



def fetch_page(page):
    params={'action':'query_plugins','request[browse]':'popular','request[per_page]':100,'request[page]':page}
    for field in ['sections','description','short_description','screenshots','banners','icons','contributors','versions','tags','ratings','author','author_profile','donate_link','homepage','downloadlink']:
        params['request[fields]['+field+']']='false'
    params['request[fields][active_installs]']='true'
    request=urllib.request.Request(API+'?'+urllib.parse.urlencode(params),headers={'User-Agent':'InternetMap/3.0 plugin catalog','Accept':'application/json'})
    with urllib.request.urlopen(request,timeout=30) as response:
        if urllib.parse.urlsplit(response.url).hostname!='api.wordpress.org':raise ValueError('Unexpected catalog source')
        raw=response.read(8*1024*1024+1)
    if len(raw)>8*1024*1024:raise ValueError('Catalog response too large')
    return json.loads(raw)


def collect(target,fetch=fetch_page,progress=None):
    if type(target) is not int or not 1<=target<=10000:raise ValueError('Catalog size must be 1..10,000')
    rows=[];seen=set()
    for page in range(1,(target+99)//100+11):
        data=fetch(page)
        if not isinstance(data,dict) or not isinstance(data.get('plugins'),list):raise ValueError('Invalid official plugin response')
        if not data['plugins']:break
        for item in data['plugins']:
            slug=item.get('slug')
            if not isinstance(slug,str) or not SLUG.fullmatch(slug) or slug in seen:continue
            seen.add(slug)
            def text(value,limit=300):return html.unescape(re.sub('<[^>]*>','',str(value)))[:limit]
            def number(value):return min(10**12,max(0,int(value))) if type(value) is int else 0
            rows.append((slug,text(item.get('name',slug)),len(rows)+1,text(item.get('version',''),80),number(item.get('active_installs',0)),number(item.get('downloaded',0)),text(item.get('last_updated',''),80),min(100,number(item.get('rating',0)))))
            if len(rows)==target:break
        if progress:progress(len(rows))
        if len(rows)==target:return rows
    raise ValueError('Official catalog returned fewer unique plugins than requested')


def sync(db,target,fetch=fetch_page):
    if type(target) is not int or not 1<=target<=10000:raise ValueError('Catalog size must be 1..10,000')
    if not db.execute("SELECT pg_try_advisory_lock(hashtext('internet-map-plugin-catalog'))").fetchone()[0]:return
    try:
        db.execute("UPDATE get_plugin_sync SET target=%s,state='syncing',processed=0,error=NULL,updated_at=now() WHERE id=1",(target,))
        rows=collect(target,fetch,lambda count:db.execute('UPDATE get_plugin_sync SET processed=%s,updated_at=now() WHERE id=1',(count,)))
        with db.transaction():
            db.execute('CREATE TEMP TABLE plugin_catalog_incoming (LIKE get_plugin_catalog INCLUDING DEFAULTS) ON COMMIT DROP')
            with db.cursor() as cursor:
                with cursor.copy('COPY plugin_catalog_incoming(slug,name,popular_rank,latest_version,active_installs,downloaded,last_updated,rating) FROM STDIN') as copy:
                    for row in rows:copy.write_row(row)
            db.execute('UPDATE get_plugin_catalog SET popular_rank=NULL WHERE popular_rank IS NOT NULL')
            db.execute('''INSERT INTO get_plugin_catalog SELECT * FROM plugin_catalog_incoming
                ON CONFLICT(slug) DO UPDATE SET name=excluded.name,popular_rank=excluded.popular_rank,
                latest_version=excluded.latest_version,active_installs=excluded.active_installs,downloaded=excluded.downloaded,
                last_updated=excluded.last_updated,rating=excluded.rating,synced_at=now()''')
            db.execute("UPDATE get_plugin_sync SET state='ready',processed=%s,last_success_at=now(),error=NULL,updated_at=now() WHERE id=1",(len(rows),))
    except Exception as error:
        db.execute("UPDATE get_plugin_sync SET state='failed',error=%s,updated_at=now() WHERE id=1",('WordPress.org catalog refresh failed ('+type(error).__name__+'). Existing catalog is preserved.',));raise
    finally:db.execute("SELECT pg_advisory_unlock(hashtext('internet-map-plugin-catalog'))")


def attach(app,pool):
    job=None
    def operation(fn,*args):
        with pool.connection() as db:
            db.row_factory=__import__('psycopg').rows.tuple_row
            return fn(db,*args)
    async def work(target):
        def run():
            with __import__('psycopg').connect(pool.conninfo,**dict(pool.kwargs,autocommit=True,row_factory=__import__('psycopg').rows.tuple_row)) as db:sync(db,target)
        await asyncio.to_thread(run)
    def enqueue(target):
        nonlocal job
        if job and not job.done():return
        job=asyncio.create_task(work(target));job.add_done_callback(lambda task:None if task.cancelled() else task.exception())
    async def status(request):
        def read(db):
            db.row_factory=__import__('psycopg').rows.dict_row
            row=db.execute('SELECT * FROM get_plugin_sync WHERE id=1').fetchone()
            row.update(db.execute('SELECT count(*) FILTER(WHERE popular_rank IS NOT NULL) AS catalog_count FROM get_plugin_catalog').fetchone())
            row.update(db.execute('SELECT count(*) AS observed_plugins,coalesce(sum(sites_observed),0) AS site_plugin_pairs FROM get_plugin_counts').fetchone())
            row['source']=API;row['ranking']='WordPress.org popular browse order';return row
        return web.Response(text=json.dumps(await asyncio.to_thread(operation,read),default=str),content_type='application/json',headers={'Cache-Control':'no-store'})
    async def refresh(request):
        target=request['body'].get('limit',1000)
        if type(target) is not int or not 1<=target<=10000:raise ValueError('Catalog size must be 1..10,000')
        enqueue(target);return web.json_response({'state':'syncing','target':target},status=202)
    async def catalog(request):
        after=int(request.query.get('after','0'));search=request.query.get('search','')[:100]
        if not 0<=after<=10000:raise ValueError('Invalid catalog cursor')
        def read(db):
            db.row_factory=__import__('psycopg').rows.dict_row
            return db.execute('''SELECT c.*,coalesce(n.sites_observed,0) AS sites_observed FROM get_plugin_catalog c
                LEFT JOIN get_plugin_counts n USING(slug) WHERE c.popular_rank>%s AND (c.slug ILIKE %s OR c.name ILIKE %s)
                ORDER BY c.popular_rank LIMIT 51''',(after,'%'+search+'%','%'+search+'%')).fetchall()
        rows=await asyncio.to_thread(operation,read)
        return web.Response(text=json.dumps({'items':rows[:50],'next':rows[49]['popular_rank'] if len(rows)>50 else None},default=str),content_type='application/json',headers={'Cache-Control':'no-store'})
    async def observations(request):
        slug=request.query.get('slug','');host=request.query.get('host','')[:253];after=int(request.query.get('after_domain','0'));after_slug=request.query.get('after_slug','')
        if slug and not SLUG.fullmatch(slug) or after_slug and not SLUG.fullmatch(after_slug) or after<0:raise ValueError('Invalid plugin filter')
        def read(db):
            db.row_factory=__import__('psycopg').rows.dict_row
            return db.execute('''SELECT s.domain_id,s.slug,s.first_seen,s.last_seen,s.asset_paths,s.version_hints,s.coverage_state,d.host,c.name,c.latest_version FROM get_site_plugins s JOIN get_domains d ON d.id=s.domain_id
                LEFT JOIN get_plugin_catalog c USING(slug) WHERE (%s='' OR s.slug=%s) AND d.host ILIKE %s
                AND (s.domain_id,s.slug)>(%s,%s) ORDER BY s.domain_id,s.slug LIMIT 51''',(slug,slug,'%'+host+'%',after,after_slug)).fetchall()
        rows=await asyncio.to_thread(operation,read)
        return web.Response(text=json.dumps({'items':rows[:50],'next':{'domain_id':rows[49]['domain_id'],'slug':rows[49]['slug']} if len(rows)>50 else None},default=str),content_type='application/json',headers={'Cache-Control':'no-store'})
    async def lifecycle(app):
        if not app.get('schema_initialized',False):await asyncio.to_thread(operation,lambda db:db.execute(SCHEMA))
        row=await asyncio.to_thread(operation,lambda db:db.execute('SELECT state,target FROM get_plugin_sync WHERE id=1').fetchone())
        if row[0]=='syncing':enqueue(row[1])
        yield
        if job:await asyncio.gather(job,return_exceptions=True)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get('/api/v2/plugins/status',status);app.router.add_post('/api/v2/plugins/refresh',refresh)
    app.router.add_get('/api/v2/plugins/catalog',catalog);app.router.add_get('/api/v2/plugins/observations',observations)
