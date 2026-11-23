"""Feed Internet Map's canonical catalog into discovery without HTTP requests."""
from contextlib import closing
import logging
from pathlib import Path
import sqlite3
import time

import wordpress_bulk as bulk

LOG = logging.getLogger('wordpress-generator')


def stage(root, state, catalog, limit=5000):
    if not (root / 'cutover.json').exists() or not catalog.exists():
        return 0
    with closing(sqlite3.connect(state, timeout=30)) as db:
        db.execute('CREATE TABLE IF NOT EXISTS map_catalog_cursor(slot INTEGER PRIMARY KEY CHECK(slot=1), url TEXT NOT NULL)')
        db.commit()
        available, target, refilling = db.execute('SELECT available,target,refilling FROM pool_policy').fetchone()
        if not refilling or available >= target:
            return 0
        row = db.execute('SELECT url FROM map_catalog_cursor WHERE slot=1').fetchone()
        cursor = row[0] if row else ''
        with closing(sqlite3.connect(catalog.resolve().as_uri() + '?mode=ro', uri=True, timeout=30)) as source:
            rows = source.execute('SELECT url FROM sites WHERE url>? ORDER BY url LIMIT ?',
                                  (cursor, min(limit, target - available))).fetchall()
        # Prepare a connection-local staging table without the scheduler writer lock.
        db.execute('CREATE TEMP TABLE incoming_catalog(host TEXT PRIMARY KEY,url TEXT NOT NULL) WITHOUT ROWID')
        db.executemany('INSERT OR IGNORE INTO incoming_catalog VALUES (?,?)',
                       (item for url, in rows if (item := bulk.homepage(url))))
        db.commit()
        with db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT url FROM map_catalog_cursor WHERE slot=1').fetchone()
            if (current[0] if current else '') != cursor:
                return 0  # Another feeder advanced this page; reread next iteration.
            available, target, refilling = db.execute('SELECT available,target,refilling FROM pool_policy').fetchone()
            if not refilling or available >= target:
                return 0
            if not rows:
                db.execute("INSERT OR REPLACE INTO map_catalog_cursor VALUES (1,'')")
                return 0
            added = db.execute("""INSERT OR IGNORE INTO ready_candidates(host,url,source)
                SELECT c.host,c.url,'catalog' FROM incoming_catalog c
                WHERE NOT EXISTS(SELECT 1 FROM generator_checked g WHERE g.host=c.host)
                AND NOT EXISTS(SELECT 1 FROM merged_hosts m WHERE m.host=c.host)
                AND NOT EXISTS(SELECT 1 FROM shard_hosts s WHERE s.host=c.host)
                AND NOT EXISTS(SELECT 1 FROM deferred d WHERE d.host=c.host AND d.until>unixepoch())
                LIMIT ?""", (target-available,)).rowcount
            db.execute('INSERT OR REPLACE INTO map_catalog_cursor VALUES (1,?)', (rows[-1][0],))
            db.execute('UPDATE pool_policy SET started=max(started,available>=10000),refilling=(available<target)')
            return added


def run(args, state):
    catalog = args.root.parent / 'catalog.db'
    while True:
        try:
            added = stage(args.root, state, catalog)
            if added and getattr(args, 'shard_ready_event', None):
                args.shard_ready_event.set()
        except (OSError, ValueError, sqlite3.Error) as error:
            LOG.warning('Internet Map catalog feed deferred (%s)', type(error).__name__)
            added = 0
        time.sleep(0.1 if added else 2)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--catalog', type=Path, required=True)
    parser.add_argument('--batch-size', type=int, default=20000)
    args = parser.parse_args()
    if not 1 <= args.batch_size <= 50000:
        parser.error('Batch size must be between 1 and 50000')
    logging.basicConfig(level=logging.INFO)
    while True:
        try:
            count = stage(args.root, args.root/'generator-state.db', args.catalog, args.batch_size)
            if count:
                LOG.info('Catalog batch queued: %s', count)
        except (OSError, sqlite3.Error) as error:
            LOG.warning('Catalog feed retry: %s', type(error).__name__)
            count = 0
        time.sleep(.01 if count else .5)
