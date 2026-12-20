#!/usr/bin/env python3
"""One-time Google authorization and automatic rclone provisioning for workers."""
import argparse, concurrent.futures, configparser, fcntl, hashlib, http.server, io, json, os, secrets, shlex, shutil, subprocess, threading, time, urllib.parse, urllib.request, urllib.error, webbrowser
from pathlib import Path
from worker_fleet import SUPPORT, private_json, profile, remote, options, environment

PROFILE=Path.home()/'Library/Application Support/CNC Manager/drive-oauth-profile.json'
SETTINGS=SUPPORT/'drive.json'
WATCH_SETTINGS=SUPPORT/'drive-watch.json'
CALLBACK='http://localhost:8080/api/config/gdrive/callback'
UNIT='''[Unit]
Description=CNC worker independent Google Drive uploader
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0
[Service]
Type=simple
ExecStart=/usr/bin/python3 /opt/cnc-drive/worker_drive_agent.py
Restart=always
RestartSec=5
UMask=0077
Nice=10
IOSchedulingClass=idle
MemoryMax=256M
OOMPolicy=kill
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/etc/cnc-drive /var/lib/cnc-drive
[Install]
WantedBy=multi-user.target
'''


def google_request(url, data=None):
    try:
        with urllib.request.urlopen(urllib.request.Request(url,data=data),timeout=30) as response:return json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError('Google authorization failed (HTTP '+str(error.code)+'); reconnect Google Drive') from None


def refresh(saved):
    token=saved.get('oauth_token',{})
    if not token.get('refresh_token'):raise RuntimeError('Google login required')
    data=urllib.parse.urlencode(dict(client_id=saved['client_id'],client_secret=saved['client_secret'],refresh_token=token['refresh_token'],grant_type='refresh_token')).encode()
    fresh=google_request('https://oauth2.googleapis.com/token',data)
    return dict(token,**fresh,expiry=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(time.time()+fresh.get('expires_in',3600))))


def rclone_config(saved,token):
    # Rclone obscuring is its standard config representation, not encryption.
    # Send the secret on stdin, never argv or logs.
    result=subprocess.run(['rclone','obscure','-'],input=saved['client_secret'],capture_output=True,text=True,check=True)
    cfg=configparser.ConfigParser(interpolation=None)
    cfg['cnc']={'type':'drive','client_id':saved['client_id'],'client_secret':result.stdout.strip(),'scope':'drive','token':json.dumps(token)}
    if saved.get('parent_folder_id'):cfg['cnc']['root_folder_id']=saved['parent_folder_id']
    out=io.StringIO();cfg.write(out);return out.getvalue()


def prepare_folder(saved,inventory,token):
    """Create the shared parent once, then pin its ID for every worker."""
    def api(path,payload=None):
        headers={'Authorization':'Bearer '+token['access_token']}
        if payload is not None:headers['Content-Type']='application/json'
        request=urllib.request.Request('https://www.googleapis.com/drive/v3/'+path,data=json.dumps(payload).encode() if payload is not None else None,headers=headers)
        with urllib.request.urlopen(request,timeout=30) as response:return json.load(response)
    def folder(parent,name):
        query="trashed=false and mimeType='application/vnd.google-apps.folder' and name='"+name.replace("'","\\'")+"' and '"+parent+"' in parents"
        rows=api('files?'+urllib.parse.urlencode({'q':query,'fields':'files(id,createdTime)','pageSize':1000}))['files']
        if rows:return min(rows,key=lambda row:(row.get('createdTime',''),row['id']))['id']
        return api('files',{'name':name,'mimeType':'application/vnd.google-apps.folder','parents':[parent]})['id']
    SUPPORT.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (SUPPORT/'drive-folders.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        base=folder(saved.get('parent_folder_id') or 'root','CNC Workers')
        ident=folder(base,inventory.get('fleet_id','workers'))
        private_json(SUPPORT/'drive-root.json',{'folder_id':ident,'base_id':base,'url':'https://drive.google.com/drive/folders/'+ident})
        return ident


def worker_settings(inventory,worker,folder_id=None):
    fleet=inventory.get('fleet_id','workers')
    settings={'rclone':'/usr/bin/rclone','rclone_config':'/etc/cnc-drive/rclone.conf','state_root':'/var/lib/cnc-drive','destination':'CNC Workers/'+fleet+'/'+worker['alias'],'sources':[{'directory':'/root','include':['wordpress.txt']},{'directory':'/root/outputs','include':['*.txt'],'prefix':'outputs'}]}
    if WATCH_SETTINGS.exists():
        from worker_drive_watch import load
        settings.update(load(WATCH_SETTINGS))
    aliases=sorted(w['alias'] for w in inventory['workers']) if inventory.get('workers') else [worker['alias']]
    settings.update(worker_alias=worker['alias'],workers=aliases)
    if 'combine' in settings:
        if not settings['combine']['publisher']:settings['combine']['publisher']=aliases[0]
        if settings['combine']['publisher'] not in aliases:raise ValueError('Combine publisher is not in this worker fleet')
        if settings['combine']['folder'].split('/')[0] in aliases:raise ValueError('Combined folder must be separate from worker upload folders')
    if folder_id:settings.update(drive_folder_id=folder_id,remote_path=worker['alias'])
    return settings


INSTALL='''import json,sys,os,subprocess,time,shutil,tempfile
from pathlib import Path
p=json.load(sys.stdin)
if not shutil.which('rclone'):
 subprocess.run(['apt-get','-o','Acquire::Retries=3','update','-qq'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
 subprocess.run(['apt-get','-o','DPkg::Lock::Timeout=120','install','-y','-qq','rclone'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
for directory in ['/etc/cnc-drive','/var/lib/cnc-drive','/opt/cnc-drive','/root/outputs']:
 q=Path(directory)
 if q.is_symlink():raise RuntimeError('Symlink installation refused')
 q.mkdir(parents=True,exist_ok=True,mode=0o700)
backup=Path('/etc/cnc-drive/backups')/str(time.time_ns())
for path,content,mode in [('/opt/cnc-drive/worker_drive_agent.py',p['agent'],0o700),('/opt/cnc-drive/worker_drive_combine.py',p['combiner'],0o700),('/etc/systemd/system/cnc-drive.service',p['unit'],0o644),('/etc/cnc-drive/worker.json',json.dumps(p['settings']),0o600)]+([('/etc/cnc-drive/rclone.conf',p['credentials'],0o600)] if p.get('credentials') else []):
 q=Path(path)
 if q.is_symlink():raise RuntimeError('Symlink configuration refused')
 if q.exists():
  if path.endswith('worker.json'):
   old=json.loads(q.read_text())
   if old.get('destination')==p['settings']['destination']:
    for key in ['drive_folder_id','remote_path','worker_alias','workers']:
     if key in p['settings']:old[key]=p['settings'][key]
   if p.get('update_watch'):
    for key in ['sources','combine']:
     if key in p['settings']:old[key]=p['settings'][key]
   content=json.dumps(old)
   if q.read_text()==content:continue
  if q.read_text()==content:continue
  backup.mkdir(parents=True,exist_ok=True,mode=0o700);shutil.copy2(q,backup/q.name)
 fd,name=tempfile.mkstemp(prefix='.install-',dir=q.parent)
 with os.fdopen(fd,'w') as out:out.write(content);out.flush();os.fsync(out.fileno())
 os.chmod(name,mode);os.replace(name,q)
subprocess.run(['systemctl','daemon-reload'],check=True)
subprocess.run(['systemctl','enable','cnc-drive.service'],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
subprocess.run(['systemctl','restart','cnc-drive.service'],check=True)
print(json.dumps({'installed':True,'credentials':bool(p.get('credentials')),'service':subprocess.check_output(['systemctl','is-active','cnc-drive.service'],text=True).strip()}))
'''


def deploy(inventory, credentials=None, folder_id=None, update_watch=False):
    agent=Path(__file__).with_name('worker_drive_agent.py').read_text()
    combiner=Path(__file__).with_name('worker_drive_combine.py').read_text()
    def install(worker):
        payload={'agent':agent,'combiner':combiner,'unit':UNIT,'settings':worker_settings(inventory,worker,folder_id),'credentials':credentials,'update_watch':update_watch}
        command=['ssh',*options(inventory),worker['alias'],'python3 -c '+shlex.quote(INSTALL)]
        try:
            result=subprocess.run(command,input=json.dumps(payload),capture_output=True,text=True,timeout=600,env=environment(inventory))
            if result.returncode:return worker['alias'],{'installed':False,'error':'Worker installation failed (exit '+str(result.returncode)+'); retry setup or check SSH and apt connectivity'}
            return worker['alias'],json.loads(result.stdout)
        except (subprocess.TimeoutExpired,ValueError):return worker['alias'],{'installed':False,'error':'Installation incomplete; retry setup'}
    results={}
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        futures=[pool.submit(install,w) for w in inventory['workers']]
        for future in concurrent.futures.as_completed(futures):
            name,result=future.result();results[name]=result;print(name+': '+('service active'+('; Drive configured' if result.get('credentials') else '; waiting for Google login') if result.get('installed') else result['error']),flush=True)
    private_json(SUPPORT/'drive-deployment.json',results)
    if not all(r.get('installed') for r in results.values()):raise RuntimeError('Some Drive services could not be installed; retry setup')
    return results


def restore_if_enabled(inventory, update_watch=False):
    if not SETTINGS.exists():return False
    settings=json.loads(SETTINGS.read_text())
    if not settings.get('enabled'):return False
    saved=json.loads(Path(settings['profile']).read_text())
    folder_id=None
    try:
        token=refresh(saved);folder_id=prepare_folder(saved,inventory,token);credentials=rclone_config(saved,token)
    except RuntimeError:credentials=None
    deploy(inventory,credentials,folder_id,update_watch=update_watch)
    if not credentials:raise RuntimeError('Worker Drive service installed; Google consent required before deployment is Drive-ready')
    return True


def authorize(profile_path,inventory):
    saved=json.loads(Path(profile_path).read_text());state=secrets.token_urlsafe(32)
    event=threading.Event();outcome={}
    params={'client_id':saved['client_id'],'redirect_uri':CALLBACK,'response_type':'code','scope':'https://www.googleapis.com/auth/drive','access_type':'offline','prompt':'consent','state':state}
    if saved.get('preferred_account'):params['login_hint']=saved['preferred_account']
    auth_url='https://accounts.google.com/o/oauth2/v2/auth?'+urllib.parse.urlencode(params)
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_GET(self):
            parsed=urllib.parse.urlsplit(self.path);q=urllib.parse.parse_qs(parsed.query)
            if self.headers.get('Host')=='localhost:8080' and parsed.path=='/drive-connect' and not event.is_set():
                self.send_response(302);self.send_header('Location',auth_url);self.send_header('Cache-Control','no-store');self.send_header('Referrer-Policy','no-referrer');self.send_header('Content-Length','0');self.end_headers();return
            if len(self.path)>16384 or event.is_set() or self.headers.get('Host')!='localhost:8080' or parsed.path!='/api/config/gdrive/callback' or not secrets.compare_digest(q.get('state',[''])[0],state):
                self.send_error(400,'Start a fresh CNC Workers Google connection');return
            try:
                if q.get('error') or not q.get('code'):raise RuntimeError('Google authorization was declined')
                body=urllib.parse.urlencode(dict(code=q['code'][0],client_id=saved['client_id'],client_secret=saved['client_secret'],redirect_uri=CALLBACK,grant_type='authorization_code')).encode()
                token=google_request('https://oauth2.googleapis.com/token',body)
                if not token.get('refresh_token'):raise RuntimeError('Google did not return a renewable session')
                token['expiry']=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime(time.time()+token.get('expires_in',3600)))
                request=urllib.request.Request('https://www.googleapis.com/drive/v3/about?fields=user(emailAddress)',headers={'Authorization':'Bearer '+token['access_token']})
                with urllib.request.urlopen(request,timeout=30) as response:email=json.load(response)['user']['emailAddress']
                if saved.get('preferred_account') and email.lower()!=saved['preferred_account'].lower():raise RuntimeError('Choose the saved CNC Google account')
                saved['oauth_token']=token;saved['enabled']=True
                private_json(profile_path,saved);outcome['token']=token
                message='Google Drive connected. CNC Workers is installing the session on your workers.';code=200
            except Exception as error:
                message=str(error) if isinstance(error,RuntimeError) else 'Google connection failed; please retry';outcome['error']=message;code=400
            data=message.encode();self.send_response(code);self.send_header('Content-Type','text/plain; charset=utf-8');self.send_header('Cache-Control','no-store');self.send_header('Referrer-Policy','no-referrer');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);event.set()
    try:server=http.server.ThreadingHTTPServer(('127.0.0.1',8080),Handler)
    except OSError:
        if os.uname().sysname=='Darwin':
            # Reclaim only CNC Manager's obsolete local callback, never an
            # unknown listener or a cloud service. It can be started again.
            subprocess.run(['launchctl','bootout','gui/'+str(os.getuid())+'/com.cnc.dashboard-manager'],capture_output=True)
        for attempt in range(20):
            try:server=http.server.ThreadingHTTPServer(('127.0.0.1',8080),Handler);break
            except OSError:
                if attempt==19:raise RuntimeError('Local port 8080 is occupied; no unrelated listener was stopped') from None
                time.sleep(0.25)
    server.daemon_threads=True
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    # Private handoff file; never print the authorization URL/state or code.
    private_json(SUPPORT/'drive-connect.json',{'url':auth_url,'created_at':time.time()})
    webbrowser.open('http://localhost:8080/drive-connect')
    print('Google connection ready. Complete consent in the browser; waiting up to 15 minutes.',flush=True)
    try:
        if not event.wait(900):raise RuntimeError('Google login timed out; reconnect when ready')
    finally:server.shutdown();server.server_close();(SUPPORT/'drive-connect.json').unlink(missing_ok=True)
    if outcome.get('error'):raise RuntimeError(outcome['error'])
    folder_id=prepare_folder(saved,inventory,outcome['token'])
    deploy(inventory,rclone_config(saved,outcome['token']),folder_id)
    print('Drive credentials installed on every worker.',flush=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('action',choices=['setup','connect','status','configure']);parser.add_argument('--watch-file',type=Path);parser.add_argument('--apply',action='store_true');parser.add_argument('--profile',type=Path,default=SUPPORT/'workers.json');parser.add_argument('--google-profile',type=Path,default=PROFILE);args=parser.parse_args();inventory=profile(args.profile)
    if args.action=='configure':
        if not args.watch_file:raise ValueError('Choose a JSON watch file with --watch-file')
        from worker_drive_watch import load
        watch=load(args.watch_file)
        aliases=sorted(w['alias'] for w in inventory['workers'])
        if watch['combine']['publisher'] and watch['combine']['publisher'] not in aliases:raise ValueError('Combine publisher is not in this worker fleet')
        if watch['combine']['folder'].split('/')[0] in aliases:raise ValueError('Combined folder must be separate from worker upload folders')
        print(json.dumps(watch,indent=2))
        if not args.apply:
            print('Validated only. No local defaults or live workers changed. Add --apply to install later.');return
        private_json(WATCH_SETTINGS,watch)
        if not restore_if_enabled(inventory,update_watch=True):raise RuntimeError('Connect Google Drive before applying watch settings')
        return
    if args.action=='status':
        for worker in inventory['workers']:
            try:print(worker['alias']+': '+remote(inventory,worker,"cat /var/lib/cnc-drive/status.json"))
            except RuntimeError:print(worker['alias']+': service status unavailable')
        return
    private_json(SETTINGS,{'enabled':True,'profile':str(args.google_profile)})
    if args.action=='connect':authorize(args.google_profile,inventory)
    else:restore_if_enabled(inventory)

if __name__=='__main__':
    try:main()
    except (RuntimeError,ValueError,OSError) as error:raise SystemExit('CNC Drive: '+str(error))
