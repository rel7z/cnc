"""One immutable admission decision shared by legacy, pipeline and block writers."""
from collections import Counter
from contextvars import ContextVar
from contextlib import contextmanager

REPLAY_ONLY=ContextVar('receipt_replay_only',default=False)
class AdmissionHeld(Exception):pass

@contextmanager
def replay_only():
    token=REPLAY_ONLY.set(True)
    try:yield
    finally:REPLAY_ONLY.reset(token)
from uuid import UUID,uuid5
from . import receipt_ledger as ledger

TRANSIENT={'dns_temporary','timeout','transport','rate_limited'}
SCHEMA='''
CREATE TABLE IF NOT EXISTS get_admission_seconds (
 run_id uuid NOT NULL,owner text NOT NULL,second timestamptz NOT NULL,
 attempts bigint NOT NULL,terminal bigint NOT NULL,PRIMARY KEY(run_id,owner,second)
);
CREATE INDEX IF NOT EXISTS get_admission_expiry ON get_admission_seconds(second);
'''


def existing(db,ids,protocol=2,run=None):
    found=ledger.find(db,ids,protocol,run)
    for row in db.execute('''SELECT run_id,attempt_id,task_id,owner,generation,outcome,payload_sha256,authoritative,terminal,origin_pipeline
        FROM get_pipeline_receipts WHERE attempt_id=ANY(%s::uuid[]) AND (%s=2 OR run_id=%s)''',(ids,protocol,run)).fetchall():
        receipt=ledger.Receipt.from_legacy(*row[:7],row[7],row[8],row[9])
        found.setdefault(str(receipt.attempt_id),[]).append(receipt)
    for row in db.execute('''SELECT t.run_id,a.attempt_id,a.task_id,a.owner,a.generation,a.outcome,a.payload_sha256,a.authoritative,
        a.outcome NOT IN ('dns_temporary','timeout','transport','rate_limited') OR (t.state='failed' AND t.generation=a.generation)
        FROM get_attempt_receipts a JOIN get_tasks t ON t.id=a.task_id
        WHERE a.attempt_id=ANY(%s::uuid[]) AND (%s=2 OR t.run_id=%s)''',(ids,protocol,run)).fetchall():
        receipt=ledger.Receipt.from_legacy(*row[:7],row[7],row[8],False)
        found.setdefault(str(receipt.attempt_id),[]).append(receipt)
    return found


def accept(db,rows,protocol=2,pipeline=False):
    """Rows: run,attempt,task,domain,owner,generation,digest,outcome,auth,terminal.

    The caller owns the transaction and must write journal/checkpoint/counters
    before committing. Run partitions are created at run creation or migration.
    """
    if not rows:return []
    if protocol not in (2,3):raise ValueError('Unsupported receipt protocol')
    writer=db.execute('SELECT writer FROM get_receipt_control WHERE id=1 FOR SHARE').fetchone()[0]
    ledger.lock_attempts(db,[r[1] for r in rows])
    # V3 deliberately isolates identities by run. Prune unrelated ledger
    # partitions rather than probing every historical run on every batch.
    # The global attempt lock still serializes mixed V2/V3 admission.
    if protocol==3:
        scopes={}
        for row in rows:scopes.setdefault(row[0],[]).append(str(row[1]))
        cached={}
        for run,ids in scopes.items():
            for attempt,values in existing(db,ids,3,run).items():cached.setdefault(attempt,[]).extend(values)
    else:cached=existing(db,[str(r[1]) for r in rows],2)
    fresh=[];accepted=[]
    for raw in rows:
        run,attempt,task,domain,owner,generation,digest,outcome,authoritative,terminal=raw
        receipt=ledger.Receipt.from_legacy(run,attempt,task,owner,generation,outcome,digest,authoritative,terminal,pipeline)
        prior=cached.get(str(receipt.attempt_id),[])
        if protocol==3:prior=[r for r in prior if r.run_id==receipt.run_id]
        if ledger.match(prior,receipt):
            authoritative=bool(prior[0].flags & ledger.AUTHORITATIVE);terminal=bool(prior[0].flags & ledger.TERMINAL)
            accepted.append((*raw[:8],authoritative,terminal,False));continue
        fresh.append((raw,receipt));accepted.append((*raw,True))
        cached.setdefault(str(receipt.attempt_id),[]).append(receipt)
    if fresh:
        if REPLAY_ONLY.get():raise AdmissionHeld('New observations held by disk pressure')
        with db.cursor() as cursor:
            if writer=='compact':
                with cursor.copy('COPY get_receipt_ledger(run_id,attempt_id,identity_hash,flags) FROM STDIN') as copy:
                    for _,receipt in fresh:copy.write_row((receipt.run_id,receipt.attempt_id,receipt.identity_hash,receipt.flags))
            elif pipeline or protocol==3:
                cursor.executemany('INSERT INTO get_pipeline_receipts(run_id,attempt_id,task_id,domain_id,owner,generation,payload_sha256,outcome,authoritative,terminal,origin_pipeline) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',[(*r,pipeline) for r,_ in fresh])
            else:
                cursor.executemany('INSERT INTO get_attempt_receipts(attempt_id,task_id,owner,generation,payload_sha256,outcome,authoritative) VALUES(%s,%s,%s,%s,%s,%s,%s)',[(r[1],r[2],r[4],r[5],r[6],r[7],r[8]) for r,_ in fresh])
        totals=Counter();terminals=Counter()
        for raw,_ in fresh:
            if raw[8]:totals[(raw[0],raw[4])]+=1;terminals[(raw[0],raw[4])]+=int(raw[9])
        for (run,owner),count in sorted(totals.items(),key=lambda x:(str(x[0][0]),x[0][1])):
            db.execute('''INSERT INTO get_admission_seconds VALUES(%s,%s,date_trunc('second',now()),%s,%s)
                ON CONFLICT(run_id,owner,second) DO UPDATE SET attempts=get_admission_seconds.attempts+excluded.attempts,
                terminal=get_admission_seconds.terminal+excluded.terminal''',(run,owner,count,terminals[(run,owner)]))
    return accepted


def stage_tasks(db,owner,prepared,protocol=2,pipeline=False):
    ids=[r[0] for r in prepared]
    tasks={r[0]:r for r in db.execute('''SELECT id,run_id,domain_id,attempts,
        state='leased' AND owner=%s AND expires_at>now(),generation FROM get_tasks
        WHERE id=ANY(%s) ORDER BY id FOR UPDATE''',(owner,ids)).fetchall()}
    if len(tasks)!=len(set(ids)):raise ValueError('Unknown task')
    rows=[]
    for task,generation,attempt,outcome,payload,digest in prepared:
        t=tasks[task]
        rows.append((t[1],UUID(attempt),task,t[2],owner,generation,digest,outcome,t[4] and t[5]==generation,outcome not in TRANSIENT or t[3]>=3))
    accepted=accept(db,rows,protocol,pipeline)
    db.execute('''CREATE TEMP TABLE IF NOT EXISTS get_accepted_receipts(run_id uuid,attempt_id uuid,task_id bigint,
        domain_id bigint,owner text,generation bigint,payload_sha256 text,outcome text,authoritative boolean,
        terminal boolean,fresh boolean,result_attempt_id uuid) ON COMMIT DELETE ROWS''')
    with db.cursor() as cursor:
        with cursor.copy('COPY get_accepted_receipts FROM STDIN') as copy:
            for row in accepted:copy.write_row((*row,uuid5(UUID(str(row[0])),str(row[1])) if protocol==3 else row[1]))
    db.execute('ANALYZE get_accepted_receipts')
    return accepted
