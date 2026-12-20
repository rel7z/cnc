#!/usr/bin/env python3
"""Provision direct-SSH workers; no CNC controller, scanners or worker daemons."""
import argparse,concurrent.futures,fcntl,json,os,shlex,subprocess,time,urllib.error,urllib.parse,urllib.request
from pathlib import Path
from uuid import uuid4
from worker_fleet import SUPPORT,private_json,export_termius,options,environment

class DigitalOcean:
 def __init__(self,token_file):self.token=Path(token_file).read_text().strip()
 def request(self,path,body=None):
  request=urllib.request.Request('https://api.digitalocean.com/v2'+path,data=json.dumps(body).encode() if body is not None else None,headers={'Authorization':'Bearer '+self.token,'Content-Type':'application/json','Accept':'application/json'})
  try:
   with urllib.request.urlopen(request,timeout=30) as response:return json.load(response)
  except urllib.error.HTTPError as error:
   try:message=json.loads(error.read(4096)).get('message','')
   except (ValueError,AttributeError):message='Provider request failed'
   raise RuntimeError('DigitalOcean HTTP '+str(error.code)+': '+message[:500]) from None


def install_profile(state,key):
 root=SUPPORT/'fleets'/state['id'];root.mkdir(parents=True,exist_ok=True,mode=0o700)
 config=root/'ssh_config';known=root/'known_hosts';known.touch(mode=0o600,exist_ok=True)
 lines=['Host cnc-worker-*','  User root','  IdentityFile '+json.dumps(str(key)),'  IdentitiesOnly yes','  UserKnownHostsFile '+json.dumps(str(known)),'  StrictHostKeyChecking yes','  ConnectTimeout 8']
 workers=[]
 for index,node in enumerate(sorted(state['nodes'],key=lambda n:n['name']),1):
  ips=[n['ip_address'] for n in node.get('networks',{}).get('v4',[]) if n['type']=='public']
  if not ips:raise RuntimeError('A worker has no public IP yet')
  alias='cnc-worker-'+str(index).zfill(2);lines+=['Host '+alias,'  HostName '+ips[0]]
  workers.append({'alias':alias,'address':ips[0],'username':'root','port':22,'identity_file':str(key),'droplet_id':node['id']})
 fd=os.open(config,os.O_CREAT|os.O_TRUNC|os.O_WRONLY,0o600)
 with os.fdopen(fd,'w') as stream:stream.write('\n'.join(lines)+'\n')
 profile={'ssh_config':str(config),'workers':workers,'fleet_id':state['id']}
 previous=SUPPORT/'workers.json'
 backup=SUPPORT/('workers-before-'+state['id']+'.json')
 if previous.is_file():
  old=json.loads(previous.read_text())
  if not backup.exists():private_json(backup,old)
  if old.get('fleet_id')==state['id'] and {w.get('droplet_id') for w in old.get('workers',[])}=={w['droplet_id'] for w in workers} and old.get('password_file'):
   profile.update(password_file=old['password_file'],auth_mode='password')
 private_json(previous,profile)
 ssh=Path.home()/'.ssh';ssh.mkdir(mode=0o700,exist_ok=True);personal=ssh/'config'
 if personal.is_symlink():raise RuntimeError('Worker profile ready; add its Include to your symlink-managed SSH config manually')
 text=personal.read_text() if personal.exists() else '';include='Include '+json.dumps(str(config))
 if include not in text:
  if personal.exists():private_json(root/'previous-ssh-config.json',{'text':text})
  fd=os.open(personal,os.O_WRONLY|os.O_CREAT|os.O_TRUNC,0o600)
  with os.fdopen(fd,'w') as stream:stream.write(include+'\n'+text)
 export_termius(profile,Path.home()/'Downloads/CNC Workers')
 return profile


def provision(api,state_path,key,count=10,region='sgp1',size='s-4vcpu-8gb',password_login=True,monitoring=True):
 if password_login:
  from worker_password import ensure_password
  password_file=ensure_password()
 if monitoring:
  from worker_snmp import ensure_client
  ensure_client()
 state_path=Path(state_path);state_path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
 with state_path.with_suffix('.lock').open('a') as lock:
  fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
  if state_path.exists():state=json.loads(state_path.read_text())
  else:
   account=api.request('/account')['account'];existing=api.request('/droplets?per_page=200')['droplets']
   if account['status']!='active':raise RuntimeError('DigitalOcean account is not active')
   if len(existing)+count>account['droplet_limit']:raise RuntimeError('Insufficient droplet quota; existing nodes will not be removed')
   plan=next(s for s in api.request('/sizes?per_page=200')['sizes'] if s['slug']==size)
   if not plan['available'] or region not in plan['regions'] or plan['price_monthly']>48:raise RuntimeError('Requested plan is unavailable or exceeds the quoted $48/node ceiling')
   public=Path(str(key)+'.pub').read_text().strip();parts=public.split()[:2]
   keys=api.request('/account/keys?per_page=200')['ssh_keys'];record=next((k for k in keys if k['public_key'].split()[:2]==parts),None)
   if not record:record=api.request('/account/keys',{'name':'CNC Workers direct SSH','public_key':public})['ssh_key']
   ident=uuid4().hex[:12];tag='cnc-workers-'+ident
   state={'id':ident,'tag':tag,'count':count,'region':region,'size':size,'ssh_key_id':record['id'],'created_at':time.time(),'names':['cnc-worker-'+str(i).zfill(2)+'-'+ident[:6] for i in range(1,count+1)],'submitted':False,'nodes':[]}
   private_json(state_path,state)
  matches=api.request('/droplets?tag_name='+urllib.parse.quote(state['tag'])+'&per_page=200')['droplets']
  if not matches and not state['submitted']:
   # Persist intent first. A lost POST response must be reconciled through the
   # unique fleet tag; it must never create a second charged fleet.
   state['submitted']=True;private_json(state_path,state)
   payload={'names':state['names'],'region':state['region'],'size':state['size'],'image':'ubuntu-24-04-x64','ssh_keys':[state['ssh_key_id']],'backups':False,'ipv6':False,'tags':[state['tag'],'cnc-worker'],'user_data':'#cloud-config\npackage_update: false\nssh_pwauth: false\ndisable_root: false\n'}
   result=api.request('/droplets',payload);state['nodes']=result.get('droplets',[]);private_json(state_path,state)
  deadline=time.monotonic()+300
  while True:
   matches=api.request('/droplets?tag_name='+urllib.parse.quote(state['tag'])+'&per_page=200')['droplets']
   state['nodes']=matches;private_json(state_path,state)
   if len(matches)==state['count'] and all(n['status']=='active' and any(x['type']=='public' for x in n['networks']['v4']) for n in matches):break
   if time.monotonic()>deadline:raise RuntimeError('Fleet is still provisioning or its creation response is uncertain. Resume the same state file; no duplicate fleet was created.')
   print('Provisioning: '+str(sum(n['status']=='active' for n in matches))+'/'+str(state['count']),flush=True);time.sleep(5)
  profile=install_profile(state,key)
  def verify(worker):
   access=profile if profile.get('password_file') else dict(profile,auth_mode='bootstrap')
   ssh_options=[v.replace('StrictHostKeyChecking=yes','StrictHostKeyChecking=accept-new') for v in options(access)]
   command=['ssh',*ssh_options,worker['alias'],"cloud-init status --wait >/dev/null 2>&1; python3 -c 'import os;assert os.geteuid()==0;print(\"ready\")'"]
   until=time.monotonic()+180
   while True:
    try:
     result=subprocess.run(command,capture_output=True,text=True,timeout=60,env=environment(access))
     if result.returncode==0:return worker['alias'],'ready'
     reason=result.stderr.strip()[-400:]
    except subprocess.TimeoutExpired:reason='SSH/bootstrap timed out'
    if time.monotonic()>=until:return worker['alias'],reason
    time.sleep(5)
  with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:ready=dict(pool.map(verify,profile['workers']))
  state['ssh']=ready;private_json(state_path,state)
  for name,status in ready.items():print(name+': '+status,flush=True)
  if any(s!='ready' for s in ready.values()):raise RuntimeError('Some workers still need SSH/bootstrap recovery; their IDs and inputs are preserved')
  if password_login:
   from worker_password import apply_fleet
   apply_fleet(profile,password_file)
   profile=dict(profile,password_file=str(password_file),auth_mode='password')
  if monitoring:
   from worker_snmp import install_fleet
   install_fleet(profile)
  return state


def main():
 parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--state',type=Path,default=SUPPORT/'digitalocean-current-fleet.json');parser.add_argument('--token-file',type=Path,default=SUPPORT/'digitalocean-token');parser.add_argument('--key',type=Path,default=Path.home()/'Library/Application Support/CNC Manager/ssh/id_ed25519');parser.add_argument('--count',type=int,default=10);args=parser.parse_args()
 if not 1<=args.count<=10:raise ValueError('Worker count must be 1..10')
 state=provision(DigitalOcean(args.token_file),args.state,args.key,args.count)
 from worker_drive import restore_if_enabled
 from worker_fleet import profile as load_profile
 restore_if_enabled(load_profile(SUPPORT/'workers.json'))
 print(json.dumps({'fleet':state['id'],'workers':len(state['nodes']),'monthly_usd':48*len(state['nodes'])}))

if __name__=='__main__':main()
