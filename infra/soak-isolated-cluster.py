"""Run the durability soak on an owned socket-only PostgreSQL cluster.

Requires initdb/pg_ctl from PostgreSQL 16. It never connects to an existing
cluster, production database or provider. All cluster files are removed on exit.
"""
import argparse,os,shutil,subprocess,sys,tempfile
from pathlib import Path


def main():
 parser=argparse.ArgumentParser(description=__doc__)
 parser.add_argument('--seconds',type=int,default=7200);parser.add_argument('--report',type=Path,required=True)
 parser.add_argument('--postgres-bin',type=Path,default=Path('/usr/lib/postgresql/16/bin'));args=parser.parse_args()
 if os.geteuid()==0:raise RuntimeError('Run this disposable cluster as an unprivileged user')
 if not 1<=args.seconds<=86400:raise ValueError('Invalid soak duration')
 root=Path(__file__).resolve().parents[1]
 directory=Path(tempfile.mkdtemp(prefix='imap-soak-'));data=directory/'db'
 try:
  subprocess.run([str(args.postgres_bin/'initdb'),'-D',str(data),'--no-locale','--encoding=UTF8','-A','trust'],check=True,stdout=subprocess.DEVNULL)
  with (data/'postgresql.conf').open('a') as stream:
   stream.write("\nlisten_addresses=''\nport=55447\nunix_socket_directories='"+str(directory)+"'\nshared_buffers='32MB'\nwork_mem='4MB'\nmax_connections=20\nmax_locks_per_transaction=4096\nmax_wal_size='256MB'\n")
  subprocess.run([str(args.postgres_bin/'pg_ctl'),'-D',str(data),'-l',str(directory/'postgres.log'),'start','-w'],check=True,stdout=subprocess.DEVNULL)
  args.report.parent.mkdir(parents=True,exist_ok=True)
  env=dict(os.environ,GET_TEST_DSN='dbname=postgres host='+str(directory)+' port=55447',IMAP_ISOLATED_TEST='1')
  subprocess.run([sys.executable,str(root/'infra/soak-pipeline.py'),'--seconds',str(args.seconds),'--report',str(args.report.resolve())],cwd=root,env=env,check=True)
 finally:
  if (data/'postmaster.pid').exists():subprocess.run([str(args.postgres_bin/'pg_ctl'),'-D',str(data),'stop','-m','immediate','-w'],stdout=subprocess.DEVNULL,check=True)
  shutil.rmtree(directory)

if __name__=='__main__':main()
