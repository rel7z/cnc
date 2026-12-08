"""Broken persistent DB sessions must trigger a supervised fresh connection."""
import os,unittest
from unittest.mock import patch,MagicMock
import psycopg
from get_control import projection,result_archive
class ReconnectTests(unittest.TestCase):
 def exercise(self,module,operation):
  for kind in [psycopg.OperationalError,psycopg.InterfaceError]:
   with self.subTest(module=module.__name__,error=kind.__name__):
    with patch.dict(os.environ,{'GET_DATABASE_URL':'fixture-only'}),patch('sys.argv',['service']),patch.object(psycopg,'connect',return_value=MagicMock()),patch.object(module,operation,side_effect=kind('connection lost')),patch.object(module.logging,'exception'),patch.object(module.time,'sleep') as sleep:
     with self.assertRaises(kind):module.main()
     sleep.assert_not_called()
 def test_projection_restarts_instead_of_retrying_dead_session(self):self.exercise(projection,'step')
 def test_archive_restarts_with_unmodified_durable_queue(self):self.exercise(result_archive,'archive')
if __name__=='__main__':unittest.main()
