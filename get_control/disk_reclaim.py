"""Conservative automatic PostgreSQL maintenance; no unverified data deletion."""
import logging,os,shutil,threading,time,signal
from pathlib import Path
from .storage_retention import ownership

TABLES=('get_results','get_pipeline_inbox','get_dataset_domains')
GIB=1024**3
MIN_BYTES=512*1024**2


def budget(free,old_bytes,live_rows,old_rows,hard_gib,live_width=None,index_bytes=0):
    # Conservatively allow 3x estimated live relation + bounded WAL headroom.
    estimated=min(old_bytes,max(256*1024**2,old_bytes*max(0,live_rows)/max(1,old_rows)*3))
    if live_width is not None:
        # NULLing archived payloads shrinks live tuples without changing their
        # row count. Analyze width as well as count before deciding to rewrite.
        copy=(live_width+48)*max(0,live_rows)*2+index_bytes*min(1,live_rows/max(1,old_rows))*2
        estimated=min(old_bytes,max(256*1024**2,copy))
    required=estimated+4*GIB
    return {'estimated_copy_bytes':int(estimated),'required_free_bytes':int(required+hard_gib*GIB),
            'allowed':free-required>=hard_gib*GIB}


def save(db,detail):
    import json
    db.execute("INSERT INTO get_storage_progress(name,detail) VALUES('disk_reclaim',%s::jsonb) ON CONFLICT(name) DO UPDATE SET detail=excluded.detail,updated_at=now()",(json.dumps(detail),))


def maintain(db,root=Path('/var/lib/internet-map'),dsn=None,stop_event=None):
    import psycopg
    with ownership(db,4) as owned:
        if not owned:return {'state':'busy'}
        free=shutil.disk_usage(root).free
        hard,resume,soft,paused=db.execute('SELECT hard_free_gib,resume_free_gib,soft_free_gib,disk_paused FROM get_pipeline_config WHERE id=1').fetchone()
        if free>=resume*GIB or (not paused and free>=soft*GIB):
            result={'state':'idle','free_gib':round(free/GIB,2)};save(db,result);return result
        # Leave pending, active and unverified data alone. Only already-retained
        # detail is rewritten; VACUUM FULL changes no logical rows.
        for table in TABLES:
            if stop_event is not None and stop_event.is_set():
                result={'state':'paused_by_supervisor'};save(db,result);return result
            previous=db.execute("SELECT detail FROM get_storage_progress WHERE name=%s",('reclaim_'+table,)).fetchone()
            now=time.time();previous=previous[0] if previous else {}
            if now-float(previous.get('attempted_at',0))<float(previous.get('retry_after_seconds',3600)):continue
            old_bytes,old_rows=db.execute("SELECT pg_total_relation_size(c.oid),greatest(c.reltuples,1) FROM pg_class c WHERE c.oid=%s::regclass",(table,)).fetchone()
            if old_bytes<MIN_BYTES:continue
            db.execute('SET statement_timeout=300000');db.execute('SET lock_timeout=1000')
            save(db,{'state':'analyzing','table':table,'free_gib':round(free/GIB,2)})
            try:db.execute('ANALYZE '+table)
            except (psycopg.errors.LockNotAvailable,psycopg.errors.QueryCanceled) as error:
                save(db,{'state':'waiting_lock','table':table,'reason':type(error).__name__,'free_gib':round(free/GIB,2)});continue
            live=db.execute('SELECT greatest(reltuples,0) FROM pg_class WHERE oid=%s::regclass',(table,)).fetchone()[0]
            # Persist the first size/row baseline before cleanup changes stats.
            baseline=db.execute('SELECT detail FROM get_storage_progress WHERE name=%s',('baseline_'+table,)).fetchone()
            baseline=baseline[0] if baseline else {'bytes':old_bytes,'rows':max(old_rows,live)}
            import json
            db.execute('INSERT INTO get_storage_progress(name,detail) VALUES(%s,%s::jsonb) ON CONFLICT DO NOTHING',('baseline_'+table,json.dumps(baseline)))
            width=db.execute("SELECT coalesce(sum(avg_width*(1-null_frac)),0) FROM pg_stats WHERE schemaname=current_schema() AND tablename=%s",(table,)).fetchone()[0]
            index_bytes=db.execute('SELECT pg_indexes_size(%s::regclass)',(table,)).fetchone()[0]
            estimate=budget(free,old_bytes,live,max(baseline['rows'],old_rows),hard,float(width),index_bytes)
            removed_ratio=1-live/max(1,baseline['rows'])
            if removed_ratio<.25 and estimate['estimated_copy_bytes']>=old_bytes*.75:
                vacuum=db.execute("SELECT detail FROM get_storage_progress WHERE name=%s",('vacuum_'+table,)).fetchone()
                if not vacuum or now-float(vacuum[0].get('at',0))>3600:
                    db.execute('VACUUM '+table)
                    db.execute('INSERT INTO get_storage_progress(name,detail) VALUES(%s,%s::jsonb) ON CONFLICT(name) DO UPDATE SET detail=excluded.detail,updated_at=now()',('vacuum_'+table,json.dumps({'at':now})))
                continue
            if not estimate['allowed']:
                result=dict(estimate,state='waiting_space',table=table,free_gib=round(free/GIB,2));save(db,result);continue
            detail=dict(estimate,state='reclaiming',table=table,before_bytes=old_bytes,free_gib=round(free/GIB,2))
            save(db,detail)
            # Persist an attempt guard before starting so repeated failures don't
            # cause a rewrite loop. A live disk monitor cancels before the floor.
            db.execute("INSERT INTO get_storage_progress(name,detail) VALUES(%s,%s::jsonb) ON CONFLICT(name) DO UPDATE SET detail=excluded.detail,updated_at=now()",('reclaim_'+table,json.dumps({'attempted_at':now})))
            stop=threading.Event();cancelled=threading.Event();pid=db.info.backend_pid
            def monitor():
                while not stop.wait(.5):
                    if shutil.disk_usage(root).free<(hard+1)*GIB:
                        try:
                            with psycopg.connect(dsn or os.environ['GET_DATABASE_URL'],autocommit=True,connect_timeout=3) as cancel:
                                cancel.execute('SELECT pg_cancel_backend(%s)',(pid,));cancelled.set()
                        except Exception:logging.exception('Disk maintenance cancel failed')
            watcher=threading.Thread(target=monitor,daemon=True);watcher.start()
            try:
                # One relation at a time, no CASCADE, no database restart. New
                # work stays held by the existing disk latch during maintenance.
                db.execute('VACUUM (FULL, ANALYZE) '+table)
                after_bytes=db.execute('SELECT pg_total_relation_size(%s::regclass)',(table,)).fetchone()[0]
                after_rows=db.execute('SELECT greatest(reltuples,0) FROM pg_class WHERE oid=%s::regclass',(table,)).fetchone()[0]
                # A completed rewrite is the next comparison baseline. Keeping
                # the original pre-GC count makes an already compact relation
                # appear 75% empty forever and triggers hourly rewrites.
                db.execute('UPDATE get_storage_progress SET detail=%s::jsonb,updated_at=now() WHERE name=%s',
                    (json.dumps({'bytes':after_bytes,'rows':after_rows}),'baseline_'+table))
                free=shutil.disk_usage(root).free
                detail.update(state='reclaimed',after_bytes=after_bytes,reclaimed_bytes=max(0,old_bytes-after_bytes),free_gib=round(free/GIB,2));save(db,detail)
                if free>=resume*GIB:return detail
            except Exception as error:
                detail.update(state='retry_required',reason='disk_floor' if cancelled.is_set() else type(error).__name__);save(db,detail)
                if stop_event is not None and stop_event.is_set():
                    detail.update(state='paused_by_supervisor');save(db,detail)
                retry=60 if getattr(error,'sqlstate',None)=='55P03' or (stop_event is not None and stop_event.is_set()) else 3600
                db.execute('UPDATE get_storage_progress SET detail=%s::jsonb,updated_at=now() WHERE name=%s',(json.dumps({'attempted_at':now,'retry_after_seconds':retry}),'reclaim_'+table))
                if stop_event is not None and stop_event.is_set():return detail
                if isinstance(error,(psycopg.OperationalError,psycopg.InterfaceError)):raise
            finally:stop.set();watcher.join(timeout=4)
        result={'state':'waiting_cleanup','free_gib':round(shutil.disk_usage(root).free/GIB,2)}
        # Preserve more informative waiting_space/reclaim failure state.
        previous=db.execute("SELECT detail FROM get_storage_progress WHERE name='disk_reclaim'").fetchone()
        if previous and previous[0].get('state') in ('waiting_space','waiting_lock','retry_required','reclaimed'):return previous[0]
        save(db,result);return result


def main():
    import psycopg,json
    logging.basicConfig(level=logging.INFO)
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True,connect_timeout=5) as db:
        stop=threading.Event()
        def on_stop(signum,frame):
            stop.set();db.cancel()
        previous=signal.signal(signal.SIGTERM,on_stop)
        try:print(json.dumps(maintain(db,stop_event=stop)),flush=True)
        finally:signal.signal(signal.SIGTERM,previous)

if __name__=='__main__':main()
