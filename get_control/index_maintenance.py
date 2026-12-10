"""Measured maintenance for the known sparse unassigned-claim partial index."""
import json,shutil,time
from .storage_retention import ownership
GIB=1024**3
INDEX='get_wp_campaign_unassigned'


def audit(db):
    row=db.execute("SELECT pg_relation_size(c.oid),pg_get_indexdef(c.oid),c.reloptions,i.indisvalid,i.indisready FROM pg_class c JOIN pg_index i ON i.indexrelid=c.oid WHERE c.oid=%s::regclass",(INDEX,)).fetchone()
    size,definition,options,valid,ready=row
    if not valid or not ready or '(dataset_id, domain_id)' not in definition or '(corpus_id IS NULL)' not in definition:return {'eligible':False,'reason':'unexpected_index_definition'}
    if options and any('fillfactor=' in item and int(item.split('=')[1])<50 for item in options):return {'eligible':False,'reason':'explicit_low_fillfactor'}
    count=db.execute('SELECT count(*) FROM get_wp_campaign_claims WHERE corpus_id IS NULL').fetchone()[0]
    expected=count*96+2*1024**2
    return {'index':INDEX,'bytes':size,'live_entries':count,'conservative_live_bytes':expected,'eligible':size>512*1024**2 and size>expected*4}


def maintain(db,root='/var/lib/internet-map'):
    with ownership(db,9) as owned:
        if not owned:return {'state':'busy'}
        previous=db.execute("SELECT detail FROM get_storage_progress WHERE name='index_rebuild'").fetchone()
        if previous and time.time()-previous[0].get('attempted_at',0)<86400:return {'state':'cooldown'}
        result=audit(db)
        if not result['eligible']:return dict(result,state='not_required')
        hard=db.execute('SELECT hard_free_gib FROM get_pipeline_config WHERE id=1').fetchone()[0]
        if shutil.disk_usage(root).free-result['bytes']*2-4*GIB<hard*GIB:return dict(result,state='waiting_space')
        detail=dict(result,attempted_at=time.time())
        db.execute("INSERT INTO get_storage_progress(name,detail) VALUES('index_rebuild',%s::jsonb) ON CONFLICT(name) DO UPDATE SET detail=excluded.detail,updated_at=now()",(json.dumps(detail),))
        from psycopg import sql
        db.execute("SET lock_timeout='1s'");db.execute("SET statement_timeout='10min'")
        try:db.execute(sql.SQL('REINDEX INDEX CONCURRENTLY {}').format(sql.Identifier(INDEX)))
        finally:db.execute("SET statement_timeout='30s'")
        after=db.execute('SELECT pg_relation_size(%s::regclass)',(INDEX,)).fetchone()[0]
        detail.update(state='reindexed',after_bytes=after)
        db.execute("UPDATE get_storage_progress SET detail=%s::jsonb,updated_at=now() WHERE name='index_rebuild'",(json.dumps(detail),))
        return detail
