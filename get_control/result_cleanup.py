"""Independently supervised, checkpointed and bounded retention cleanup."""
import json,logging,os,time
from pathlib import Path
from . import result_archive,storage_retention
from .service_health import Health,configure,infrastructure_error


def cycle(db,directory,health,batches,cooldowns=None):
    if not storage_retention.background_ready(db,directory):
        health.report(progress={'state':'waiting_for_projection'});return 0
    changed=0;errors=[];cooldowns=cooldowns if cooldowns is not None else {}
    for phase in ['cold','payload','compact','inbox','receipts']:
        if time.monotonic()<cooldowns.get(phase,0):continue
        try:
            if phase=='cold':
                with storage_retention.ownership(db,3) as owned:
                    count=0
                    if owned:
                        paused=db.execute('SELECT disk_paused FROM get_pipeline_config WHERE id=1').fetchone()[0]
                        for _ in range(8 if paused else 2):
                            amount=storage_retention.cleanup_archive(db,directory,batches[phase]);count+=amount
                            health.report(progress={'phase':phase,'removed':amount})
                            if amount<batches[phase]:break
            else:count=result_archive.cleanup_phase(db,phase,batches[phase])
            changed+=count;health.report(progress={'phase':phase,'removed':count})
            batches[phase]=min(1000,batches[phase]+100)
            if phase!='cold':cooldowns[phase]=time.monotonic()+.5
            else:db.execute("UPDATE get_storage_progress SET detail=detail-'state'-'reason'-'retry_at',updated_at=now() WHERE name='gc_cold' AND detail->>'state'='retrying'")
        except Exception as error:
            if infrastructure_error(error) and getattr(error,'sqlstate',None) not in ('57014','55P03','40001','40P01'):raise
            cooldowns[phase]=time.monotonic()+30
            batches[phase]=max(50,batches[phase]//2);errors.append({'phase':phase,'reason':type(error).__name__,'batch':batches[phase]})
            db.execute("INSERT INTO get_storage_progress(name,detail) VALUES(%s,%s::jsonb) ON CONFLICT(name) DO UPDATE SET detail=get_storage_progress.detail||excluded.detail,updated_at=now()",('gc_'+phase,json.dumps({'state':'retrying','reason':type(error).__name__,'batch':batches[phase],'retry_at':time.time()+30})))
            logging.warning('Retention phase retry: %s %s batch=%s',phase,type(error).__name__,batches[phase])
    if errors:health.report('retrying',progress=errors,reason='cleanup_phase_retry')
    return changed


def main():
    import psycopg
    logging.basicConfig(level=logging.INFO);health=Health('cleanup');batches={name:1000 for name in ['cold','payload','compact','inbox','receipts']}
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True,connect_timeout=5) as db:
        configure(db);db.execute("SET statement_timeout='5s'");db.execute("SET lock_timeout='1s'")
        directory=Path('/var/lib/internet-map/cold-archive');cooldowns={};next_journal=0
        while True:
            if time.monotonic()>=next_journal:
                from . import journal
                if db.execute('SELECT enabled FROM get_journal_config WHERE id=1').fetchone()[0]:
                    journal.ensure_windows(db);journal.reclaim(db)
                next_journal=time.monotonic()+30
            count=cycle(db,directory,health,batches,cooldowns)
            time.sleep(.02 if count else 1)

if __name__=='__main__':main()
