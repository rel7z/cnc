"""Continuous local dispatcher. No downloads, network provider calls or imports.

Discovery commits prepared inputs independently. Available workers pull durable
leases; one unavailable worker or slow source never fences the entire pool.
"""
import argparse,logging,os,time
from pathlib import Path
from . import campaign,capacity,pipeline
from .service_health import Health,configure,infrastructure_error


def tick(db,root=Path('/var/lib/internet-map')):
    setting=db.execute('SELECT state,managed_dispatch FROM get_wp_campaign WHERE id=1').fetchone()
    if not setting or not setting[1]:return {'state':'waiting_configuration'}
    if setting[0] in ('paused','stopped','canary_failed'):return {'state':setting[0]}
    if campaign.target_gate(db):return {'state':'complete'}
    credit=pipeline.admission_credit(db,root)
    if not credit['new_blocks_allowed']:return {'state':'backpressured','reason':credit['reason']}
    # Scheduling resumes only a resource hold, never a user's pause.
    db.execute("UPDATE get_wp_campaign SET state='running',error=NULL WHERE id=1 AND state='paused_disk'")
    capacity.release_wait(db,root)
    try:campaign.release_staged(db,min_workers=1)
    except capacity.CapacityHeld as error:
        capacity.hold(db,error)
        capacity.release_wait(db,root)
        return {'state':'waiting_capacity','reason':str(error)}
    state=db.execute('SELECT state FROM get_wp_campaign WHERE id=1').fetchone()[0]
    return {'state':state}


def main():
    import psycopg
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--once',action='store_true');args=parser.parse_args()
    logging.basicConfig(level=logging.INFO);health=Health('scheduler')
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True,connect_timeout=5) as db:
        configure(db);db.execute("SET statement_timeout='5s'");db.execute("SET lock_timeout='500ms'")
        if not db.execute("SELECT pg_try_advisory_lock(hashtext('internet-map-continuous-dispatcher'))").fetchone()[0]:raise RuntimeError('Dispatcher is already running')
        while True:
            try:health.report(progress=tick(db))
            except Exception as error:
                if infrastructure_error(error) and getattr(error,'sqlstate',None) not in ('57014','55P03','40001','40P01'):raise
                health.report('retrying',type(error).__name__);logging.warning('Dispatch deferred: %s',type(error).__name__)
            if args.once:return
            time.sleep(.5)

if __name__=='__main__':main()
