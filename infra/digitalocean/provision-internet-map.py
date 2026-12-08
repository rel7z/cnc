#!/usr/bin/env python3
"""Create or reconcile one owner-requested standalone Internet Map server."""
import argparse,json,os,subprocess,time,urllib.request,urllib.error
from pathlib import Path

def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--state',type=Path,required=True);p.add_argument('--apply',action='store_true');a=p.parse_args()
 a.state.mkdir(parents=True,exist_ok=True,mode=0o700);a.state.chmod(0o700)
 def api(path,body=None):
  req=urllib.request.Request('https://api.digitalocean.com/v2/'+path,data=json.dumps(body).encode() if body is not None else None,headers={'Authorization':'Bearer '+(a.state/'token').read_text().strip(),'Content-Type':'application/json'})
  try:
   with urllib.request.urlopen(req,timeout=30) as r:return json.load(r)
  except urllib.error.HTTPError as e:raise RuntimeError('DigitalOcean HTTP '+str(e.code)) from None
 name='internet-map-20261208';droplets=api('droplets?per_page=200')['droplets'];found=[d for d in droplets if d['name']==name]
 if len(found)>1:raise RuntimeError('Duplicate deployment names; reconcile before continuing')
 size=next(s for s in api('sizes?per_page=200')['sizes'] if s['slug']=='s-4vcpu-8gb' and s['available'] and 'sgp1' in s['regions'])
 if size['price_monthly']>48:raise RuntimeError('Price exceeds approved 8 GB baseline')
 print(json.dumps({'server':name,'existing':bool(found),'monthly_usd':size['price_monthly'],'apply':a.apply}),flush=True)
 if not a.apply:return
 key=Path.home()/'Library/Application Support/CNC Manager/ssh/id_ed25519'
 if not key.is_file():raise RuntimeError('Existing owner SSH key missing')
 public=subprocess.check_output(['ssh-keygen','-y','-f',str(key)],text=True).strip()
 keys=api('account/keys?per_page=200')['ssh_keys'];saved=next((k for k in keys if k['public_key'].split()[:2]==public.split()[:2]),None)
 if not saved:saved=api('account/keys',{'name':'internet-map-admin-20261208','public_key':public})['ssh_key']
 if found:
  d=found[0]
  if name not in d.get('tags',[]) or d.get('size_slug')!=size['slug'] or d.get('region',{}).get('slug')!='sgp1':raise RuntimeError('Existing server does not match this deployment; unchanged')
 else:
  if len(droplets)>=api('account')['account']['droplet_limit']:raise RuntimeError('Droplet quota full')
  cloud={'ssh_pwauth':False,'disable_root':False,'ssh_authorized_keys':[public],'package_update':True,'packages':['python3','curl','ca-certificates','xz-utils'],'timezone':'Asia/Jakarta'}
  d=api('droplets',{'name':name,'region':'sgp1','size':size['slug'],'image':'ubuntu-24-04-x64','ssh_keys':[saved['id']],'monitoring':True,'backups':False,'ipv6':False,'tags':['internet-map-20261208'],'user_data':'#cloud-config\n'+json.dumps(cloud)})['droplet']
  (a.state/'droplet-id').write_text(str(d['id']));(a.state/'droplet-id').chmod(0o600)
 for n in range(50):
  d=api('droplets/'+str(d['id']))['droplet'];ips={x['type']:x['ip_address'] for x in d['networks']['v4']}
  if d['status']=='active' and ips.get('public'):break
  time.sleep(3)
 else:raise RuntimeError('Droplet pending; rerun to reconcile existing server')
 state={'id':d['id'],'name':name,'public_ip':ips['public'],'private_ip':ips.get('private'),'size':d['size_slug'],'monthly_usd':size['price_monthly']}
 (a.state/'state.json').write_text(json.dumps(state,indent=2));(a.state/'state.json').chmod(0o600)
 cfg='Host internet-map-controller\n HostName '+ips['public']+'\n User root\n IdentityFile "'+str(key)+'"\n IdentitiesOnly yes\n BatchMode yes\n ConnectTimeout 8\n StrictHostKeyChecking accept-new\n UserKnownHostsFile "'+str(a.state/'known_hosts')+'"\n'
 (a.state/'ssh_config').write_text(cfg);(a.state/'ssh_config').chmod(0o600)
 print(json.dumps(state),flush=True)
if __name__=='__main__':main()
