"""Broken persistent DB sessions must trigger a supervised fresh connection."""
import os,unittest
from unittest.mock import patch,MagicMock
import psycopg
from get_control import projection,result_archive
class ReconnectTests(unittest.TestCase):
 def exercise(self,module,operation):
  for kind in [psycopg.OperationalError,psycopg.InterfaceError]:
   with self.subTest(module=module.__name__,error=kind.__name__):
    with patch.dict(os.environ,{'GET_DATABASE_URL':'fixture-only'}),patch('sys.argv',['service']),patch.object(psycopg,'connect',return_value=MagicMock()),patch.object(module,'Health'),patch.object(module,operation,side_effect=kind('connection lost')),patch.object(module.logging,'exception'),patch.object(module.time,'sleep') as sleep:
     with self.assertRaises(kind):module.main()
     sleep.assert_not_called()
 def test_projection_restarts_instead_of_retrying_dead_session(self):self.exercise(projection,'step')
 def test_archive_restarts_with_unmodified_durable_queue(self):self.exercise(result_archive,'archive')

class HealthTests(unittest.TestCase):
 def test_empty_cycle_pulses_but_failure_does_not(self):
  import tempfile,json
  from pathlib import Path
  from get_control.service_health import Health,statuses
  with tempfile.TemporaryDirectory() as root,patch('get_control.service_health.notify') as notify:
   health=Health('projector-0',root);health.report(progress=0)
   notify.assert_called_once();notify.reset_mock()
   health.report('retrying','QueryCanceled');notify.assert_not_called()
   self.assertEqual(statuses(root)['projector-0']['state'],'retrying')
   with patch('get_control.service_health.time.time',return_value=health.last_write+61):
    self.assertEqual(statuses(root)['projector-0']['state'],'stale')
   self.assertEqual(statuses(root)['projector-1']['state'],'unavailable')
 def test_notify_delivers_watchdog_to_unix_socket(self):
  import socket,tempfile
  from get_control.service_health import notify
  with tempfile.TemporaryDirectory() as root,socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as channel:
   address=root+'/notify';channel.bind(address);channel.settimeout(1)
   with patch.dict(os.environ,{'NOTIFY_SOCKET':address}):notify('WATCHDOG=1')
   self.assertEqual(channel.recv(1024),b'WATCHDOG=1')
 def test_infrastructure_errors_are_not_poison(self):
  from get_control.service_health import infrastructure_error
  for error in [psycopg.OperationalError(),psycopg.InterfaceError(),psycopg.errors.QueryCanceled(),psycopg.errors.LockNotAvailable(),psycopg.errors.SerializationFailure(),psycopg.errors.DeadlockDetected()]:
   self.assertTrue(infrastructure_error(error))
  self.assertFalse(infrastructure_error(ValueError('invalid payload')))

if __name__=='__main__':unittest.main()
