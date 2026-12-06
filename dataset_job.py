"""Durable domain import worker. Checkpoints and catalog batches commit together."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import time
from datetime import datetime, timezone

from dataset_tool import normalize_domain_fast


def run(file, database, source, progress, batch_size=50000, limit=None, lock_fd=None):
    file, database, progress = map(Path, (file, database, progress))
    if batch_size < 1 or (limit is not None and limit < 1):
        raise ValueError('Batch size and limit must be positive')
    stat = file.stat()
    identity = json.dumps([str(file.resolve()), stat.st_size, stat.st_mtime_ns, source])
    progress.parent.mkdir(parents=True, exist_ok=True)
    lock = os.fdopen(lock_fd, 'a+') if lock_fd is not None else progress.with_suffix('.lock').open('a+')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    db = sqlite3.connect(database, timeout=60)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA synchronous=NORMAL')
    db.execute('PRAGMA cache_size=-262144')
    db.execute('''CREATE TABLE IF NOT EXISTS dataset_jobs (
        identity TEXT PRIMARY KEY, import_id INTEGER NOT NULL,
        offset INTEGER NOT NULL DEFAULT 0, lines INTEGER NOT NULL DEFAULT 0,
        accepted INTEGER NOT NULL DEFAULT 0, rejected INTEGER NOT NULL DEFAULT 0,
        inserted INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'pending')''')
    with db:
        row = db.execute('SELECT * FROM dataset_jobs WHERE identity=?', (identity,)).fetchone()
        if row is None:
            ident = db.execute('INSERT INTO imports(source,imported_at) VALUES (?,?)',
                               (source, datetime.now(timezone.utc).isoformat())).lastrowid
            db.execute('INSERT INTO dataset_jobs(identity,import_id) VALUES (?,?)', (identity, ident))
            row = db.execute('SELECT * FROM dataset_jobs WHERE identity=?', (identity,)).fetchone()
    _, ident, offset, lines, accepted, rejected, inserted, state = row
    started, initial = time.monotonic(), accepted

    def report(status, error=None):
        payload = dict(status=status, import_id=ident, source=source, file=str(file),
                       lines_processed=lines, accepted=accepted, rejected=rejected,
                       inserted=inserted, byte_offset=offset, total_bytes=stat.st_size,
                       percent=round(100 * offset / max(1,stat.st_size), 2),
                       speed_rec_s=int((accepted-initial)/max(.1,time.monotonic()-started)),
                       updated_at=datetime.now(timezone.utc).isoformat())
        if error:
            payload['error'] = error
        temp = progress.with_suffix('.tmp')
        temp.write_text(json.dumps(payload))
        os.replace(temp, progress)
        print(json.dumps(payload), flush=True)
        return payload

    try:
        with file.open('rb') as stream:
            stream.seek(offset)
            while True:
                batch = []
                eof = False
                for _ in range(batch_size):
                    if limit is not None and accepted-initial >= limit:
                        break
                    raw = stream.readline()
                    if not raw:
                        eof = True
                        break
                    lines += 1
                    host, url = normalize_domain_fast(raw.decode('utf-8').strip())
                    if host:
                        accepted += 1
                        batch.append((url,host))
                    else:
                        rejected += 1
                offset = stream.tell()
                state = 'completed' if eof else 'ingesting'
                if limit is not None and accepted-initial >= limit and not eof:
                    state = 'paused'
                with db:
                    before = db.total_changes
                    batch.sort()
                    db.executemany('INSERT OR IGNORE INTO sites(url,host) VALUES (?,?)', batch)
                    inserted += db.total_changes-before
                    db.execute('UPDATE imports SET accepted=?,rejected=? WHERE id=?', (accepted,rejected,ident))
                    db.execute('UPDATE dataset_jobs SET offset=?,lines=?,accepted=?,rejected=?,inserted=?,status=? WHERE identity=?',
                               (offset,lines,accepted,rejected,inserted,state,identity))
                result = report(state)
                db.execute('PRAGMA wal_checkpoint(PASSIVE)')
                if state in ('completed','paused'):
                    return result
    except Exception as error:
        report('failed', str(error))
        raise
    finally:
        db.close()
        lock.close()


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('file', type=Path)
    p.add_argument('--database', type=Path, required=True)
    p.add_argument('--source', default='humbleworth:registered-domains')
    p.add_argument('--progress', type=Path, required=True)
    p.add_argument('--batch-size', type=int, default=50000)
    p.add_argument('--limit', type=int)
    p.add_argument('--lock-fd', type=int)
    a=p.parse_args()
    run(a.file,a.database,a.source,a.progress,a.batch_size,a.limit,a.lock_fd)
