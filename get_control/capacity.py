"""Pre-run storage forecast. Existing runs and checkpoints are never reset."""
import json,shutil,math
GIB=1024**3
SCHEMA='''
CREATE TABLE IF NOT EXISTS get_capacity_policy(id integer PRIMARY KEY CHECK(id=1),enabled boolean NOT NULL DEFAULT false,sample jsonb,updated_at timestamptz NOT NULL DEFAULT now());
INSERT INTO get_capacity_policy(id) VALUES(1) ON CONFLICT DO NOTHING;
'''
class CapacityHeld(ValueError):
    def __init__(self,reason,forecast=None):super().__init__(reason);self.forecast=forecast


def forecast(hosts,sample,free_bytes):
    if hosts<0:raise ValueError('Invalid hostname count')
    required={'attempts_per_terminal','ledger_bytes_per_attempt','inventory_bytes_per_terminal','resident_bytes'}
    if not required<=set(sample) or any(not isinstance(sample[k],(int,float)) or not math.isfinite(sample[k]) or sample[k]<0 for k in required):raise ValueError('Incomplete storage sample')
    ratio=max(1,sample['attempts_per_terminal'])
    permanent=hosts*(ratio*max(180,sample['ledger_bytes_per_attempt'])+sample['inventory_bytes_per_terminal'])
    variable=(permanent+sample['resident_bytes'])*1.2
    required_bytes=int(variable+40*GIB)
    return {'hosts':hosts,'expected_attempts':int(hosts*ratio),'variable_bytes':int(variable),'reserve_bytes':40*GIB,'required_free_bytes':required_bytes,'available_bytes':int(free_bytes),'allowed':free_bytes>=required_bytes}


def check(db,hosts,root='/var/lib/internet-map',free_bytes=None):
    enabled,sample=db.execute('SELECT enabled,sample FROM get_capacity_policy WHERE id=1').fetchone()
    if not enabled:return None
    free=shutil.disk_usage(root).free if free_bytes is None else free_bytes
    if sample is None:
        if hosts<=1000 and free>=40*GIB:return None
        raise CapacityHeld('Capacity sample required: finish a <=1000-host canary before a larger run',{'hosts':hosts})
    result=forecast(hosts,sample,free)
    if not result['allowed']:raise CapacityHeld('Run held before dispatch: insufficient forecast storage with 40 GiB reserve',result)
    return result


def measure(db,run):
    """Bounded canary measurement, stored for future admission forecasts."""
    row=db.execute("SELECT c.attempts,c.persisted_terminal,c.wordpress_verified FROM get_run_commits c JOIN get_runs r ON r.id=c.run_id WHERE c.run_id=%s AND r.state='completed' AND NOT EXISTS(SELECT 1 FROM get_journal_rows e WHERE e.run_id=r.id AND e.state!='projected')",(run,)).fetchone()
    if not row or row[1]<1000 or row[1]>100000:raise ValueError('Expected a completed 1,000..100,000-host canary')
    import psycopg.sql as sql
    ledger='get_receipt_run_'+str(run).replace('-','')
    size=db.execute('SELECT pg_total_relation_size(%s::regclass)',(ledger,)).fetchone()[0]
    # Reserve the configured raw hot window plus observed projection/task/index
    # overhead. Relation storage already present is included in disk free bytes.
    journal_bytes=db.execute("SELECT pg_total_relation_size('get_journal_hot')+coalesce(sum(pg_total_relation_size(inhrelid)),0) FROM pg_inherits WHERE inhparent='get_journal_hot'::regclass").fetchone()[0]
    task_bytes=db.execute('SELECT coalesce(avg(pg_column_size(t)),128) FROM (SELECT * FROM get_tasks WHERE run_id=%s LIMIT 1000) t',(run,)).fetchone()[0]
    result_bytes=db.execute('SELECT coalesce(avg(pg_column_size(r)),512) FROM (SELECT r.* FROM get_results r JOIN get_tasks t ON t.id=r.task_id WHERE t.run_id=%s LIMIT 1000) r',(run,)).fetchone()[0]
    member_bytes=db.execute('SELECT coalesce(avg(pg_column_size(m)),128) FROM (SELECT * FROM get_pipeline_members WHERE run_id=%s LIMIT 1000) m',(run,)).fetchone()[0]
    raw_bytes=db.execute('SELECT coalesce(avg(pg_column_size(e)),256) FROM (SELECT * FROM get_journal_hot WHERE run_id=%s LIMIT 1000) e',(run,)).fetchone()[0]
    hot_limit=db.execute('SELECT hot_bytes FROM get_pipeline_config WHERE id=1').fetchone()[0]
    overhead=(float(task_bytes)+float(result_bytes)+float(member_bytes))*2/max(256,float(raw_bytes))
    inventory_rows=db.execute('SELECT unique_hosts FROM get_wordpress_live_progress WHERE id=1').fetchone()[0]
    inventory_bytes=db.execute("SELECT pg_total_relation_size('get_wordpress_live')").fetchone()[0]
    per_host=max(512,inventory_bytes/max(1,inventory_rows))
    sample={'attempts_per_terminal':row[0]/row[1],'ledger_bytes_per_attempt':size/max(1,row[0]),'inventory_bytes_per_terminal':per_host*min(1,row[2]/row[1]),'resident_bytes':hot_limit*(1+overhead),'canary_run':str(run)}
    db.execute('UPDATE get_capacity_policy SET sample=%s::jsonb,updated_at=now() WHERE id=1',(json.dumps(sample),));return sample


def hold(db,error):
    detail=error.forecast or {}
    db.execute("INSERT INTO get_storage_progress(name,detail) VALUES('capacity_wait',%s::jsonb) ON CONFLICT(name) DO UPDATE SET detail=excluded.detail,updated_at=now()",(json.dumps(detail),))
    db.execute("UPDATE get_wp_campaign SET state='waiting_capacity',error=%s,updated_at=now() WHERE id=1 AND state='running'",(str(error),))


def release_wait(db,root='/var/lib/internet-map'):
    pending=db.execute("SELECT p.detail,c.sample FROM get_storage_progress p CROSS JOIN get_capacity_policy c WHERE p.name='capacity_wait' AND c.id=1").fetchone()
    if not pending or not pending[0]:return False
    if pending[1] is None:
        canary=db.execute("SELECT r.id FROM get_runs r JOIN get_run_commits c ON c.run_id=r.id WHERE r.state='completed' AND c.persisted_terminal BETWEEN 1000 AND 100000 AND NOT EXISTS(SELECT 1 FROM get_journal_rows e WHERE e.run_id=r.id AND e.state!='projected') ORDER BY r.finished_at DESC LIMIT 1").fetchone()
        if not canary:
            try:seed_canary(db)
            except CapacityHeld:return False
            return False
        measure(db,canary[0])
    try:check(db,int(pending[0]['hosts']),root)
    except CapacityHeld:return False
    db.execute("UPDATE get_wp_campaign SET state='running',error=NULL,updated_at=now() WHERE state='waiting_capacity' AND id=1")
    db.execute("DELETE FROM get_storage_progress WHERE name='capacity_wait'")
    return True


def seed_canary(db):
    """Create one small sample automatically; never reset the held full run.

    Runs in its own transaction, before dispatch retries. This avoids creating
    a canary inside the larger transaction that CapacityHeld will roll back.
    """
    from uuid import UUID
    from . import blocks,campaign
    with db.transaction():
        enabled,sample=db.execute('SELECT enabled,sample FROM get_capacity_policy WHERE id=1 FOR UPDATE').fetchone()
        if not enabled or sample is not None:return None
        setting=db.execute('SELECT worker,state FROM get_wp_campaign WHERE id=1 FOR SHARE').fetchone()
        if not setting or setting[1] not in ('running','waiting_capacity'):return None
        previous=db.execute("SELECT detail FROM get_storage_progress WHERE name='capacity_canary'").fetchone()
        if previous:
            run=UUID(previous[0]['run_id'])
            state=db.execute('SELECT state FROM get_runs WHERE id=%s',(run,)).fetchone()
            if state and state[0] not in ('stopped',):return str(run)
            # A human stop is intentional; do not create replacement work.
            return None
        dataset=db.execute("""SELECT d.id FROM get_datasets d WHERE d.state IN ('ready','uploading') AND d.unique_domains>=1000
            AND (EXISTS(SELECT 1 FROM get_wp_campaign_corpora c WHERE c.dataset_id=d.id AND c.state IN ('ready','collecting'))
             OR EXISTS(SELECT 1 FROM get_wp_campaign_batches b WHERE b.dataset_id=d.id AND b.prepared AND b.run_id IS NULL))
            ORDER BY d.created_at,d.id LIMIT 1""").fetchone()
        if not dataset:return None
        db.execute("UPDATE get_wp_campaign_corpora SET state='ready',target=hosts WHERE dataset_id=%s AND state='collecting'",(dataset[0],))
        db.execute("UPDATE get_datasets SET state='ready' WHERE id=%s",(dataset[0],))
        count,through=db.execute('SELECT count(*),max(id) FROM (SELECT id FROM get_dataset_domains WHERE dataset_id=%s ORDER BY id LIMIT 1000) m',(dataset[0],)).fetchone()
        if count!=1000:return None
        run=blocks.create_run(db,'Automatic capacity sample · 1000 hosts',[str(dataset[0])],campaign.worker_ids(setting[0]),ranges={str(dataset[0]):{'after':0,'through':through}},size=250)
        db.execute("INSERT INTO get_storage_progress(name,detail) VALUES('capacity_canary',%s::jsonb)",(json.dumps({'run_id':run,'dataset_id':str(dataset[0]),'hosts':1000}),))
        return run
