#!/usr/bin/env python3
"""Read-only traffic dashboard on the Mac, polled over encrypted SNMPv3."""
import argparse, collections, math, fcntl, hashlib, http.server, json, logging, logging.handlers, os, plistlib, selectors, shlex, signal, socket, subprocess, sys, tempfile, threading, time, urllib.parse, urllib.request, uuid, webbrowser
from pathlib import Path
from worker_fleet import SUPPORT, profile, private_json

APP='cnc-worker-traffic-v1'
STATE=SUPPORT/'traffic-monitor.json'
LABEL='com.cnc.workers.traffic'
AGENT=Path.home()/'Library/LaunchAgents'/ (LABEL+'.plist')

class Traffic:
 def __init__(self,clock=time.monotonic):
  self.clock=clock;self.lock=threading.RLock();self.nodes={};self.history=collections.deque(maxlen=300);self.started=time.time()
 def configure(self,workers):
  with self.lock:
   names={w['alias'] for w in workers}
   for name in set(self.nodes)-names:del self.nodes[name]
   for w in workers:
    old=self.nodes.get(w['alias'])
    if old and old['address']==w['address']:continue
    self.nodes[w['alias']]={'alias':w['alias'],'address':w['address'],'interface':None,'last':None,'sample':None,'rx_bps':None,'tx_bps':None,'received':0,'sent':0,'error':None,'spark':collections.deque(maxlen=45)}
 def sample(self,name,data):
  with self.lock:
   if name not in self.nodes:return
   node=self.nodes[name]
   if 'error' in data:node['error']='Network counters unavailable';return
   if not isinstance(data.get('interface'),str) or not all(isinstance(data.get(k),(int,float)) and not isinstance(data.get(k),bool) and data[k]>=0 and math.isfinite(data[k]) for k in ['t','rx','tx']):raise ValueError('Invalid traffic sample')
   old=node['sample'];rx_rate=tx_rate=None
   if old and old['interface']==data['interface'] and data['t']==old['t']:return
   if old and data['t']<old['t'] and data['rx']>=old['rx'] and data['tx']>=old['tx']:return
   if old and old['interface']==data['interface'] and data['t']>old['t'] and data['rx']>=old['rx'] and data['tx']>=old['tx']:
    elapsed=data['t']-old['t'];rx=data['rx']-old['rx'];tx=data['tx']-old['tx'];rx_rate=rx/elapsed;tx_rate=tx/elapsed;node['received']+=rx;node['sent']+=tx
   node.update(sample=data,last=self.clock(),interface=data['interface'],rx_bps=rx_rate,tx_bps=tx_rate,error=None)
   if rx_rate is not None:node['spark'].append(rx_rate+tx_rate)
 def failed(self,name,message):
  with self.lock:
   if name in self.nodes:self.nodes[name]['error']=message
 def snapshot(self,record=False):
  with self.lock:
   now=self.clock();workers=[]
   for node in sorted(self.nodes.values(),key=lambda n:n['alias']):
    age=now-node['last'] if node['last'] is not None else None
    status='offline' if age is None and node['error'] else 'connecting' if age is None else 'stale' if age>8 or node['error'] else 'warming' if node['rx_bps'] is None else 'online'
    workers.append({'alias':node['alias'],'address':node['address'],'interface':node['interface'],'status':status,'age':round(age,1) if age is not None else None,'rx_bps':node['rx_bps'] if status=='online' else None,'tx_bps':node['tx_bps'] if status=='online' else None,'received':node['received'],'sent':node['sent'],'rx_boot':node['sample']['rx'] if node['sample'] else None,'tx_boot':node['sample']['tx'] if node['sample'] else None,'error':node['error'],'spark':list(node['spark'])})
   live=[w for w in workers if w['status']=='online']
   aggregate={'rx_bps':sum(w['rx_bps'] for w in live) if live else None,'tx_bps':sum(w['tx_bps'] for w in live) if live else None,'received':sum(w['received'] for w in workers),'sent':sum(w['sent'] for w in workers),'online':len(live),'total':len(workers)}
   if record:self.history.append({'t':time.time(),'rx':aggregate['rx_bps'],'tx':aggregate['tx_bps']})
   return {'started_at':self.started,'now':time.time(),'aggregate':aggregate,'workers':workers,'history':list(self.history),'interval':2}

class Collector:
 def __init__(self,inventory,worker,traffic):
  self.inventory=inventory;self.worker=worker;self.traffic=traffic;self.stop=threading.Event()
  self.thread=threading.Thread(target=self.run,daemon=True)
 def close(self):self.stop.set()
 def run(self):
  from worker_snmp import query
  while not self.stop.is_set():
   started=time.monotonic()
   try:self.traffic.sample(self.worker['alias'],query(self.worker))
   except Exception as error:self.traffic.failed(self.worker['alias'],str(error) if isinstance(error,RuntimeError) else 'SNMP sampling unavailable')
   self.stop.wait(max(0.1,2-(time.monotonic()-started)))

class Monitor:
 def __init__(self,path):self.path=Path(path);self.traffic=Traffic();self.collectors={};self.stop=threading.Event();self.thread=threading.Thread(target=self.run,daemon=True)
 def run(self):
  next_reload=0
  while not self.stop.is_set():
   if time.monotonic()>=next_reload:
    next_reload=time.monotonic()+5
    try:
     inventory=profile(self.path);workers={w['alias']:w for w in inventory['workers']};self.traffic.configure(inventory['workers'])
     for name in list(self.collectors):
      old=self.collectors[name]
      if name not in workers or old.worker['address']!=workers[name]['address'] or old.inventory.get('password_file')!=inventory.get('password_file'):
       old.close();del self.collectors[name]
     for name,worker in workers.items():
      if name not in self.collectors:
       collector=Collector(inventory,worker,self.traffic);self.collectors[name]=collector;collector.thread.start()
    except (OSError,ValueError):pass
   self.traffic.snapshot(record=True);self.stop.wait(2)
 def close(self):
  self.stop.set()
  for collector in self.collectors.values():collector.close()

class Server(http.server.ThreadingHTTPServer):
 daemon_threads=True
 allow_reuse_address=True
 def handle_error(self,*unused):pass

def handler(monitor,instance):
 try:ui=Path(__file__).with_name('worker_traffic.html').read_bytes()
 except OSError:ui=None
 class Handler(http.server.BaseHTTPRequestHandler):
  def log_message(self,*unused):pass
  def do_GET(self):
   port=self.server.server_port;allowed={'127.0.0.1:'+str(port),'localhost:'+str(port)}
   if self.headers.get('Host') not in allowed or self.headers.get('Origin') and self.headers['Origin'] not in {'http://'+host for host in allowed}:
    self.send_error(403);return
   path=urllib.parse.urlsplit(self.path).path
   if path in ('/','/health') and ui is None:
    self.send_error(503,'Dashboard assets are missing; reinstall the traffic runtime');return
   if path=='/health':body=json.dumps({'application':APP,'instance':instance,'assets_ready':True}).encode();content='application/json'
   elif path=='/api/traffic':body=json.dumps(monitor.traffic.snapshot(),allow_nan=False).encode();content='application/json'
   elif path=='/':body=ui;content='text/html; charset=utf-8'
   else:self.send_error(404);return
   self.send_response(200);self.send_header('Content-Type',content);self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Referrer-Policy','no-referrer');self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'");self.end_headers();self.wfile.write(body)
 return Handler

def healthy():
 try:
  saved=json.loads(STATE.read_text());url=urllib.parse.urlsplit(saved['url'])
  if url.hostname!='127.0.0.1' or url.scheme!='http':return None
  with urllib.request.urlopen(saved['url']+'health',timeout=2) as response:data=json.load(response)
  if data.get('application')==APP and data.get('instance')==saved.get('instance'):return saved
 except (OSError,ValueError,KeyError):pass
 return None

def bind_local(port,request_handler):
 for candidate in (list(range(port,port+20))+[0] if port else [0]):
  try:return Server(('127.0.0.1',candidate),request_handler)
  except OSError:continue
 raise RuntimeError('No localhost port available')


def serve(args):
 SUPPORT.mkdir(mode=0o700,parents=True,exist_ok=True)
 with (SUPPORT/'traffic-monitor.lock').open('a') as lock:
  try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  except BlockingIOError:return
  monitor=Monitor(args.profile);server=bind_local(args.port,handler(monitor,args.instance))
  server.timeout=1;private_json(STATE,{'url':'http://127.0.0.1:'+str(server.server_port)+'/','pid':os.getpid(),'instance':args.instance})
  signal.signal(signal.SIGTERM,lambda *unused:monitor.stop.set());signal.signal(signal.SIGINT,lambda *unused:monitor.stop.set());monitor.thread.start()
  try:
   while not monitor.stop.is_set():server.handle_request()
  finally:monitor.close();server.server_close()


def loaded():
 return sys.platform=='darwin' and subprocess.run(['launchctl','print','gui/'+str(os.getuid())+'/'+LABEL],capture_output=True).returncode==0


def install_runtime():
 names=('worker_traffic.py','worker_traffic.html','worker_fleet.py','worker_snmp.py','worker_traffic_sample.py','worker_password.py','worker_askpass.py')
 files={}
 for name in names:
  source=Path(__file__).with_name(name)
  if source.is_symlink() or not source.is_file():raise RuntimeError('Missing traffic runtime source: '+name)
  files[name]=source.read_bytes()
 version=hashlib.sha256(json.dumps({name:hashlib.sha256(data).hexdigest() for name,data in files.items()},sort_keys=True).encode()).hexdigest()
 base=SUPPORT/'traffic-runtime'
 if base.is_symlink():raise RuntimeError('Symlink traffic runtime refused')
 runtime=base/version
 if runtime.is_symlink():raise RuntimeError('Symlink traffic runtime version refused')
 runtime.mkdir(parents=True,exist_ok=True,mode=0o700)
 for name,data in files.items():
  target=runtime/name
  if target.is_symlink():raise RuntimeError('Symlink traffic runtime file refused')
  if target.is_file() and target.read_bytes()==data:continue
  fd,temporary=tempfile.mkstemp(prefix='.runtime-',dir=runtime)
  try:
   with os.fdopen(fd,'wb') as out:out.write(data);out.flush();os.fsync(out.fileno())
   os.chmod(temporary,0o700 if name.endswith('.py') else 0o600);os.replace(temporary,target)
  finally:Path(temporary).unlink(missing_ok=True)
 return runtime


def install_agent(args):
 if sys.platform!='darwin':raise RuntimeError('Automatic login service is available on macOS')
 runtime=install_runtime()
 current=healthy()
 if loaded():subprocess.run(['launchctl','bootout','gui/'+str(os.getuid())+'/'+LABEL],capture_output=True,check=True)
 elif current:
  os.kill(current['pid'],signal.SIGTERM)
  for _ in range(50):
   try:os.kill(current['pid'],0)
   except ProcessLookupError:break
   time.sleep(0.1)
  else:raise RuntimeError('Previous UI process is still stopping')
 SUPPORT.mkdir(mode=0o700,parents=True,exist_ok=True);AGENT.parent.mkdir(parents=True,exist_ok=True)
 log=SUPPORT/'traffic-monitor.log';log.touch(mode=0o600,exist_ok=True);log.chmod(0o600)
 body={'Label':LABEL,'ProgramArguments':['/usr/bin/env','python3',str(runtime/'worker_traffic.py'),'serve','--profile',str(args.profile),'--port',str(args.port)],'EnvironmentVariables':{'PATH':'/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin'},'RunAtLoad':True,'KeepAlive':True,'ThrottleInterval':5,'StandardOutPath':str(log),'StandardErrorPath':str(log)}
 if AGENT.exists():
  backup=SUPPORT/('traffic-agent-before-'+str(time.time_ns())+'.plist');backup.write_bytes(AGENT.read_bytes());backup.chmod(0o600)
 fd,name=tempfile.mkstemp(prefix='.traffic-agent-',dir=AGENT.parent)
 with os.fdopen(fd,'wb') as out:plistlib.dump(body,out)
 os.chmod(name,0o600);os.replace(name,AGENT)
 domain='gui/'+str(os.getuid())
 subprocess.run(['launchctl','enable',domain+'/'+LABEL],check=True,capture_output=True)
 for attempt in range(40):
  result=subprocess.run(['launchctl','bootstrap',domain,str(AGENT)],capture_output=True)
  if result.returncode==0:return
  if loaded():
   restarted=subprocess.run(['launchctl','kickstart','-k',domain+'/'+LABEL],capture_output=True)
   if restarted.returncode==0:return
  time.sleep(0.25)
 raise RuntimeError('Traffic login service could not start; previous configuration backup was retained')

def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('action',choices=['start','serve','stop','install'],default='start',nargs='?');p.add_argument('--profile',type=Path,default=SUPPORT/'workers.json');p.add_argument('--port',type=int,default=8765);p.add_argument('--instance',default=uuid.uuid4().hex);p.add_argument('--no-browser',action='store_true');args=p.parse_args()
 if not 0<=args.port<=65515:raise ValueError('Invalid localhost port')
 if args.action=='serve':serve(args);return
 current=healthy()
 if args.action=='stop':
  if loaded():subprocess.run(['launchctl','bootout','gui/'+str(os.getuid())+'/'+LABEL],capture_output=True,check=True)
  elif current:os.kill(current['pid'],signal.SIGTERM);print('Traffic monitor stopped; workers unchanged.')
  return
 profile(args.profile)
 from worker_snmp import client_config,binary
 client_config();binary()
 if args.action=='install':install_agent(args);current=None
 if not current and sys.platform=='darwin' and AGENT.exists():
  if not loaded():subprocess.run(['launchctl','bootstrap','gui/'+str(os.getuid()),str(AGENT)],check=True,capture_output=True)
  for _ in range(100):
   current=healthy()
   if current:break
   time.sleep(0.1)
 if not current:
  SUPPORT.mkdir(mode=0o700,parents=True,exist_ok=True)
  with (SUPPORT/'traffic-monitor.log').open('ab') as log:
   os.chmod(log.name,0o600)
   subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'serve','--profile',str(args.profile),'--port',str(args.port),'--instance',args.instance],stdin=subprocess.DEVNULL,stdout=log,stderr=log,start_new_session=True)
  for _ in range(100):
   current=healthy()
   if current:break
   time.sleep(0.1)
 if not current:raise RuntimeError('Traffic UI did not start; see private traffic-monitor.log')
 print(current['url'])
 if not args.no_browser:webbrowser.open(current['url'])

if __name__=='__main__':
 try:main()
 except (OSError,ValueError,RuntimeError) as error:raise SystemExit('CNC Traffic: '+str(error))
