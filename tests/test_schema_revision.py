import os,unittest
from get_control.schema import initialize
import test_get_v2 as base

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class SchemaRevisionTests(unittest.TestCase):
 setUp=base.GetIntegrationTests.setUp
 tearDown=base.GetIntegrationTests.tearDown
 def test_cached_schema_does_not_reacquire_table_ddl_locks(self):
  import psycopg
  self.assertTrue(initialize(self.db));self.assertFalse(initialize(self.db))
  with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as other:
   other.execute('SET search_path TO '+self.schema)
   with other.transaction():
    other.execute('LOCK get_results IN ACCESS SHARE MODE')
    self.db.execute("SET statement_timeout='200ms'")
    self.assertFalse(initialize(self.db))
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_schema_revisions').fetchone()[0],1)
 def test_new_revision_applies_and_failed_revision_rolls_back(self):
  import psycopg
  self.assertTrue(initialize(self.db,'CREATE TABLE revision_a(id integer)'))
  self.assertFalse(initialize(self.db,'CREATE TABLE revision_a(id integer)'))
  self.assertTrue(initialize(self.db,'CREATE TABLE revision_b(id integer)'))
  with self.assertRaises(psycopg.errors.DivisionByZero):initialize(self.db,'CREATE TABLE revision_bad(id integer); SELECT 1/0')
  self.assertIsNone(self.db.execute("SELECT to_regclass('revision_bad')").fetchone()[0])
  self.assertEqual(self.db.execute('SELECT count(*) FROM get_schema_revisions').fetchone()[0],2)
 def test_initialized_api_startup_skips_extension_ddl(self):
  import asyncio,psycopg
  from aiohttp.test_utils import TestClient,TestServer
  from psycopg_pool import ConnectionPool
  from get_control.server import application
  from get_control.ingest import Storage
  initialize(self.db)
  async def check():
   pool=ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=5,kwargs={'autocommit':True,'options':'-c search_path='+self.schema+' -c statement_timeout=500'})
   try:
    with psycopg.connect(os.environ['GET_TEST_DSN'],autocommit=True) as blocker:
     blocker.execute('SET search_path TO '+self.schema)
     with blocker.transaction():
      blocker.execute('LOCK get_results IN ACCESS SHARE MODE')
      async with TestClient(TestServer(application(pool,self.root,'admin-'+'x'*40,Storage('local'),schema_initialized=True))) as http:
       r=await http.get('/api/v2/metrics',headers={'Authorization':'Bearer admin-'+'x'*40});self.assertEqual(r.status,200)
   finally:pool.close()
  asyncio.run(check())
