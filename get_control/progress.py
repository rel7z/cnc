"""Persistent progress decisions. Heartbeats alone never count as completed work."""
from dataclasses import dataclass,asdict
import json,os,time,tempfile
from pathlib import Path

WAITING={'paused','complete','waiting_source','waiting_worker','provider_cooldown','provider_locked','backpressured_disk','backpressured_memory','backpressured_cpu','waiting_capacity','waiting_retention','waiting_projection'}

@dataclass
class Sample:
    stage:str
    counter:float
    backlog:int
    available:bool=True
    wait_reason:str|None=None

class Monitor:
    def __init__(self,path,autosave=True):
        self.path=Path(path);self.autosave=autosave
        if self.path.is_symlink():raise ValueError('Symlink progress state refused')
        self.state=json.loads(self.path.read_text()) if self.path.exists() else {}
    def save(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        fd,name=tempfile.mkstemp(prefix='.progress-',dir=self.path.parent)
        try:
            os.fchmod(fd,0o600)
            with os.fdopen(fd,'w') as output:json.dump(self.state,output);output.flush();os.fsync(output.fileno())
            os.replace(name,self.path)
        finally:Path(name).unlink(missing_ok=True)
    def claim_recovery(self,stage,now=None):
        now=time.time() if now is None else now
        state=self.state.setdefault(stage,{'counter':0,'last_progress_at':now,'attempts':[],'confirmations':0,'last_check':now})
        attempts=[t for t in state['attempts'] if now-t<3600];state['attempts']=attempts
        if len(attempts)>=3 or state.get('blocked'):
            state['blocked']=True;result={'state':'blocked','reason':'recovery_budget_exhausted'}
        elif attempts and now-attempts[-1]<600:result={'state':'recovering','next_retry_at':attempts[-1]+600}
        else:attempts.append(now);result={'state':'recovering','recover':True}
        self.save();return result
    def observe(self,sample,now=None):
        now=time.time() if now is None else now
        state=self.state.setdefault(sample.stage,{'counter':sample.counter,'last_progress_at':now,'attempts':[],'confirmations':0,'last_check':now})
        if sample.counter!=state['counter']:
            state.update(counter=sample.counter,last_progress_at=now,confirmations=0,blocked=False)
        if now<state['last_progress_at']:
            # Clock corrections must not manufacture a long outage.
            state.update(last_progress_at=now,last_check=now,confirmations=0)
        reason=sample.wait_reason
        result={'stage':sample.stage,'backlog':sample.backlog,'last_progress_at':state['last_progress_at']}
        if reason in WAITING:
            state.update(confirmations=0,last_check=now,eligible_since=None)
            result.update(state=reason,reason=reason)
        elif sample.backlog<=0:
            state.update(confirmations=0,last_check=now,eligible_since=None);result.update(state='waiting_source',reason='no_ready_work')
        elif not sample.available:
            state.update(confirmations=0,last_check=now,eligible_since=None);result.update(state='waiting_worker',reason='no_usable_capacity')
        elif now-max(state['last_progress_at'],state.get('eligible_since') if state.get('eligible_since') is not None else now)<60:
            if state.get('eligible_since') is None:state['eligible_since']=now
            state.update(confirmations=0,last_check=max(state['last_progress_at'],state['eligible_since'])+60);result.update(state='running',reason=None)
        else:
            first=max(max(state['last_progress_at'],state['eligible_since'])+60,state['last_check'])
            if now-first>=10:
                state['confirmations']+=1;state['last_check']=now
            attempts=[x for x in state['attempts'] if now-x<3600];state['attempts']=attempts
            if len(attempts)>=3 or state.get('blocked'):
                state['blocked']=True;result.update(state='blocked',reason='recovery_budget_exhausted')
            elif attempts and now-attempts[-1]<600:
                result.update(state='recovering',reason='recovery_cooldown',next_retry_at=attempts[-1]+600)
            elif state['confirmations']>=3:
                # Claim the recovery before executing it so a killed monitor
                # cannot issue a duplicate restart immediately after boot.
                attempts.append(now);state.update(confirmations=0,last_check=now)
                result.update(state='recovering',reason='no_progress',recover=True)
            else:result.update(state='suspected_stall',reason='awaiting_confirmation')
        result['recovery_attempts']=len(state['attempts'])
        state['status']=result
        if self.autosave or result.get('recover'):self.save()
        return result
