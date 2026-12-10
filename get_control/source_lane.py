"""Independent checkpointed discovery processes; stalled sources cannot hold peers."""
import multiprocessing as mp
import time
from queue import Empty,Full
from pathlib import Path
from .progress import Monitor,Sample


class Reporter:
    """Best-effort telemetry must never become a source's backpressure path."""
    def __init__(self,channel):self.channel=channel;self.counter=0
    def send(self,amount=0,wait_reason=None):
        self.counter+=amount
        try:self.channel.put_nowait({'counter':self.counter,'at':time.time(),'wait_reason':wait_reason})
        except Full:pass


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
    # An unconsumed telemetry queue cannot delay child shutdown either.
    connection.cancel_join_thread()
    reporter=Reporter(connection)
    def pulse(amount=1):reporter.send(amount)
    reader=campaign.Reader(Path(root)/'sources',progress=pulse) if kind=='cc' else None
    try:
        with psycopg.connect(dsn,autocommit=True,connect_timeout=5) as db:
            configure(db)
            while True:
                before=reporter.counter
                if kind=='cc':campaign.cc_tick(db,reader)
                else:
                    before_cursor=db.execute('SELECT coalesce(sum(cursor),0) FROM get_wp_campaign_ct').fetchone()[0]
                    campaign.ct_tick(db,root,collection.RemoteCTClient(db,waiting=lambda reason:reporter.send(wait_reason=reason)) if collection.enabled(db) else None)
                    after_cursor=db.execute('SELECT coalesce(sum(cursor),0) FROM get_wp_campaign_ct').fetchone()[0]
                    if after_cursor>before_cursor:pulse(after_cursor-before_cursor)
                reporter.send(wait_reason='waiting_source' if reporter.counter==before else None)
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
                for _ in range(8):
                    message=self.pipe.get_nowait();self.counter+=message.get('counter',0)-getattr(self,'child_counter',0);self.child_counter=message.get('counter',0);self.wait_reason=message.get('wait_reason');self.last_message=now
            except Empty:pass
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
        context=mp.get_context('spawn');self.pipe=context.Queue(maxsize=8)
        self.child_counter=0
        self.process=context.Process(target=work,args=(self.kind,self.dsn,self.root,self.pipe),daemon=True);self.process.start()
        return {'state':'running'}
    def close(self):
        if self.process:
            if self.process.is_alive():self.process.terminate()
            self.process.join(timeout=5)
            if self.process.is_alive():self.process.kill();self.process.join(timeout=5)
            self.pipe.close();self.process=None
