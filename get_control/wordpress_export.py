"""Publish one cumulative verified WordPress list, preserving an existing file."""
import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from uuid import uuid4
from zoneinfo import ZoneInfo


def digest(path):
    with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def publish(source,destination,state_path,mode=None):
    source=Path(source);destination=Path(destination);state_path=Path(state_path)
    if destination.is_symlink():raise ValueError('Expected a regular WordPress results file')
    state=json.loads(state_path.read_text()) if state_path.exists() else {}
    checksum=digest(source);previous=digest(destination) if destination.exists() else None
    backup=None
    if previous==checksum and state.get('sha256')==checksum and (mode is None or state.get('inventory_format')==mode):
        source.unlink();return dict(state,sha256=checksum,unchanged=True)
    if destination.exists() and previous!=state.get('sha256'):
        stamp=datetime.now(ZoneInfo('Asia/Jakarta')).strftime('%Y%m%d-%H%M%S')
        backup=destination.with_name('wordpress.previous-'+stamp+'-'+uuid4().hex[:8]+'.txt')
        os.replace(destination,backup)
    source.chmod(0o644);os.replace(source,destination)
    fd=os.open(destination.parent,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)
    with destination.open('rb') as stream:count=sum(1 for _ in stream)
    if mode is not None:state['inventory_format']=mode
    state.update(path=str(destination),sha256=checksum,domains=count,updated_at=datetime.now(ZoneInfo('Asia/Jakarta')).isoformat())
    if backup:state.setdefault('preserved_files',[]).append(str(backup))
    state_path.parent.mkdir(parents=True,exist_ok=True)
    temp=state_path.with_suffix('.partial');temp.write_text(json.dumps(state,indent=2)+'\n');temp.chmod(0o644);os.replace(temp,state_path)
    return state


def emit(live=False):
    import psycopg
    dsn=os.environ.get('GET_DATABASE_URL','dbname=internet_map_get user=internet-map host=/var/run/postgresql')
    with psycopg.connect(dsn) as db,db.cursor() as cursor:
        query='COPY (SELECT origin FROM get_wordpress_live WHERE origin IS NOT NULL ORDER BY host) TO STDOUT' if live else 'COPY (SELECT origin FROM get_wordpress_origins ORDER BY origin) TO STDOUT'
        with cursor.copy(query) as copy:
            for block in copy:sys.stdout.buffer.write(block)
    sys.stdout.buffer.flush()


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--emit',action='store_true');parser.add_argument('--live',action='store_true',help='Export unique canonical hosts with successful HTTP and strong WordPress evidence')
    parser.add_argument('--destination',type=Path,default=Path('/opt/cnc/merged/wordpress.txt'))
    parser.add_argument('--state',type=Path,default=Path('/var/lib/internet-map/wordpress-export.json'));args=parser.parse_args()
    if args.emit:emit(args.live);return
    args.destination.parent.mkdir(parents=True,exist_ok=True)
    with Path('/run/lock/internet-map-wordpress-export.lock').open('w') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        fd,name=tempfile.mkstemp(prefix='.wordpress-',suffix='.partial',dir=args.destination.parent)
        try:
            with os.fdopen(fd,'wb') as output:
                env={'PATH':os.environ.get('PATH','/usr/bin:/bin'),'GET_DATABASE_URL':os.environ.get('GET_DATABASE_URL','dbname=internet_map_get user=internet-map host=/var/run/postgresql')}
                command=['runuser','-u','internet-map','--',sys.executable,'-m','get_control.wordpress_export','--emit']
                if args.live:command.append('--live')
                subprocess.run(command,stdout=output,env=env,check=True)
                output.flush();os.fsync(output.fileno())
            print(json.dumps(publish(name,args.destination,args.state,'wordpress-live-hosts-v1' if args.live else 'wordpress-legacy-origins-v1')))
        finally:Path(name).unlink(missing_ok=True)


if __name__=='__main__':main()
