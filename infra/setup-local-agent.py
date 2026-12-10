"""Idempotently register a local Go agent on a standalone Internet Map server."""
import json,os,shutil,subprocess,urllib.request,time
from pathlib import Path
root=Path('/opt/internet-map');config=Path('/etc/internet-map')
values=dict(line.split('=',1) for line in (config/'control.env').read_text().splitlines() if '=' in line)
path=config/'get-agent.env'
if not path.exists():
 request=urllib.request.Request('http://127.0.0.1:3510/api/v2/workers',data=json.dumps({'name':'get-internet-map-local'}).encode(),headers={'Authorization':'Bearer '+values['INTERNET_MAP_V2_KEY'].strip('"'),'Content-Type':'application/json'})
 for attempt in range(20):
  try:
   with urllib.request.urlopen(request,timeout=5) as response:token=json.load(response)['token']
   break
  except OSError:
   if attempt==19:raise
   time.sleep(1)
 fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
 with os.fdopen(fd,'w') as output:output.write('GET_CONTROLLER_URL=http://127.0.0.1:3510\nGET_WORKER_TOKEN='+token+'\n')
campaign=config/'control.env'
text=campaign.read_text()
if 'GET_CAMPAIGN_WORKER=' not in text:
 with campaign.open('a') as output:output.write('GET_CAMPAIGN_WORKER=get-internet-map-local\nGET_CAMPAIGN_MIN_WORKERS=1\n')
shutil.copy2(root/'infra/internet-map-get-agent.service','/etc/systemd/system/internet-map-get-agent.service')
subprocess.run(['systemctl','daemon-reload'],check=True)
subprocess.run(['systemctl','enable','--now','internet-map-get-agent'],check=True)
print(json.dumps({'local_agent':'get-internet-map-local','configured':True}))
