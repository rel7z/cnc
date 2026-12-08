import asyncio,concurrent.futures,importlib.util,os,time,unittest
from get_control import server
import test_get_v2 as base

@unittest.skipUnless(os.environ.get('GET_TEST_DSN'),'Requires isolated server PostgreSQL')
class ControlIsolationTests(unittest.TestCase):
 def setUp(self):
  base.GetIntegrationTests.setUp(self)
  from get_control.schema import initialize
  initialize(self.db)
 tearDown=base.GetIntegrationTests.tearDown
 def exercise(self,factory):
  from aiohttp.test_utils import TestClient,TestServer
  from psycopg_pool import ConnectionPool
  async def run():
   kwargs={'autocommit':True,'options':'-c search_path='+self.schema}
   with ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=1,kwargs=kwargs) as busy,ConnectionPool(os.environ['GET_TEST_DSN'],min_size=1,max_size=2,kwargs=kwargs) as control,concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
    key='x'*40
    async with TestClient(TestServer(factory(busy,self.root,key,schema_initialized=True,control_pool=control,control_executor=executor))) as http:
     with busy.connection():
      start=time.monotonic()
      async with asyncio.timeout(2):
       response=await http.get('/api/v2/metrics',headers={'Authorization':'Bearer '+key})
       self.assertEqual(response.status,200,await response.text())
      self.assertLess(time.monotonic()-start,2)
  asyncio.run(run())
 def test_dashboard_responds_when_entire_submit_pool_is_occupied(self):self.exercise(server.application)
 @unittest.skipUnless(os.environ.get('GET_RECOVERY_FIXTURE'),'Production recovery source fixture')
 def test_recovery_build_also_keeps_dashboard_independent(self):
  spec=importlib.util.spec_from_file_location('get_control.recovery_fixture',os.environ['GET_RECOVERY_FIXTURE']);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
  self.exercise(module.application)
