"""Progress-based systemd watchdog and private, restart-persistent stage status."""
import json
import os
from pathlib import Path
import socket
import time
import threading
import tempfile

ROOT=Path(os.environ.get('GET_SERVICE_HEALTH_ROOT','/var/lib/internet-map/service-health'))

# Database outages, deadlocks and cancellations are infrastructure failures,
# never evidence that an inbox event is malformed.
def infrastructure_error(error):
    import psycopg
    return isinstance(error,(psycopg.OperationalError,psycopg.InterfaceError)) or getattr(error,'sqlstate',None) in ('57014','55P03','40001','40P01')


def notify(message):
    address=os.environ.get('NOTIFY_SOCKET')
    if not address:return
    if address.startswith('@'):address='\0'+address[1:]
    with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as channel:
        channel.settimeout(1)
        channel.connect(address);channel.sendall(message.encode())


class Health:
    def __init__(self,name,root=None):
        self.name=name;self.root=Path(root) if root is not None else ROOT
        self.lock=threading.Lock();self.last_write=0;self.last_success=None;self.last_notify=0
    def report(self,state='healthy',reason=None,progress=None):
        with self.lock:self._report(state,reason,progress)
    def _report(self,state,reason,progress):
        now=time.time()
        if state=='healthy':
            self.last_success=now
            if now-self.last_notify>=min(5,max(.1,int(os.environ.get('WATCHDOG_USEC','60000000'))/4000000)):
                notify('WATCHDOG=1\nSTATUS='+self.name+': healthy')
                self.last_notify=now
        # Bound disk churn at high projection throughput. Errors are immediate.
        if state=='healthy' and now-self.last_write<5:return
        self.root.mkdir(parents=True,exist_ok=True)
        from .receipt_ledger import READER_VERSION
        value=dict(service=self.name,pid=os.getpid(),state=state,reason=reason,reader_version=READER_VERSION,
                   observed_at=now,last_success_at=self.last_success,progress=progress)
        path=self.root/(self.name+'.json');fd,name=tempfile.mkstemp(prefix='.health-',dir=self.root)
        try:
            with os.fdopen(fd,'w') as output:json.dump(value,output)
            os.chmod(name,0o644 if os.geteuid()==0 else 0o640);os.replace(name,path)
        finally:Path(name).unlink(missing_ok=True)
        self.last_write=now
    def pulse(self):self.report()


def statuses(root=None):
    root=Path(root) if root is not None else ROOT;now=time.time();result={}
    for name in ['projector-'+str(i) for i in range(4)]+['archive','campaign','scheduler','cleanup','cold-results','cold-membership','progress-monitor','receipt-backfill']:
        try:
            value=json.loads((root/(name+'.json')).read_text())
            value['age_seconds']=max(0,round(now-value['observed_at'],1))
            if value['age_seconds']>60:value['state']='stale'
            result[name]=value
        except (OSError,ValueError,KeyError):result[name]={'state':'unavailable'}
    return result


def configure(db):
    db.execute("SET statement_timeout='30s'")
    db.execute("SET lock_timeout='5s'")
