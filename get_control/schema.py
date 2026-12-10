"""Apply a schema revision once, not blocking collector tables on every restart."""
import hashlib
from pathlib import Path

META='''CREATE TABLE IF NOT EXISTS get_schema_revisions (
 sha256 text PRIMARY KEY,applied_at timestamptz NOT NULL DEFAULT now()
)'''


def schema_text():
    from . import snapshots,plugins,plugin_search,wordpress_live,wordpress_backup
    # Include extension schemas in both the revision and the atomic migration.
    # Some older core schema files did not contain the snapshots table.
    parts=[Path(__file__).with_name('schema.sql').read_text()]+[module.SCHEMA for module in (snapshots,plugins,plugin_search,wordpress_live,wordpress_backup)]
    return '\n'.join(part.strip().rstrip(';')+';' for part in parts)


def initialize(db,text=None):
    if db.execute("SELECT to_regclass('get_receipt_control')").fetchone()[0]:
        from .receipt_ledger import reader_guard
        reader_guard(db)
    text=schema_text() if text is None else text
    digest=hashlib.sha256(text.encode()).hexdigest()
    db.execute(META)
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtext('internet-map-schema-migration'))")
        if db.execute('SELECT 1 FROM get_schema_revisions WHERE sha256=%s',(digest,)).fetchone():return False
        db.execute(text)
        db.execute('INSERT INTO get_schema_revisions(sha256) VALUES (%s)',(digest,))
    return True
