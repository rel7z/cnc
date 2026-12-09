"""Hardlink byte-identical immutable dependencies; preserve every rollback path."""
import argparse,hashlib,json,os,stat,fcntl
from pathlib import Path


def digest(path):
    with path.open('rb') as stream:return hashlib.file_digest(stream,'sha256').digest()


def dedupe(root,apply=False):
    root=Path(root);releases=(root/'releases').resolve();current=(root/'web').resolve();source=current/'node_modules'
    current.relative_to(releases)
    if not source.is_dir() or source.is_symlink():raise ValueError('Expected local immutable dependency directory')
    lock=current/'package-lock.json'
    if not lock.is_file():raise ValueError('Expected locked dependencies')
    lock_digest=digest(lock);cache={};changed=0;released=0;before=os.statvfs(root)
    for release in sorted(releases.iterdir()):
        web=release/'web';dependencies=web/'node_modules'
        if release.is_symlink() or web.is_symlink() or dependencies.is_symlink() or not dependencies.is_dir() or dependencies==source:continue
        if not (web/'package-lock.json').is_file() or digest(web/'package-lock.json')!=lock_digest:continue
        for base,dirs,names in os.walk(dependencies,followlinks=False):
            dirs[:]=[name for name in dirs if name!='.cache' and not (Path(base)/name).is_symlink()]
            for name in names:
                path=Path(base)/name;relative=path.relative_to(dependencies);reference=source;safe=True
                for part in relative.parts:
                    reference=reference/part
                    if reference.is_symlink():safe=False;break
                if not safe or path.is_symlink() or not reference.is_file():continue
                a=path.stat();b=reference.stat()
                if not stat.S_ISREG(a.st_mode) or a.st_ino==b.st_ino or a.st_dev!=b.st_dev:continue
                if (a.st_size,a.st_mode,a.st_uid,a.st_gid)!=(b.st_size,b.st_mode,b.st_uid,b.st_gid):continue
                if a.st_uid!=os.geteuid() or a.st_mode&0o022:continue
                key=(b.st_dev,b.st_ino,b.st_mtime_ns)
                if key not in cache:cache[key]=digest(reference)
                if digest(path)!=cache[key]:continue
                if apply:
                    # Reject a file changed while it was hashed. Never follow a
                    # symlink or edit dependency contents, including old releases.
                    now=path.lstat();ref=reference.lstat()
                    if (now.st_ino,now.st_size,now.st_mtime_ns)!=(a.st_ino,a.st_size,a.st_mtime_ns):continue
                    if (ref.st_ino,ref.st_size,ref.st_mtime_ns)!=(b.st_ino,b.st_size,b.st_mtime_ns):continue
                    temp=path.with_name('.'+name+'.cnc-dedupe')
                    created=False
                    try:
                        os.link(reference,temp,follow_symlinks=False);created=True;os.replace(temp,path)
                    except FileExistsError:continue
                    finally:
                        if created:temp.unlink(missing_ok=True)
                    if a.st_nlink==1:released+=a.st_blocks*512
                changed+=1
    after=os.statvfs(root)
    return {'apply':apply,'identical_files':changed,'released_bytes':released,
            'filesystem_free_delta':(after.f_bavail-before.f_bavail)*after.f_frsize}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--root',type=Path,default=Path('/opt/internet-map'));parser.add_argument('--apply',action='store_true');args=parser.parse_args()
    if args.apply and os.geteuid()!=0:raise RuntimeError('Apply as root to the application release directory')
    if args.apply:
        with open('/run/lock/internet-map-dependency-dedupe.lock','a') as guard:
            fcntl.flock(guard,fcntl.LOCK_EX)
            print(json.dumps(dedupe(args.root,True)),flush=True)
    else:print(json.dumps(dedupe(args.root,False)),flush=True)

if __name__=='__main__':main()
