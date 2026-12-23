import json, math, plistlib, shutil, subprocess, socket, tempfile, threading, time, types, unittest, urllib.error, urllib.request
from pathlib import Path
from unittest.mock import patch
import worker_traffic as traffic
import worker_snmp as snmp
from worker_traffic_sample import counters

class TrafficTests(unittest.TestCase):
 def test_login_service_recovers_from_transient_bootstrap_failure(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);attempts=[]
   def run(args,**kwargs):
    if 'bootstrap' in args:
     attempts.append(args);return subprocess.CompletedProcess(args,5 if len(attempts)==1 else 0,'','')
    return subprocess.CompletedProcess(args,0,'','')
   with patch.object(traffic.sys,'platform','darwin'),patch.object(traffic,'SUPPORT',root),patch.object(traffic,'AGENT',root/'agent.plist'),patch.object(traffic,'healthy',return_value=None),patch.object(traffic,'loaded',return_value=False),patch.object(traffic.subprocess,'run',side_effect=run),patch.object(traffic.time,'sleep'):
    traffic.install_agent(types.SimpleNamespace(profile=root/'workers.json',port=8765))
   self.assertEqual(len(attempts),2);self.assertTrue((root/'agent.plist').is_file())
   args=plistlib.loads((root/'agent.plist').read_bytes())['ProgramArguments'];installed=Path(args[2])
   self.assertTrue(installed.is_relative_to(root/'traffic-runtime'));self.assertTrue(installed.with_name('worker_traffic.html').is_file())

 def test_missing_page_returns_http_503_instead_of_false_health(self):
  t,_=self.tracker()
  with patch.object(traffic.Path,'read_bytes',side_effect=FileNotFoundError('missing UI')):handler=traffic.handler(types.SimpleNamespace(traffic=t),'fixture')
  server=traffic.bind_local(0,handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();base='http://127.0.0.1:'+str(server.server_port)
  try:
   for path in ['/','/health']:
    with self.assertRaises(urllib.error.HTTPError) as e:urllib.request.urlopen(base+path)
    self.assertEqual(e.exception.code,503);e.exception.close()
  finally:server.shutdown();server.server_close()

 def test_page_remains_available_if_asset_is_removed_after_startup(self):
  t,_=self.tracker();page=b'<!doctype html><title>Traffic fixture</title>'
  with patch.object(traffic.Path,'read_bytes',return_value=page):handler=traffic.handler(types.SimpleNamespace(traffic=t),'fixture')
  server=traffic.bind_local(0,handler);thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();base='http://127.0.0.1:'+str(server.server_port)
  try:
   with patch.object(traffic.Path,'read_bytes',side_effect=FileNotFoundError('source removed')):
    with urllib.request.urlopen(base+'/') as response:self.assertEqual(response.read(),page)
    with urllib.request.urlopen(base+'/health') as response:self.assertTrue(json.load(response)['assets_ready'])
  finally:server.shutdown();server.server_close()
 def test_snmp_falls_back_to_authenticated_tcp_and_reuses_it(self):
  sample={'t':1,'rx':10,'tx':20,'interface':'eth0'};calls=[]
  def run(args,**kwargs):
   calls.append(args);self.assertIn('authPriv',args);self.assertIn('SHA-256',args);self.assertIn('AES',args)
   return subprocess.CompletedProcess(args,1,'','Timeout') if args[-2].startswith('udp:') else subprocess.CompletedProcess(args,0,json.dumps(sample).encode().hex(),'')
  with patch.object(snmp,'_TRANSPORT',{}),patch.object(snmp,'binary',return_value='dummy-snmpget'),patch.object(snmp.subprocess,'run',side_effect=run):
   self.assertEqual(snmp.query({'address':'192.0.2.1'}),sample);self.assertEqual(snmp.query({'address':'192.0.2.1'}),sample)
  self.assertEqual([x[-2].split(':')[0] for x in calls],['udp','tcp','tcp'])
 def test_snmp_client_failed_replace_keeps_last_good_private_configuration(self):
  with tempfile.TemporaryDirectory() as d:
   root=Path(d);path=root/'snmp.conf';path.write_text('last-good')
   dummy={'username':'dummy_user','auth':'dummy_authentication','privacy':'dummy_privacy','generation':'dummy_generation'}
   with patch.object(snmp,'CLIENT',root),patch.object(snmp,'secret',return_value=dummy):
    with patch.object(snmp.os,'replace',side_effect=OSError('dummy write failure')):
     with self.assertRaises(OSError):snmp.client_config()
    self.assertEqual(path.read_text(),'last-good');self.assertEqual(list(root.glob('.snmp-*')),[])
    snmp.client_config();self.assertEqual(path.stat().st_mode&0o777,0o600)
    self.assertIn('defSecurityLevel authPriv',path.read_text());self.assertIn('defAuthType SHA-256',path.read_text())
 def tracker(self):
  now=[0.0];t=traffic.Traffic(lambda:now[0]);t.configure([{'alias':'worker-01','address':'203.0.113.1'},{'alias':'worker-02','address':'203.0.113.2'}]);return t,now
 def test_rates_use_actual_elapsed_time_and_aggregate(self):
  t,now=self.tracker()
  for name in ['worker-01','worker-02']:t.sample(name,{'t':100,'rx':1000,'tx':2000,'interface':'eth0'})
  now[0]=2
  for name in ['worker-01','worker-02']:t.sample(name,{'t':102,'rx':3000,'tx':6000,'interface':'eth0'})
  state=t.snapshot();self.assertEqual(state['aggregate']['rx_bps'],2000);self.assertEqual(state['aggregate']['tx_bps'],4000);self.assertEqual(state['aggregate']['received'],4000);self.assertEqual(state['aggregate']['online'],2)
 def test_stale_nodes_are_not_shown_as_zero_or_included_in_active_totals(self):
  t,now=self.tracker();t.sample('worker-01',{'t':1,'rx':1,'tx':2,'interface':'eth0'});now[0]=2;t.sample('worker-01',{'t':3,'rx':100,'tx':200,'interface':'eth0'});now[0]=11
  state=t.snapshot();self.assertIsNone(state['aggregate']['rx_bps']);self.assertEqual(state['workers'][0]['status'],'stale');self.assertIsNone(state['workers'][0]['rx_bps'])
 def test_duplicate_cached_sample_does_not_reset_a_live_rate(self):
  t,now=self.tracker();t.sample('worker-01',{'t':1,'rx':100,'tx':200,'interface':'eth0'});now[0]=2
  sample={'t':3,'rx':300,'tx':600,'interface':'eth0'};t.sample('worker-01',sample);now[0]=4;t.sample('worker-01',sample)
  self.assertEqual(t.snapshot()['workers'][0]['status'],'online');self.assertEqual(t.snapshot()['workers'][0]['rx_bps'],100)
  now[0]=12;t.sample('worker-01',sample);self.assertEqual(t.snapshot()['workers'][0]['status'],'stale')
 def test_reboot_and_interface_change_rebase_without_spikes(self):
  t,now=self.tracker();t.sample('worker-01',{'t':1000,'rx':999999,'tx':999999,'interface':'eth0'});now[0]=2;t.sample('worker-01',{'t':1,'rx':100,'tx':100,'interface':'eth0'})
  self.assertIsNone(t.snapshot()['workers'][0]['rx_bps']);self.assertEqual(t.snapshot()['aggregate']['received'],0)
  now[0]=4;t.sample('worker-01',{'t':3,'rx':500,'tx':500,'interface':'ens3'});self.assertIsNone(t.snapshot()['workers'][0]['rx_bps'])
 def test_first_sample_is_warming_and_auth_failure_is_visible(self):
  t,now=self.tracker();t.sample('worker-01',{'t':1,'rx':100,'tx':200,'interface':'eth0'});t.failed('worker-02','SNMP authentication failed');state=t.snapshot()
  self.assertEqual(state['workers'][0]['status'],'warming');self.assertEqual(state['workers'][1]['status'],'offline');self.assertIsNone(state['aggregate']['rx_bps'])
 def test_history_is_bounded_and_invalid_samples_rejected(self):
  t,_=self.tracker()
  for _ in range(500):t.snapshot(record=True)
  self.assertEqual(len(t.snapshot()['history']),300)
  with self.assertRaises(ValueError):t.sample('worker-01',{'t':float('inf'),'rx':1,'tx':2,'interface':'eth0'})
 def test_default_interface_only_avoids_loopback_and_bridge_double_counting(self):
  dev='header\nheader\n lo: 999 0 0 0 0 0 0 0 999 0 0 0 0 0 0 0\n eth0: 100 0 0 0 0 0 0 0 200 0 0 0 0 0 0 0\n docker0: 99999 0 0 0 0 0 0 0 99999 0 0 0 0 0 0 0\n'
  routes='Iface Destination Gateway Flags RefCnt Use Metric Mask\neth0 00000000 0100000A 0003 0 0 100 00000000\n'
  value=counters(dev,routes);self.assertEqual(value['interface'],'eth0');self.assertEqual(value['rx'],100);self.assertEqual(value['tx'],200)
 def test_snmp_install_script_is_valid_and_only_read_access_is_configured(self):
  compile(snmp.INSTALL,'snmp-install','exec');self.assertIn("rouser ",snmp.INSTALL);self.assertNotIn('rwuser ',snmp.INSTALL);self.assertNotIn('rocommunity ',snmp.INSTALL);self.assertIn('SHA-256',snmp.INSTALL);self.assertIn(' AES ',snmp.INSTALL)
 def test_port_conflict_chooses_a_different_loopback_port(self):
  t,_=self.tracker();h=traffic.handler(types.SimpleNamespace(traffic=t),'test')
  first=traffic.bind_local(0,h)
  try:
   second=traffic.bind_local(first.server_port,h)
   try:self.assertNotEqual(first.server_port,second.server_port);self.assertEqual(second.server_address[0],'127.0.0.1')
   finally:second.server_close()
  finally:first.server_close()
 def test_http_api_is_read_only_and_never_exposes_credentials(self):
  t,_=self.tracker();server=traffic.bind_local(0,traffic.handler(types.SimpleNamespace(traffic=t),'fixture'));thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start();base='http://127.0.0.1:'+str(server.server_port)
  try:
   with urllib.request.urlopen(base+'/api/traffic') as f:body=f.read().decode();data=json.loads(body)
   self.assertEqual(len(data['workers']),2);self.assertNotIn('password',body);self.assertNotIn('private_key',body)
   for request in [urllib.request.Request(base+'/api/traffic',headers={'Origin':'https://example.com'}),urllib.request.Request(base+'/api/traffic',headers={'Host':'example.com'}),urllib.request.Request(base+'/worker-password.json')]:
    with self.assertRaises(urllib.error.HTTPError) as error:urllib.request.urlopen(request)
    error.exception.close()
  finally:server.shutdown();server.server_close()

 @unittest.skipUnless(shutil.which('node'),'Node unavailable')
 def test_frontend_bytes_and_bits_are_not_confused(self):
  from pathlib import Path
  html=Path(traffic.__file__).with_name('worker_traffic.html').read_text()
  formatter=html[html.index('function rate('):html.index('function bytes(')]
  code="let mode='bytes';"+formatter+"console.log(rate(1000000));mode='bits';console.log(rate(1000000));console.log(rate(null));"
  result=subprocess.run(['node'],input=code,text=True,capture_output=True,check=True)
  self.assertEqual(result.stdout.splitlines(),['1.00 MB/s','8.00 Mbps','—'])

if __name__=='__main__':unittest.main()
