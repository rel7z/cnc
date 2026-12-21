"""Isolated systemd/Drive checks; never opens configured production sources."""
import configparser
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def main():
    payload=json.load(sys.stdin)
    parser=configparser.ConfigParser(interpolation=None);parser.optionxform=str;parser.read_string(payload['unit'])
    properties=dict(parser['Service']);properties.pop('ExecStart');properties['RuntimeMaxSec']='90'
    stamp=str(time.time_ns());base='cnc-drive-check-'+stamp
    names=[base+'-cloud',base+'-restart',base+'-drain']
    def command(args, timeout=120):
        return subprocess.run(args,capture_output=True,text=True,check=True,timeout=timeout)
    def start(name, args, wait=False, restart='no'):
        values=dict(properties,Restart=restart)
        args=['systemd-run','--unit='+name,'--collect',*(['--wait','--pipe'] if wait else []),*['--property='+k+'='+v for k,v in values.items()],'--',*args]
        return command(args)
    def wait_for(predicate, timeout=15):
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            if predicate():return
            time.sleep(0.1)
        raise RuntimeError('Isolated service check timed out')
    # An independent timer bounds cleanup even if the diagnostic SSH dies.
    command(['systemd-run','--unit='+base+'-cleanup','--on-active=180','--','/usr/bin/systemctl','stop',*names])
    with tempfile.TemporaryDirectory(prefix='service-check-',dir='/var/lib/cnc-drive') as temporary:
        root=Path(temporary)
        try:
            source=root/'dummy-source';source.mkdir();dummy=source/'CNC-PROTECTION-DUMMY.txt'
            dummy.write_text(payload['content']);os.utime(dummy,(time.time()-10,)*2)
            saved=json.loads(Path('/etc/cnc-drive/worker.json').read_text())
            config={k:saved[k] for k in ('rclone','rclone_config','destination','drive_folder_id') if k in saved}
            destination=payload['worker_alias']+'/_cnc_protection_checks/'+stamp
            config.update(remote_path=destination,state_root=str(root/'state'),sources=[{'directory':str(source),'include':[dummy.name]}])
            config_path=root/'dummy.json';config_path.write_text(json.dumps(config))
            cloud=root/'cloud.py'
            cloud.write_text('''import hashlib,importlib.util,json,subprocess,sys
from pathlib import Path
p=json.loads(sys.argv[1]);root=Path(p['root'])
outside=Path('/etc/cnc-protection-denied-'+p['stamp'])
try:outside.write_text('dummy')
except OSError:pass
else:
 outside.unlink();raise RuntimeError('Filesystem write protection missing')
spec=importlib.util.spec_from_file_location('agent','/opt/cnc-drive/worker_drive_agent.py');agent=importlib.util.module_from_spec(spec);spec.loader.exec_module(agent)
c=json.loads((root/'dummy.json').read_text())
def run(args,**kwargs):
 for flag in ('--retries','--low-level-retries'):args[args.index(flag)+1]='1'
 args[args.index('--timeout')+1]='20s';kwargs['timeout']=30
 return subprocess.run(args,**kwargs)
result=agent.cycle(c,run)
assert result['status']=='connected' and len(result['files'])==1 and result['files'][0]['status']=='verified',result['status']
args=[c.get('rclone','/usr/bin/rclone'),'--config',c['rclone_config'],'cat','cnc:'+c['remote_path']+'/CNC-PROTECTION-DUMMY.txt','--retries','1','--low-level-retries','1','--timeout','20s','--log-level','ERROR']
if c.get('drive_folder_id'):args+=['--drive-root-folder-id',c['drive_folder_id']]
r=subprocess.run(args,capture_output=True,timeout=30)
assert r.returncode==0 and hashlib.sha256(r.stdout).hexdigest()==p['sha256']
(root/'cloud-passed').touch()
''')
            start(names[0],['/usr/bin/python3',str(cloud),json.dumps({'root':str(root),'stamp':stamp,'sha256':payload['sha256']})],wait=True)
            assert (root/'cloud-passed').is_file()
            # Test automatic recovery on an isolated process, not the real service.
            crash=root/'crash.py'
            crash.write_text('import sys,time\nfrom pathlib import Path\np=Path('+repr(str(root/'counter'))+')\nn=int(p.read_text()) if p.exists() else 0\np.write_text(str(n+1))\nif n==0:sys.exit(7)\nPath('+repr(str(root/'restarted'))+').touch()\ntime.sleep(60)\n')
            start(names[1],['/usr/bin/python3',str(crash)],restart='always')
            wait_for((root/'restarted').exists)
            restarts=int(command(['systemctl','show',names[1],'--property=NRestarts','--value']).stdout.strip());assert restarts>=1
            command(['systemctl','stop',names[1]])
            # Test SIGTERM draining with a fake transfer inside the real sandbox.
            fake=root/'fake-rclone'
            fake.write_text('#!/usr/bin/python3\nimport time\nfrom pathlib import Path\nPath('+repr(str(root/'transfer-started'))+').touch()\ntime.sleep(2)\nPath('+repr(str(root/'transfer-finished'))+').touch()\n')
            fake.chmod(0o700);drain=dict(config,rclone=str(fake),state_root=str(root/'drain-state'))
            drain_path=root/'drain.json';drain_path.write_text(json.dumps(drain))
            start(names[2],['/usr/bin/python3','/opt/cnc-drive/worker_drive_agent.py','--config',str(drain_path)])
            wait_for((root/'transfer-started').exists)
            command(['systemctl','stop',names[2]])
            assert (root/'transfer-finished').is_file() and dummy.read_text()==payload['content']
            assert not list((root/'drain-state').glob('upload-*'))
            print(json.dumps({'service_verified':True,'sha256':payload['sha256'],'filesystem_readonly':True,'restart_count':restarts,'drain_verified':True,'cloud_dummy_verified':True,'dummy_destination':destination+'/'+dummy.name}))
        finally:
            subprocess.run(['systemctl','stop',*names,base+'-cleanup.timer',base+'-cleanup.service'],capture_output=True,timeout=30)


if __name__=='__main__':main()
