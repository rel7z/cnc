import tempfile
import sqlite3
from pathlib import Path
import unittest
from wp_export import export


class ExportTests(unittest.TestCase):
    def test_verified_only_and_idempotent(self):
        with tempfile.TemporaryDirectory() as folder:
            p=Path(folder)
            with sqlite3.connect(p/'catalog.db') as db:
                db.execute('CREATE TABLE scan_progress(url TEXT,has_wordpress INTEGER,evidence TEXT,status_code INTEGER)')
                db.executemany('INSERT INTO scan_progress VALUES (?,?,?,?)',[
                    ('https://yes.org/',1,'["generator"]',200),
                    ('https://no.org/',0,'[]',200),
                    ('https://missing.org/',1,'["generator"]',404),
                    ('https://failed.org/',1,'["generator"]',0)])
            with sqlite3.connect(p/'discovery.db') as db:
                db.execute('CREATE TABLE merged_hosts(host TEXT,url TEXT)')
                db.executemany('INSERT INTO merged_hosts VALUES (?,?)',[
                    ('yes.org','https://yes.org/'),('other.org','https://other.org/')])
            first=export(p/'catalog.db',p/'state.db',p/'inbox',p/'discovery.db')
            self.assertEqual(first['published'],3)
            self.assertEqual((p/'inbox'/first['filename']).read_text(),'https://missing.org/\nhttps://other.org/\nhttps://yes.org/\n')
            self.assertEqual(export(p/'catalog.db',p/'state.db',p/'inbox',p/'discovery.db'),{'published':0})
