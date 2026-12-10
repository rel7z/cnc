"""Compact immutable identities. No payload or task FK belongs in this ledger.

The compatibility release deliberately leaves legacy writers enabled. A caller
must hold one transaction across insert, journal, checkpoint and counters; this
module never commits on the caller's behalf.
"""
from dataclasses import dataclass
import hashlib
import json
from uuid import UUID

READER_VERSION=2
AUTHORITATIVE=1
TERMINAL=2
PIPELINE=4
KNOWN_FLAGS=AUTHORITATIVE|TERMINAL|PIPELINE
PREFIX=b'cnc-receipt-v1\x00'

SCHEMA='''
CREATE TABLE IF NOT EXISTS get_receipt_control (
 id integer PRIMARY KEY CHECK(id=1), writer text NOT NULL DEFAULT 'legacy'
 CHECK(writer IN ('legacy','compact')), minimum_reader integer NOT NULL DEFAULT 0
);
INSERT INTO get_receipt_control(id) VALUES(1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS get_receipt_ledger (
 run_id uuid NOT NULL, attempt_id uuid NOT NULL,
 identity_hash bytea NOT NULL CHECK(octet_length(identity_hash)=32),
 flags smallint NOT NULL CHECK(flags BETWEEN 0 AND 7),
 PRIMARY KEY(attempt_id,run_id)
) PARTITION BY LIST(run_id);
'''


def fingerprint(task_id,owner,generation,outcome,payload_sha256):
    """Versioned, unambiguous encoding of the exact legacy identity tuple."""
    if not isinstance(owner,str) or not isinstance(outcome,str):raise ValueError('Invalid identity')
    if not isinstance(payload_sha256,str) or len(payload_sha256)!=64:
        raise ValueError('Invalid payload digest')
    try:bytes.fromhex(payload_sha256)
    except ValueError:raise ValueError('Invalid payload digest') from None
    identity=[int(task_id),owner,int(generation),outcome,payload_sha256]
    return hashlib.sha256(PREFIX+json.dumps(identity,ensure_ascii=False,separators=(',',':')).encode('utf-8')).digest()


@dataclass(frozen=True)
class Receipt:
    run_id: UUID
    attempt_id: UUID
    identity_hash: bytes
    flags: int

    @classmethod
    def from_legacy(cls,run_id,attempt_id,task_id,owner,generation,outcome,payload_sha256,
                    authoritative,terminal,pipeline):
        flags=(AUTHORITATIVE if authoritative else 0)|(TERMINAL if terminal else 0)|(PIPELINE if pipeline else 0)
        return cls(UUID(str(run_id)),UUID(str(attempt_id)),fingerprint(task_id,owner,generation,outcome,payload_sha256),flags)


def reader_guard(db):
    row=db.execute('SELECT minimum_reader FROM get_receipt_control WHERE id=1').fetchone()
    if row and row[0]>READER_VERSION:raise RuntimeError('Receipt migration requires a newer reader; rollback refused')


def ensure_partition(db,run_id):
    from psycopg import sql
    run=UUID(str(run_id));name='get_receipt_run_'+run.hex
    # Schema-level DDL locks must always precede attempt locks.
    db.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s,0))',('receipt-partition:'+str(run),))
    db.execute(sql.SQL('CREATE TABLE IF NOT EXISTS {} PARTITION OF get_receipt_ledger FOR VALUES IN ({})').format(sql.Identifier(name),sql.Literal(run)))
    return name


def find(db,attempt_ids,protocol=2,run_id=None):
    if protocol not in (2,3):raise ValueError('Unsupported receipt protocol')
    if protocol==3 and run_id is None:raise ValueError('Protocol 3 requires run scope')
    ids=list({UUID(str(x)) for x in attempt_ids})
    if not ids:return {}
    rows=db.execute('SELECT run_id,attempt_id,identity_hash,flags FROM get_receipt_ledger WHERE attempt_id=ANY(%s::uuid[])'+
        (' AND run_id=%s' if protocol==3 else ''),(ids,UUID(str(run_id))) if protocol==3 else (ids,)).fetchall()
    result={}
    for run,attempt,digest,flags in rows:
        result.setdefault(str(attempt),[]).append(Receipt(run,attempt,bytes(digest),flags))
    return result


def match(receipts,expected):
    if not receipts:return False
    if any(r.run_id!=expected.run_id or r.identity_hash!=expected.identity_hash for r in receipts):
        raise ValueError('Attempt identity reused')
    return True


def lock_attempts(db,ids):
    from psycopg.pq import TransactionStatus
    if db.info.transaction_status!=TransactionStatus.INTRANS:raise RuntimeError('Attempt locks require caller transaction')
    keys=sorted({int.from_bytes(hashlib.sha256(UUID(str(x)).bytes).digest()[:8],'big',signed=True) for x in ids})
    if keys:db.execute('SELECT pg_advisory_xact_lock(k) FROM unnest(%s::bigint[]) AS locks(k) ORDER BY k',(keys,)).fetchall()


def insert(db,receipts,protocol=2):
    """Insert under sorted attempt locks, preserving global v2 collision rules.

    Partitions must be provisioned before this transaction. Large admission pools
    require max_locks_per_transaction sized for 1,024 locks per concurrent batch.
    This is NOT an activation switch: production writers remain legacy until the
    archive/backfill and all admission adapters have passed cutover checks.
    """
    if protocol not in (2,3):raise ValueError('Unsupported receipt protocol')
    from psycopg.pq import TransactionStatus
    if db.info.transaction_status!=TransactionStatus.INTRANS:
        raise RuntimeError('Receipt insert requires caller transaction')
    records=list(receipts)
    for r in records:
        if len(r.identity_hash)!=32 or not 0<=r.flags<=KNOWN_FLAGS:raise ValueError('Invalid compact receipt')
    lock_attempts(db,[r.attempt_id for r in records])
    existing=find(db,[r.attempt_id for r in records],2)
    fresh=[]
    for record in sorted(records,key=lambda r:(r.attempt_id,r.run_id)):
        prior=existing.get(str(record.attempt_id),[])
        if protocol==3:prior=[r for r in prior if r.run_id==record.run_id]
        if match(prior,record):continue
        db.execute('INSERT INTO get_receipt_ledger(run_id,attempt_id,identity_hash,flags) VALUES(%s,%s,%s,%s)',
            (record.run_id,record.attempt_id,record.identity_hash,record.flags))
        existing.setdefault(str(record.attempt_id),[]).append(record)
        fresh.append(record)
    return fresh


def filter_replays(db,owner,prepared,protocol=2,run_id=None):
    """Shared compatibility read for generic admission before touching tasks.

    Exact compact replays are removed from the write batch, including when GC
    removed their task. New observations still use the existing fenced writer.
    """
    if protocol not in (2,3):raise ValueError('Unsupported receipt protocol')
    cached=find(db,[r[2] for r in prepared],2)
    if not cached:return list(prepared)
    runs={row[0]:row[1] for row in db.execute('SELECT id,run_id FROM get_tasks WHERE id=ANY(%s)',([r[0] for r in prepared],)).fetchall()}
    fresh=[]
    for task,generation,attempt,outcome,payload,digest in prepared:
        prior=cached.get(str(UUID(attempt)),[])
        run=UUID(str(run_id)) if run_id is not None else runs.get(task)
        if protocol==3:
            if run is None:
                digest_match=fingerprint(task,owner,generation,outcome,digest)
                matches=[r for r in prior if r.identity_hash==digest_match]
                if len(matches)!=1:raise ValueError('Unknown task run for scoped replay')
                run=matches[0].run_id
            prior=[r for r in prior if r.run_id==run]
        if prior:
            expected=Receipt(run or prior[0].run_id,UUID(attempt),fingerprint(task,owner,generation,outcome,digest),0)
            match(prior,expected)
        else:fresh.append((task,generation,attempt,outcome,payload,digest))
    return fresh
