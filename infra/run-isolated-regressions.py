"""Run regressions in a disposable socket-only PostgreSQL cluster.

Never connects to internet_map_get or get_wp_validation. Invoke as root on the
Linux controller; put the entire command in a limited systemd scope if desired.
"""
import argparse,os,pwd,subprocess,tempfile,shutil
from pathlib import Path

DEFAULTS=['test_continuous_scheduler.py','test_campaign.py','test_collection.py','test_pipeline_v4.py','test_progress_recovery.py','test_unified_deploy.py','test_internet_map_manager.py','test_standalone_deploy.py','test_service_reconnect.py','test_postgres_tuning.py','test_storage_retention.py',
          'test_release_dedupe.py','test_receipt_ledger.py','test_pipeline.py',
          'test_control_isolation.py','test_blocks.py','test_get_v2.py',
          'test_wordpress_live.py','test_schema_revision.py','test_cnc_deploy.py']


def run(root,patterns,log,python=Path('/opt/internet-map/venv/bin/python')):
    if os.geteuid()!=0:raise RuntimeError('Requires root to isolate PostgreSQL under service user')
    root=Path(root).resolve();user=pwd.getpwnam('internet-map')
    directory=Path(tempfile.mkdtemp(prefix='imap-tests-',dir='/var/tmp'))
    os.chown(directory,user.pw_uid,user.pw_gid);directory.chmod(0o700)
    pg=Path('/usr/lib/postgresql/16/bin');data=directory/'db'
    def as_user(*args,**kw):return subprocess.run(['runuser','-u','internet-map','--',*map(str,args)],check=True,**kw)
    try:
        with Path(log).open('w') as output:
            as_user(pg/'initdb','-D',data,'--no-locale','--encoding=UTF8','-A','trust','-U','internet-map',stdout=output,stderr=subprocess.STDOUT)
            with (data/'postgresql.conf').open('a') as config:
                config.write("\nlisten_addresses=''\nport=55448\nunix_socket_directories='"+str(directory)+"'\nshared_buffers='32MB'\nwork_mem='4MB'\nmax_connections=40\nmax_locks_per_transaction=512\nmax_wal_size='256MB'\n")
            as_user(pg/'pg_ctl','-D',data,'-l',directory/'postgres.log','start','-w',stdout=output,stderr=subprocess.STDOUT)
            env=dict(os.environ,PYTHONPATH=str(root)+':'+str(root/'tests'),
                     GET_TEST_DSN='dbname=postgres user=internet-map host='+str(directory)+' port=55448')
            # Explicit names only. No broad discovery outside the release's tests.
            for pattern in patterns:
                if Path(pattern).name!=pattern or not (root/'tests'/pattern).is_file():raise ValueError('Unknown test file')
                output.write('\nTEST '+pattern+'\n');output.flush()
                as_user(python,'-m','unittest','discover','-s',root/'tests','-p',pattern,'-q',
                        cwd=root,env=env,stdout=output,stderr=subprocess.STDOUT,timeout=1800)
    finally:
        if (data/'postmaster.pid').exists():
            subprocess.run(['runuser','-u','internet-map','--',str(pg/'pg_ctl'),'-D',str(data),'stop','-m','immediate','-w'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        shutil.rmtree(directory)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path(__file__).resolve().parents[1])
    parser.add_argument('--log',type=Path,required=True)
    parser.add_argument('--test',action='append')
    args=parser.parse_args();run(args.root,args.test or DEFAULTS,args.log)
    print('Isolated PostgreSQL regressions passed',flush=True)
