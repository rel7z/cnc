"""Publish immutable deduplicated WordPress URL batches to the Drive watch folder."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3


def export(database, state, inbox, discovery=None):
    state, inbox = Path(state), Path(inbox)
    state.parent.mkdir(parents=True,exist_ok=True)
    inbox.mkdir(parents=True,exist_ok=True)
    with state.with_suffix('.lock').open('a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        db=sqlite3.connect(state)
        try:
            db.execute('CREATE TABLE IF NOT EXISTS emitted(url TEXT PRIMARY KEY)')
            db.execute('ATTACH DATABASE ? AS catalog',(Path(database).resolve().as_uri()+'?mode=ro',))
            candidates = "SELECT p.url FROM catalog.scan_progress p WHERE p.has_wordpress=1 AND p.evidence!='[]' AND p.status_code BETWEEN 200 AND 599"
            if discovery:
                db.execute('ATTACH DATABASE ? AS discovery',(Path(discovery).resolve().as_uri()+'?mode=ro',))
                candidates += " UNION SELECT url FROM discovery.merged_hosts"
            rows=db.execute('SELECT url FROM ('+candidates+') AS p WHERE NOT EXISTS(SELECT 1 FROM emitted e WHERE e.url=p.url) ORDER BY url').fetchall()
            target=inbox/'wordpress-all.txt'
            if not rows and target.exists():return {'published':0}
            all_urls={url for url, in db.execute('SELECT url FROM emitted')}
            all_urls.update(url for url, in rows)
            payload=''.join(url+'\n' for url in sorted(all_urls)).encode()
            digest=hashlib.sha256(payload).hexdigest()

            temporary=state.parent/'wp-export.tmp'
            temporary.write_bytes(payload)
            os.replace(temporary,target)
            with db:db.executemany('INSERT OR IGNORE INTO emitted VALUES (?)',rows)
            return {'published':len(rows),'filename':target.name,'sha256':digest}
        finally:db.close()


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--database',type=Path,required=True)
    p.add_argument('--state',type=Path,required=True)
    p.add_argument('--inbox',type=Path,required=True)
    p.add_argument('--discovery',type=Path)
    a=p.parse_args()
    print(json.dumps(export(a.database,a.state,a.inbox,a.discovery)))
