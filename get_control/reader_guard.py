"""Persistent ExecStartPre guard, copied outside release symlinks."""
import ast,os
from pathlib import Path


def version(path):
    path=Path(path)
    if not path.is_file():return 0
    for node in ast.parse(path.read_text()).body:
        if isinstance(node,ast.Assign) and any(isinstance(t,ast.Name) and t.id=='READER_VERSION' for t in node.targets):
            return ast.literal_eval(node.value)
    return 0


def check(db,source):
    if not db.execute("SELECT to_regclass('get_receipt_control')").fetchone()[0]:return
    required=db.execute('SELECT minimum_reader FROM get_receipt_control WHERE id=1').fetchone()[0]
    if version(source)<required:raise RuntimeError('Release reader is below the database floor; unsafe rollback refused')


def main():
    import psycopg
    with psycopg.connect(os.environ.get('GET_DATABASE_URL','dbname=internet_map_get user=internet-map host=/var/run/postgresql'),autocommit=True,connect_timeout=5) as db:
        check(db,Path('/opt/internet-map/get_control/receipt_ledger.py'))

if __name__=='__main__':main()
