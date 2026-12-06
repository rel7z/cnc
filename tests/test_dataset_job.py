import contextlib
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from dataset_job import run
from dataset_tool import get_dataset_system_status
from main import connect


class DatasetJobTests(unittest.TestCase):
    def test_resume_preserves_job_and_deduplicates(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)
            f=p/'domains.txt'
            f.write_text('a.com\nb.org\na.com\nc.net\n')
            connect(p/'db').close()
            with contextlib.redirect_stdout(io.StringIO()):
                first=run(f,p/'db','test',p/'progress',2,2)
                second=run(f,p/'db','test',p/'progress',2)
                again=run(f,p/'db','test',p/'progress',2)
            self.assertEqual(first['status'],'paused')
            self.assertEqual(second['status'],'completed')
            self.assertEqual(first['import_id'],second['import_id'])
            self.assertEqual(second['accepted'],4)
            self.assertEqual(second['inserted'],3)
            self.assertEqual(again['accepted'],4)
            with sqlite3.connect(p/'db') as db:
                self.assertEqual(db.execute('SELECT count(*) FROM sites').fetchone()[0],3)
                self.assertEqual(db.execute('SELECT count(*) FROM imports').fetchone()[0],1)

    def test_status_does_not_double_count_legacy_prefix_import(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)
            f=p/'registered-domains.txt'
            f.write_text('a.com\nb.org\nc.net\n')
            db=connect(p/'db')
            with db:
                db.execute("INSERT INTO imports(source,imported_at,accepted) VALUES ('humbleworth:registered-domains','test',2)")
            db.close()
            with contextlib.redirect_stdout(io.StringIO()):
                run(f,p/'db','humbleworth:registered-domains',p/'progress',2)
            status=get_dataset_system_status(p,p/'db')
            self.assertEqual(status['datasets'][0]['imported_count'],3)
