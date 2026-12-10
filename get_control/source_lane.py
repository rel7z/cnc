"""Independent checkpointed discovery processes; stalled sources cannot hold peers."""
import multiprocessing as mp
import time
from pathlib import Path
from .progress import Monitor,Sample


def work(kind,dsn,root,connection):
    import psycopg,os,threading
    parent_pid=os.getppid()
    def stop_with_parent():
        while True:
            time.sleep(1)
            if os.getppid()!=parent_pid:os._exit(0)
    threading.Thread(target=stop_with_parent,daemon=True).start()
    from . import campaign,collection
    from .service_health import configure
    count=0
    def pulse(amount=1):
        nonlocal count
        count+=amount;connection.send({'counter':count,'at':time.time(),'wait_reason':None})
    reader=campaign.Reader(Path(root)/'sources',progress=pulse) if kind=='cc' else None
    try:
        with psycopg.connect(dsn,autocommit=True,connect_timeout=5) as db:
            configure(db)
            while True:
                before=count
                if kind=='cc':campaign.cc_tick(db,reader)
                else:
                    before_cursor=db.execute('SELECT coalesce(sum(cursor),0) FROM get_wp_campaign_ct').fetchone()[0]
                    campaign.ct_tick(db,root,collection.RemoteCTClient(db,waiting=lambda reason:connection.send({'counter':count,'wait_reason':reason})) if collection.enabled(db) else None)
                    after_cursor=db.execute('SELECT coalesce(sum(cursor),0) FROM get_wp_campaign_ct').fetchone()[0]
                    if after_cursor>before_cursor:pulse(after_cursor-before_cursor)
                connection.send({'counter':count,'wait_reason':'waiting_source' if count==before else None})
                time.sleep(1)
    finally:
        if reader:reader.close()
        connection.close()

class Lane:
    def __init__(self,kind,dsn,root):
        self.kind=kind;self.dsn=dsn;self.root=Path(root);self.process=None;self.counter=0;self.wait_reason=None;self.last_message=0;self.monitor=Monitor(self.root/('source-'+kind+'-recovery.json'));self.next_at=0
    def tick(self,now=None):
        now=time.time() if now is None else now
        if self.process:
            try:
                while self.pipe.poll():
                    message=self.pipe.recv();self.counter+=message.get('counter',0)-getattr(self,'child_counter',0);self.child_counter=message.get('counter',0);self.wait_reason=message.get('wait_reason');self.last_message=now
            except EOFError:pass
            result=self.monitor.observe(Sample('source-'+self.kind,self.counter,1,wait_reason=self.wait_reason if now-self.last_message<30 else None),now)
            if result.get('recover'):
                self.close();self.next_at=now+5;return result
            if self.process.is_alive():return result
            self.process.join();self.pipe.close();self.process=None
            result=self.monitor.claim_recovery('source-'+self.kind,now)
            if not result.get('recover'):
                self.next_at=result.get('next_retry_at',now+3600);return result
            self.next_at=now+5
        if self.monitor.state.get('source-'+self.kind,{}).get('blocked'):return {'state':'blocked','reason':'recovery_budget_exhausted'}
        if now<self.next_at:return {'state':'provider_cooldown','next_retry_at':self.next_at}
        context=mp.get_context('spawn');parent,child=context.Pipe(duplex=False)
        self.child_counter=0;self.pipe=parent
        self.process=context.Process(target=work,args=(self.kind,self.dsn,self.root,child),daemon=True);self.process.start();child.close()
        return {'state':'running'}
    def close(self):
        if self.process:
            if self.process.is_alive():self.process.terminate()
            self.process.join(timeout=5)
            if self.process.is_alive():self.process.kill();self.process.join(timeout=5)
            self.pipe.close();self.process=None
