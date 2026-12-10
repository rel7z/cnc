import importlib.util,json,tempfile,unittest
from pathlib import Path
from get_control.progress import Monitor,Sample
from get_control.capacity import forecast,GIB

class ProgressTests(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.path=Path(self.temp.name)/'monitor.json';self.monitor=Monitor(self.path)
 def tearDown(self):self.temp.cleanup()
 def observe(self,t,counter=0,backlog=1,available=True,reason=None):return self.monitor.observe(Sample('worker',counter,backlog,available,reason),t)
 def test_stall_requires_three_real_confirmation_windows(self):
  self.assertEqual(self.observe(0)['state'],'running')
  self.assertFalse(self.observe(60).get('recover',False))
  self.assertFalse(self.observe(70).get('recover',False))
  self.assertFalse(self.observe(80).get('recover',False))
  self.assertTrue(self.observe(90)['recover'])
  self.assertEqual(Monitor(self.path).state['worker']['attempts'],[90])
 def test_heartbeat_does_not_count_but_real_counter_does(self):
  for t in range(0,85,5):self.observe(t)
  self.assertEqual(self.observe(85,counter=1)['state'],'running')
  self.assertEqual(self.monitor.state['worker']['last_progress_at'],85)
 def test_pauses_and_empty_sources_do_not_restart(self):
  for reason in ['paused','backpressured_cpu','backpressured_disk','provider_locked','provider_cooldown','waiting_worker','waiting_retention','waiting_capacity']:
   self.assertFalse(self.observe(1000,reason=reason).get('recover',False))
  self.assertFalse(self.observe(2000,backlog=0).get('recover',False))
  self.assertFalse(self.observe(3000,available=False).get('recover',False))
 def test_new_work_after_long_idle_gets_full_grace_period(self):
  self.observe(0,backlog=0);self.observe(10000,backlog=0)
  self.assertEqual(self.observe(20000)['state'],'running')
  self.assertFalse(self.observe(20060).get('recover',False))
  for t in [20070,20080]:self.observe(t)
  self.assertTrue(self.observe(20090)['recover'])
 def test_recovery_budget_survives_monitor_restart(self):
  self.monitor.claim_recovery('worker',0)
  self.assertFalse(Monitor(self.path).claim_recovery('worker',300).get('recover',False))
  self.assertTrue(Monitor(self.path).claim_recovery('worker',600)['recover'])
  self.assertTrue(Monitor(self.path).claim_recovery('worker',1200)['recover'])
  self.assertEqual(Monitor(self.path).claim_recovery('worker',1800)['state'],'blocked')
 def test_backward_clock_correction_does_not_restart(self):
  self.observe(1000);self.assertEqual(self.observe(100)['state'],'running')

class ForecastTests(unittest.TestCase):
 def sample(self):return {'attempts_per_terminal':1.55,'ledger_bytes_per_attempt':170,'inventory_bytes_per_terminal':100,'resident_bytes':8*GIB}
 def test_full_50m_includes_retries_20_percent_and_40_gib(self):
  result=forecast(50000000,self.sample(),100*GIB)
  self.assertEqual(result['expected_attempts'],77500000)
  self.assertEqual(result['required_free_bytes'],int((50000000*(1.55*180+100)+8*GIB)*1.2+40*GIB))
  self.assertTrue(result['allowed']);self.assertFalse(forecast(50000000,self.sample(),40*GIB)['allowed'])
 def test_invalid_samples_are_rejected(self):
  for x in [-1,float('nan'),float('inf')]:
   sample=self.sample();sample['attempts_per_terminal']=x
   with self.assertRaises(ValueError):forecast(10,sample,100*GIB)

class SourceIsolationTests(unittest.TestCase):
 def test_stale_waiting_message_does_not_hide_a_stuck_source(self):
  from get_control.source_lane import Lane
  from unittest.mock import MagicMock,patch
  import tempfile
  with tempfile.TemporaryDirectory() as root:
   lane=Lane('cc','unused',root);lane.process=MagicMock();lane.process.is_alive.return_value=True
   lane.pipe=MagicMock();lane.pipe.get_nowait.side_effect=__import__('queue').Empty
   lane.last_message=0;lane.wait_reason='waiting_worker'
   self.assertEqual(lane.tick(1)['state'],'waiting_worker')
   self.assertEqual(lane.tick(31)['state'],'running')
   lane.tick(91);lane.tick(101);lane.tick(111)
   result=lane.tick(121)
   self.assertTrue(result['recover']);self.assertIsNone(lane.process)
 def test_pause_period_does_not_trigger_recovery(self):
  from get_control.progress import Monitor,Sample
  import tempfile
  from pathlib import Path
  with tempfile.TemporaryDirectory() as root:
   monitor=Monitor(Path(root)/'recovery.json')
   for now in range(0,1000,10):
    self.assertFalse(monitor.observe(Sample('source-ct',0,1,wait_reason='provider_locked'),now).get('recover',False))


class SourceTelemetryTests(unittest.TestCase):
 def test_full_telemetry_queue_never_stops_collection(self):
  from queue import Queue
  from get_control.source_lane import Reporter
  channel=Queue(maxsize=1);reporter=Reporter(channel)
  for _ in range(10000):reporter.send(1)
  self.assertEqual(channel.qsize(),1)
  self.assertEqual(reporter.counter,10000)
  channel.get_nowait();reporter.send(5)
  self.assertEqual(channel.get_nowait()['counter'],10005)
 def test_parent_drain_is_bounded_even_if_source_keeps_reporting(self):
  from get_control.source_lane import Lane
  from unittest.mock import MagicMock
  import tempfile
  with tempfile.TemporaryDirectory() as root:
   lane=Lane('cc','unused',root);lane.process=MagicMock();lane.process.is_alive.return_value=True
   lane.pipe=MagicMock();lane.pipe.get_nowait.return_value={'counter':1,'wait_reason':None}
   lane.tick(10)
   self.assertEqual(lane.pipe.get_nowait.call_count,8)
