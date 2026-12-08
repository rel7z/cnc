"""Partition-owned, replay-safe result materialization; never on worker ACK path."""
import argparse
import json
import logging
import os
import time
from uuid import UUID,uuid4,uuid5
from . import wordpress_live,plugin_search,pipeline
from .service_health import Health,configure,infrastructure_error


def materialize(db,rows,partition):
    db.execute('''CREATE TEMP TABLE IF NOT EXISTS pipeline_batch (
        event_id bigint,run_id uuid,attempt_id uuid,task_id bigint,domain_id bigint,host text,generation bigint,
        outcome text,terminal boolean,payload jsonb,dataset_id uuid,protocol integer,policy jsonb) ON COMMIT DELETE ROWS''')
    db.execute('TRUNCATE pipeline_batch')
    with db.cursor() as cursor:
        with cursor.copy('COPY pipeline_batch FROM STDIN') as copy:
            for row in rows:
                projected=list(row);projected[9]=pipeline.decode_payload(row[9])
                if row[-2]==3:projected[2]=uuid5(UUID(str(row[1])),str(row[2]))
                copy.write_row(tuple(json.dumps(v) if isinstance(v,dict) else v for v in projected))
    db.execute('ANALYZE pipeline_batch')
    db.execute("""INSERT INTO get_tasks(id,run_id,dataset_id,domain_id,state,attempts,generation,due_at)
        OVERRIDING SYSTEM VALUE SELECT task_id,run_id,dataset_id,domain_id,
            CASE WHEN terminal THEN CASE WHEN outcome IN ('dns_temporary','timeout','transport','rate_limited') THEN 'failed' ELSE 'done' END ELSE 'ready' END,
            coalesce((payload->>'attempt')::integer,1),generation,now()+interval '30 seconds'
        FROM (SELECT DISTINCT ON(task_id) * FROM pipeline_batch ORDER BY task_id,generation DESC) b
        ON CONFLICT(id) DO UPDATE SET state=excluded.state,attempts=greatest(get_tasks.attempts,excluded.attempts),generation=excluded.generation,
            owner=NULL,expires_at=NULL WHERE get_tasks.generation<=excluded.generation""")
    db.execute('''INSERT INTO get_results(task_id,attempt_id,generation,outcome,status_code,final_url,connected_ip,
        headers,redirects,timings,bytes_read,body_truncated,http_fallback,tls_failure,observed_at,cms,plugin_scan)
        SELECT task_id,attempt_id,generation,outcome,(payload->>'status_code')::int,payload->>'final_url',payload->>'connected_ip',
            coalesce(payload->'headers','{}'::jsonb),coalesce(payload->'redirects','[]'::jsonb),coalesce(payload->'timings','{}'::jsonb),
            coalesce((payload->>'bytes_read')::bigint,0),coalesce((payload->>'body_truncated')::boolean,false),coalesce((payload->>'http_fallback')::boolean,false),
            left(payload->>'tls_failure',1024),(payload->>'observed_at')::timestamptz,coalesce(payload->'cms','{}'::jsonb),
            CASE WHEN policy ? 'plugin_slugs' THEN payload->'plugin_scan' ELSE NULL END
        FROM (SELECT DISTINCT ON(task_id) * FROM pipeline_batch ORDER BY task_id,generation DESC) b
        ON CONFLICT(task_id) DO UPDATE SET attempt_id=excluded.attempt_id,generation=excluded.generation,outcome=excluded.outcome,
            status_code=excluded.status_code,final_url=excluded.final_url,connected_ip=excluded.connected_ip,headers=excluded.headers,
            redirects=excluded.redirects,timings=excluded.timings,bytes_read=excluded.bytes_read,body_truncated=excluded.body_truncated,
            http_fallback=excluded.http_fallback,tls_failure=excluded.tls_failure,observed_at=excluded.observed_at,cms=excluded.cms,
            plugin_scan=excluded.plugin_scan,received_at=now() WHERE get_results.generation<excluded.generation''')
    selected='''SELECT regexp_replace(d.host,'^www\\.','') AS host,r.observed_at,r.status_code,
        lower(substring(r.final_url FROM '^https?://[^/?#]+'))||'/' AS origin FROM pipeline_batch d
        CROSS JOIN LATERAL (SELECT d.outcome,(d.payload->>'status_code')::int AS status_code,d.payload->'cms' AS cms,
            d.payload->>'final_url' AS final_url,(d.payload->>'observed_at')::timestamptz AS observed_at) r WHERE '''+wordpress_live.PREDICATE
    added=wordpress_live.save(db,selected,deferred=True)
    # Keep the legacy selectable all-time dataset in sync from strict accepted
    # WordPress evidence, rather than rescanning the result table for every ACK.
    db.execute('INSERT INTO get_wordpress_dataset_pending(host) SELECT DISTINCT host FROM ('+selected+") valid ON CONFLICT DO NOTHING")
    db.execute('INSERT INTO get_wordpress_origins(origin) SELECT DISTINCT origin FROM ('+selected+") valid ORDER BY origin ON CONFLICT DO NOTHING")
    db.execute('''INSERT INTO get_pipeline_counts(run_id,partition,terminal,responses,attempts,temporary,verified,probable)
        SELECT run_id,%s,count(*) FILTER(WHERE terminal),count(*) FILTER(WHERE terminal AND (payload->>'status_code')::int BETWEEN 100 AND 599),
            count(*),count(*) FILTER(WHERE outcome IN ('dns_temporary','timeout','transport','rate_limited')),
            count(*) FILTER(WHERE terminal AND payload->'cms'->>'verdict'='verified'),
            count(*) FILTER(WHERE terminal AND payload->'cms'->>'verdict'='probable') FROM pipeline_batch GROUP BY run_id
        ON CONFLICT(run_id,partition) DO UPDATE SET terminal=get_pipeline_counts.terminal+excluded.terminal,
            responses=get_pipeline_counts.responses+excluded.responses,attempts=get_pipeline_counts.attempts+excluded.attempts,
            temporary=get_pipeline_counts.temporary+excluded.temporary,verified=get_pipeline_counts.verified+excluded.verified,
            probable=get_pipeline_counts.probable+excluded.probable''',(partition,))
    if added:
        # Attribution is only needed for summing the global unique-host delta;
        # one partition writer owns this counter even for mixed source runs.
        run=rows[0][1]
        db.execute('UPDATE get_pipeline_counts SET wp_added=wp_added+%s WHERE run_id=%s AND partition=%s',(added,run,partition))
    if any('plugin_slugs' in row[-1] for row in rows):project_plugins(db,partition)


def project_plugins(db,partition):
    birth=uuid4()
    db.execute('''WITH observed AS MATERIALIZED (
        SELECT DISTINCT ON(b.domain_id,p->>'slug') b.domain_id,b.run_id,p->>'slug' AS slug,
            min((b.payload->>'observed_at')::timestamptz) OVER(PARTITION BY b.domain_id,p->>'slug') AS first_seen,
            (b.payload->>'observed_at')::timestamptz AS last_seen,p->'asset_paths' AS paths,p->'version_hints' AS hints,
            b.payload->'plugin_scan'->>'state' AS coverage
        FROM pipeline_batch b CROSS JOIN LATERAL jsonb_array_elements(coalesce(b.payload->'plugin_scan'->'plugins','[]'::jsonb)) p
        WHERE b.policy ? 'plugin_slugs' AND b.policy->'plugin_slugs' ? (p->>'slug') AND b.outcome='http_response'
            AND b.payload->'plugin_scan'->>'state' IN ('complete','partial')
            AND regexp_replace(lower(substring(b.payload->>'final_url' FROM '^https?://([^/:?#]+)')),'^www\\.','')=regexp_replace(b.host,'^www\\.','')
        ORDER BY b.domain_id,p->>'slug',(b.payload->>'observed_at')::timestamptz DESC
    ), saved AS (
        INSERT INTO get_site_plugins(domain_id,slug,first_seen,last_seen,asset_paths,version_hints,coverage_state,birth_batch)
        SELECT domain_id,slug,first_seen,last_seen,paths,hints,coverage,%s::uuid FROM observed ORDER BY domain_id,slug
        ON CONFLICT(domain_id,slug) DO UPDATE SET first_seen=least(get_site_plugins.first_seen,excluded.first_seen),
            last_seen=greatest(get_site_plugins.last_seen,excluded.last_seen),
            asset_paths=CASE WHEN excluded.last_seen>=get_site_plugins.last_seen THEN excluded.asset_paths ELSE get_site_plugins.asset_paths END,
            version_hints=CASE WHEN excluded.last_seen>=get_site_plugins.last_seen THEN excluded.version_hints ELSE get_site_plugins.version_hints END,
            coverage_state=CASE WHEN excluded.last_seen>=get_site_plugins.last_seen THEN excluded.coverage_state ELSE get_site_plugins.coverage_state END
        RETURNING domain_id,slug,birth_batch=%s::uuid AS fresh
    ) INSERT INTO get_pipeline_plugin_counts(run_id,partition,slug,sites)
        SELECT min(b.run_id::text)::uuid,%s,s.slug,count(*) FROM saved s JOIN (SELECT DISTINCT domain_id,run_id FROM observed) b USING(domain_id)
        WHERE s.fresh GROUP BY s.slug ON CONFLICT(run_id,partition,slug) DO UPDATE SET sites=get_pipeline_plugin_counts.sites+excluded.sites''',(birth,birth,partition))
    # Search verdict and negative coverage retain the existing matcher rules.
    db.execute('''WITH candidates AS MATERIALIZED (
        SELECT DISTINCT ON(run_id,domain_id) run_id,domain_id,payload,outcome,host FROM pipeline_batch
        WHERE terminal AND policy ? 'plugin_slugs' ORDER BY run_id,domain_id,generation DESC
    ), verdicts AS MATERIALIZED (
        SELECT c.*,r.policy FROM candidates c JOIN get_runs r ON r.id=c.run_id
    ), saved AS (
        INSERT INTO get_plugin_search_results(run_id,domain_id,state,matches,observed_at)
        SELECT v.run_id,v.domain_id,CASE WHEN matches!='[]'::jsonb THEN 'detected'
            WHEN v.outcome='http_response' AND regexp_replace(lower(substring(v.payload->>'final_url' FROM '^https?://([^/:?#]+)')),'^www\\.','')=regexp_replace(v.host,'^www\\.','') AND (v.payload->>'status_code')::int BETWEEN 200 AND 299
                AND v.payload->'plugin_scan'->>'state'='complete' AND NOT coalesce((v.payload->>'body_truncated')::boolean,false) THEN 'not_detected' ELSE 'inconclusive' END,
            matches,(v.payload->>'observed_at')::timestamptz
        FROM verdicts v CROSS JOIN LATERAL (
            SELECT coalesce(jsonb_agg(p ORDER BY p->>'slug'),'[]'::jsonb) AS matches
            FROM jsonb_array_elements(coalesce(v.payload->'plugin_scan'->'plugins','[]'::jsonb)) p
            WHERE v.policy->'plugin_slugs' ? (p->>'slug') AND v.outcome='http_response' AND v.payload->'plugin_scan'->>'state' IN ('complete','partial')
                AND regexp_replace(lower(substring(v.payload->>'final_url' FROM '^https?://([^/:?#]+)')),'^www\\.','')=regexp_replace(v.host,'^www\\.','')
        ) x ON CONFLICT DO NOTHING RETURNING *
    ), counts AS (
        INSERT INTO get_pipeline_plugin_counts(run_id,partition,slug,matches)
        SELECT run_id,%s,p->>'slug',count(*) FROM saved CROSS JOIN LATERAL jsonb_array_elements(matches) p GROUP BY run_id,p->>'slug'
        ON CONFLICT(run_id,partition,slug) DO UPDATE SET matches=get_pipeline_plugin_counts.matches+excluded.matches
    ) INSERT INTO get_pipeline_search_counts(run_id,partition,completed,detected,not_detected,inconclusive)
        SELECT run_id,%s,count(*),count(*) FILTER(WHERE state='detected'),count(*) FILTER(WHERE state='not_detected'),count(*) FILTER(WHERE state='inconclusive')
        FROM saved GROUP BY run_id ON CONFLICT(run_id,partition) DO UPDATE SET completed=get_pipeline_search_counts.completed+excluded.completed,
            detected=get_pipeline_search_counts.detected+excluded.detected,not_detected=get_pipeline_search_counts.not_detected+excluded.not_detected,
            inconclusive=get_pipeline_search_counts.inconclusive+excluded.inconclusive''',(partition,partition))


_positions={}

def step(db,worker=0,workers=4,size=1024):
    with db.transaction():
        choices=list(range(worker,64,workers));key=(id(db),worker,workers);start=_positions.get(key,0)
        for n in range(len(choices)):
            position=(start+n)%len(choices);partition=choices[position]
            _positions[key]=(position+1)%len(choices)
            if not db.execute('SELECT pg_try_advisory_xact_lock(174981,%s)',(partition,)).fetchone()[0]:continue
            rows=db.execute("SELECT e.id,e.run_id,e.attempt_id,e.task_id,e.domain_id,e.host,e.generation,e.outcome,e.terminal,e.payload,e.dataset_id,e.protocol,p.policy FROM get_pipeline_inbox e JOIN get_pipeline_run_profiles p ON p.run_id=e.run_id WHERE e.partition=%s AND e.state='ready' ORDER BY e.id LIMIT %s FOR UPDATE OF e SKIP LOCKED",(partition,size)).fetchall()
            if not rows:continue
            ids=[r[0] for r in rows]
            try:
                with db.transaction():materialize(db,rows,partition)
            except Exception as error:
                if infrastructure_error(error):raise
                logging.exception('Projection failed; durable inbox retained')
                if max(db.execute('SELECT failures FROM get_pipeline_inbox WHERE id=ANY(%s)',(ids,)).fetchall())[0]>=2:
                    for row in rows:
                        try:
                            with db.transaction():materialize(db,[row],partition)
                            db.execute("UPDATE get_pipeline_inbox SET state='projected',projected_at=now(),error=NULL WHERE id=%s",(row[0],))
                        except Exception as isolated:
                            if infrastructure_error(isolated):raise
                            db.execute("UPDATE get_pipeline_inbox SET state='quarantined',failures=failures+1,error=%s WHERE id=%s",(type(isolated).__name__,row[0]))
                else:db.execute('UPDATE get_pipeline_inbox SET failures=failures+1,error=%s WHERE id=ANY(%s)',(type(error).__name__,ids))
                return len(rows)
            db.execute("UPDATE get_pipeline_inbox SET state='projected',projected_at=now(),error=NULL WHERE id=ANY(%s)",(ids,))
            return len(rows)
    return 0


def aggregate(db):
    with db.transaction():
        if not db.execute("SELECT pg_try_advisory_xact_lock(174982,0)").fetchone()[0]:return False
        db.execute("UPDATE get_pipeline_health SET projection_lag_seconds=coalesce((SELECT extract(epoch FROM now()-received_at) FROM get_pipeline_inbox WHERE state='ready' ORDER BY received_at LIMIT 1),0),quarantined=(SELECT count(*) FROM get_pipeline_inbox WHERE state='quarantined'),archive_lag_seconds=coalesce((SELECT extract(epoch FROM now()-created_at) FROM get_pipeline_archives WHERE state='pending' ORDER BY created_at LIMIT 1),0),observed_at=now() WHERE id=1")
        counts=db.execute('SELECT run_id,partition,terminal,responses,attempts,temporary,wp_added,verified,probable,applied_terminal,applied_responses,applied_attempts,applied_temporary,applied_wp,applied_verified,applied_probable FROM get_pipeline_counts WHERE attempts!=applied_attempts OR wp_added!=applied_wp ORDER BY run_id,partition FOR UPDATE').fetchall()
        totals={};wp=0
        for row in counts:
            run,part=row[:2];values=row[2:9];applied=row[9:16];diff=[v-a for v,a in zip(values,applied)]
            target=totals.setdefault(run,[0]*7)
            for n,value in enumerate(diff):target[n]+=value
            db.execute('UPDATE get_pipeline_counts SET applied_terminal=%s,applied_responses=%s,applied_attempts=%s,applied_temporary=%s,applied_wp=%s,applied_verified=%s,applied_probable=%s WHERE run_id=%s AND partition=%s',tuple(values)+(run,part))
        for run,(terminal,responses,attempts,temporary,added,verified,probable) in totals.items():
            wp+=added
            db.execute("""INSERT INTO get_run_commits(run_id,persisted_terminal,http_responses,attempts,temporary_attempts,wordpress_verified,wordpress_probable)
                VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(run_id) DO UPDATE SET persisted_terminal=get_run_commits.persisted_terminal+excluded.persisted_terminal,
                    http_responses=get_run_commits.http_responses+excluded.http_responses,attempts=get_run_commits.attempts+excluded.attempts,
                    temporary_attempts=get_run_commits.temporary_attempts+excluded.temporary_attempts,wordpress_verified=get_run_commits.wordpress_verified+excluded.wordpress_verified,
                    wordpress_probable=get_run_commits.wordpress_probable+excluded.wordpress_probable,updated_at=now()""",(run,terminal,responses,attempts,temporary,verified,probable))
            if attempts:db.execute("""INSERT INTO get_commit_seconds(run_id,second,persisted_terminal,http_responses,attempts,temporary_attempts)
                VALUES(%s,date_trunc('second',now()),%s,%s,%s,%s) ON CONFLICT(run_id,second) DO UPDATE SET
                persisted_terminal=get_commit_seconds.persisted_terminal+excluded.persisted_terminal,http_responses=get_commit_seconds.http_responses+excluded.http_responses,
                attempts=get_commit_seconds.attempts+excluded.attempts,temporary_attempts=get_commit_seconds.temporary_attempts+excluded.temporary_attempts""",(run,terminal,responses,attempts,temporary))
        if wp:db.execute('UPDATE get_wordpress_live_progress SET unique_hosts=unique_hosts+%s,updated_at=now() WHERE id=1',(wp,))
        for run,part,slug,sites,matches,previous_sites,previous_matches in db.execute('SELECT run_id,partition,slug,sites,matches,applied_sites,applied_matches FROM get_pipeline_plugin_counts WHERE sites!=applied_sites OR matches!=applied_matches ORDER BY slug,run_id,partition FOR UPDATE').fetchall():
            if sites!=previous_sites:db.execute('INSERT INTO get_plugin_counts(slug,sites_observed) VALUES(%s,%s) ON CONFLICT(slug) DO UPDATE SET sites_observed=get_plugin_counts.sites_observed+excluded.sites_observed',(slug,sites-previous_sites))
            if matches!=previous_matches:db.execute('INSERT INTO get_plugin_search_counts(run_id,slug,domains) VALUES(%s,%s,%s) ON CONFLICT(run_id,slug) DO UPDATE SET domains=get_plugin_search_counts.domains+excluded.domains',(run,slug,matches-previous_matches))
            db.execute('UPDATE get_pipeline_plugin_counts SET applied_sites=%s,applied_matches=%s WHERE run_id=%s AND partition=%s AND slug=%s',(sites,matches,run,part,slug))
        for row in db.execute('SELECT run_id,partition,completed,detected,not_detected,inconclusive,applied_completed,applied_detected,applied_not_detected,applied_inconclusive FROM get_pipeline_search_counts WHERE completed!=applied_completed ORDER BY run_id,partition FOR UPDATE').fetchall():
            run,part=row[:2];values=row[2:6];diff=[v-a for v,a in zip(values,row[6:10])]
            db.execute("""INSERT INTO get_plugin_search_progress(run_id,completed,detected,not_detected,inconclusive) VALUES(%s,%s,%s,%s,%s)
                ON CONFLICT(run_id) DO UPDATE SET completed=get_plugin_search_progress.completed+excluded.completed,detected=get_plugin_search_progress.detected+excluded.detected,
                not_detected=get_plugin_search_progress.not_detected+excluded.not_detected,inconclusive=get_plugin_search_progress.inconclusive+excluded.inconclusive""",(run,*diff))
            db.execute('UPDATE get_pipeline_search_counts SET applied_completed=%s,applied_detected=%s,applied_not_detected=%s,applied_inconclusive=%s WHERE run_id=%s AND partition=%s',(*values,run,part))
    return True


def main():
    import psycopg
    parser=argparse.ArgumentParser();parser.add_argument('--worker',type=int,default=0);parser.add_argument('--workers',type=int,default=4);args=parser.parse_args()
    if not 0<=args.worker<args.workers<=64:raise ValueError('Invalid projection assignment')
    logging.basicConfig(level=logging.INFO)
    health=Health('projector-'+str(args.worker))
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True,connect_timeout=5) as db:
        configure(db)
        last=0
        while True:
            try:
                more=step(db,args.worker,args.workers)
                if args.worker==0 and time.monotonic()-last>=1:aggregate(db);last=time.monotonic()
                health.report(progress=more)
                if not more:time.sleep(.25)
            except (psycopg.OperationalError,psycopg.InterfaceError):
                health.report('database_unavailable','database_connection_lost')
                logging.exception('Database session lost; supervisor will reconnect')
                raise
            except Exception as error:
                health.report('retrying',type(error).__name__)
                logging.exception('Projection consumer will retry');time.sleep(1)


if __name__=='__main__':main()
