"""Immutable closed-block proof, independent of the hot inbox after sealing."""
import hashlib,json

SCHEMA='''
CREATE TABLE IF NOT EXISTS get_block_lifecycle (
 block_id uuid PRIMARY KEY,run_id uuid NOT NULL,dataset_id uuid NOT NULL,
 after_cursor bigint NOT NULL,through_cursor bigint NOT NULL,generation bigint NOT NULL,
 member_count bigint NOT NULL,event_count bigint NOT NULL,
 checkpoint_hash bytea NOT NULL CHECK(octet_length(checkpoint_hash)=32),
 archive_receipts jsonb NOT NULL,sealed_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS get_block_proof_scan (
 block_id uuid PRIMARY KEY,stage text NOT NULL DEFAULT 'events',
 event_cursor bigint NOT NULL DEFAULT 0,member_cursor bigint NOT NULL DEFAULT 0,
 event_count bigint NOT NULL DEFAULT 0,member_count bigint NOT NULL DEFAULT 0,
 checkpoint_hash bytea NOT NULL DEFAULT decode(repeat('00',32),'hex'),
 archive_receipts jsonb NOT NULL DEFAULT '{}',blocked boolean NOT NULL DEFAULT false
);
'''


def seal(db,block_id,limit=1000):
    if not 1<=limit<=1000:raise ValueError('Proof batch must be <=1000')
    db.execute('SET LOCAL enable_hashjoin=off');db.execute('SET LOCAL enable_mergejoin=off')
    existing=db.execute('SELECT 1 FROM get_block_lifecycle WHERE block_id=%s',(block_id,)).fetchone()
    if existing:return True
    row=db.execute('''SELECT c.run_id,c.dataset_id,c.after_cursor,c.through_cursor,c.generation,
        b.target_count,b.completed_count,b.state,c.closed_at<now()-(p.hot_seconds*interval '1 second')
        FROM get_pipeline_closed_blocks c JOIN get_blocks b ON b.id=c.block_id
        CROSS JOIN get_pipeline_config p WHERE c.block_id=%s AND p.id=1 FOR UPDATE OF c''',(block_id,)).fetchone()
    if not row or row[7]!='done' or row[5]!=row[6] or not row[8]:return False
    run,dataset,after,through,generation,target=row[:6]
    db.execute("INSERT INTO get_block_proof_scan(block_id) VALUES(%s) ON CONFLICT DO NOTHING",(block_id,))
    scan=db.execute('SELECT stage,event_cursor,member_cursor,event_count,member_count,checkpoint_hash,archive_receipts FROM get_block_proof_scan WHERE block_id=%s FOR UPDATE',(block_id,)).fetchone()
    stage,event_cursor,member_cursor,event_count,member_count,digest,archives=scan
    if stage=='events':
        events=db.execute("""SELECT e.id,e.task_id,e.attempt_id,e.state,(e.payload IS NULL OR e.storage='hot'),
            a.state,a.id,a.receipt,
            EXISTS(SELECT 1 FROM get_pipeline_receipts r WHERE r.run_id=e.run_id AND r.attempt_id=e.attempt_id
                AND r.task_id=e.task_id AND r.domain_id=e.domain_id AND r.owner=e.owner AND r.generation=e.generation AND r.outcome=e.outcome)
            OR EXISTS(SELECT 1 FROM get_receipt_ledger r WHERE r.run_id=e.run_id AND r.attempt_id=e.attempt_id)
            FROM get_journal_rows e LEFT JOIN get_pipeline_archives a ON a.id=e.archive_id
            WHERE e.block_id=%s AND e.id>%s ORDER BY e.id LIMIT %s""",(block_id,event_cursor,limit)).fetchall()
        if any(e[3]!='projected' or not e[4] or e[5]!='verified' or not e[7] or not e[8] for e in events):
            db.execute('UPDATE get_block_proof_scan SET blocked=true WHERE block_id=%s',(block_id,));return False
        for event in events:archives[str(event[6])]=event[7]
        event_count+=len(events)
        if events:event_cursor=events[-1][0]
        if len(events)<limit:stage='members'
        db.execute('UPDATE get_block_proof_scan SET stage=%s,event_cursor=%s,event_count=%s,archive_receipts=%s::jsonb,blocked=false WHERE block_id=%s',
            (stage,event_cursor,event_count,json.dumps(archives),block_id))
        if stage=='events':return False
    # Each source checkpoint scan is bounded even for existing 50,000-member
    # blocks. Its durable cursor survives timeout, service restart and inbox GC.
    members=db.execute("""SELECT m.id,coalesce(p.task_id,t.id),coalesce(p.state,t.state),
        coalesce(p.generation,t.generation),coalesce(p.attempts,t.attempts)
        FROM get_dataset_domains m
        LEFT JOIN get_pipeline_members p ON p.run_id=%s AND p.member_id=m.id
        LEFT JOIN get_tasks t ON t.run_id=%s AND t.dataset_id=m.dataset_id AND t.domain_id=m.domain_id
        WHERE m.dataset_id=%s AND m.id>%s AND m.id<=%s ORDER BY m.id LIMIT %s""",(run,run,dataset,max(after,member_cursor),through,limit)).fetchall()
    if any(m[1] is None or m[2] not in ('done','failed') for m in members):
        db.execute('UPDATE get_block_proof_scan SET blocked=true WHERE block_id=%s',(block_id,));return False
    for member in members:
        digest=hashlib.sha256(bytes(digest)+json.dumps(member,separators=(',',':')).encode()).digest()
    member_count+=len(members)
    if members:member_cursor=members[-1][0]
    db.execute('UPDATE get_block_proof_scan SET member_cursor=%s,member_count=%s,checkpoint_hash=%s,blocked=false WHERE block_id=%s',
        (member_cursor,member_count,digest,block_id))
    if len(members)==limit:return False
    if member_count!=target or not event_count:
        db.execute('UPDATE get_block_proof_scan SET blocked=true WHERE block_id=%s',(block_id,));return False
    db.execute("""INSERT INTO get_block_lifecycle(block_id,run_id,dataset_id,after_cursor,through_cursor,generation,
        member_count,event_count,checkpoint_hash,archive_receipts) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
        ON CONFLICT DO NOTHING""",(block_id,run,dataset,after,through,generation,member_count,event_count,digest,json.dumps(archives)))
    db.execute('DELETE FROM get_block_proof_scan WHERE block_id=%s',(block_id,))
    return True
