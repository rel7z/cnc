#!/usr/bin/env python3
"""Worker-local Drive uploader; never deletes source or remote files."""
import argparse, fnmatch, hashlib, json, os, shutil, signal, stat, subprocess, tempfile, time
from pathlib import Path


def atomic_json(path, value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    fd,tmp=tempfile.mkstemp(prefix='.state-',dir=path.parent)
    try:
        with os.fdopen(fd,'w') as out:json.dump(value,out);out.flush();os.fsync(out.fileno())
        os.replace(tmp,path)
    finally:Path(tmp).unlink(missing_ok=True)


def candidates(config):
    """Only explicitly configured directories, one level deep, no symlinks."""
    seen=set();destinations={};found=[]
    for item in config['sources']:
        directory=Path(item['directory'])
        if directory.is_symlink() or not directory.is_dir():continue
        for source in sorted(directory.iterdir()):
            if source.is_symlink() or not source.is_file() or source in seen:continue
            if not any(fnmatch.fnmatchcase(source.name,p) for p in item['include']):continue
            if any(fnmatch.fnmatchcase(source.name,p) for p in item.get('exclude',[])):continue
            seen.add(source)
            filename=item.get('rename',{}).get(source.name,source.name)
            relative='/'.join(p for p in [item.get('prefix',''),filename] if p)
            if relative.startswith('/') or '..' in Path(relative).parts:raise ValueError('Invalid Drive destination')
            if relative in destinations:raise ValueError('Two watched files map to the same Drive name: '+relative)
            destinations[relative]=source;found.append((source,relative))
    # Check all names before yielding so conflicts cannot partially overwrite.
    yield from found


def snapshot(source, directory):
    if source.is_symlink():return None
    fd=os.open(source,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0))
    target=None
    try:
        before=os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or time.time()-before.st_mtime<2:return None
        signature=(before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns)
        output_fd,name=tempfile.mkstemp(prefix='upload-',dir=directory);target=Path(name)
        with os.fdopen(os.dup(fd),'rb') as input_file,os.fdopen(output_fd,'wb') as output:shutil.copyfileobj(input_file,output,1024*1024)
        after=source.stat(follow_symlinks=False)
        if not stat.S_ISREG(after.st_mode) or signature!=(after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns):
            target.unlink(missing_ok=True);return None
        os.utime(target,ns=(before.st_atime_ns,before.st_mtime_ns))
        return target
    except BaseException:
        if target:target.unlink(missing_ok=True)
        raise
    finally:os.close(fd)


class ReloadConfiguration(BaseException):
    """Unwind uploads and combine scratch before loading new settings."""


class StopRequested(BaseException):
    """Finish the active transfer, then unwind before starting another one."""


def configuration_changed(path, config):
    try:
        updated=json.loads(Path(path).read_text())
        return isinstance(updated,dict) and updated!=config
    except (OSError,ValueError):
        # An editor may briefly leave incomplete JSON. Keep the last good config.
        return False


def run_reloading(command, check, timeout=600, **kwargs):
    check()
    with subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as process:
        deadline=time.monotonic()+timeout
        try:
            while True:
                check()
                remaining=deadline-time.monotonic()
                if remaining<=0:raise subprocess.TimeoutExpired(command,timeout)
                try:
                    out,error=process.communicate(timeout=min(0.5,remaining))
                    check()
                    return subprocess.CompletedProcess(command,process.returncode,out,error)
                except subprocess.TimeoutExpired:continue
        finally:
            if process.poll() is None:
                process.terminate()
                try:process.communicate(timeout=5)
                except subprocess.TimeoutExpired:process.kill();process.communicate()


def cycle(config, run=subprocess.run, check=lambda: None):
    state=Path(config['state_root']);state.mkdir(mode=0o700,parents=True,exist_ok=True)
    conf=Path(config['rclone_config'])
    if not conf.is_file():return {'status':'needs_google_login','files':[],'checked_at':time.time()}
    result={'status':'connected','files':[],'checked_at':time.time()}
    check()
    for source,relative in candidates(config):
        check()
        try:snap=snapshot(source,state)
        except OSError:
            result['status']='source_unavailable';result['files'].append({'name':relative,'status':'source_unavailable'})
            continue
        if snap is None:continue
        try:
            check()
            target='cnc:'+(config.get('remote_path') or config['destination']).rstrip('/')+'/'+relative
            command=[config.get('rclone','/usr/bin/rclone'),'--config',str(conf),'copyto',str(snap),target,'--checksum','--retries','3','--low-level-retries','3','--contimeout','15s','--timeout','2m','--stats','0','--log-level','ERROR']
            if config.get('drive_folder_id'):command+=['--drive-root-folder-id',config['drive_folder_id']]
            try:
                response=run(command,capture_output=True,text=True,timeout=600)
                if response.returncode:
                    error=response.stderr.lower()
                    reason='needs_google_login' if any(x in error for x in ['invalid_grant','unauthorized','invalid credentials']) else 'provider_quota' if any(x in error for x in ['quota','rate limit','429']) else 'upload_failed'
                    result['status']=reason;result['files'].append({'name':relative,'status':reason});continue
                result['files'].append({'name':relative,'status':'verified','bytes':snap.stat().st_size})
            except subprocess.TimeoutExpired:
                result['status']='connection_timeout';result['files'].append({'name':relative,'status':'connection_timeout'})
        finally:snap.unlink(missing_ok=True)
    if result['status']=='connected':result['last_success']=time.time()
    return result


def serve(config_path, once=False, stopping=lambda: False):
    while True:
        if stopping():return
        config=None
        try:
            config=json.loads(Path(config_path).read_text())
            def check():
                if configuration_changed(config_path,config):raise ReloadConfiguration()
            def guard():
                if stopping():raise StopRequested()
                check()
            def run(command, **kwargs):
                guard()
                return run_reloading(command,check,**kwargs)
            result=cycle(config,run,guard)
            guard()
            if config.get('combine',{}).get('enabled'):
                from worker_drive_combine import cycle as combine_cycle
                try:result['combine']=combine_cycle(config,run)
                except Exception as error:result['combine']={'status':'failed','error':type(error).__name__}
            check()
            atomic_json(Path(config['state_root'])/'status.json',result)
            print('Drive: '+result['status']+'; '+str(len(result['files']))+' file(s)'+('; combine: '+result['combine']['status'] if 'combine' in result else ''),flush=True)
        except ReloadConfiguration:
            print('Drive: configuration changed; reloading',flush=True)
            continue
        except StopRequested:
            print('Drive: active transfer finished; stopping',flush=True)
            return
        except Exception as error:print('Drive: local error '+type(error).__name__+'; retrying',flush=True)
        if once:return
        # Wake on settings edits, including during the normal 60-second idle.
        deadline=time.monotonic()+60
        while time.monotonic()<deadline:
            if stopping():return
            time.sleep(0.5)
            if config is None or configuration_changed(config_path,config):break


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--config',type=Path,default=Path('/etc/cnc-drive/worker.json'));parser.add_argument('--once',action='store_true');args=parser.parse_args()
    requested=[False]
    def stop(signum,frame):requested[0]=True
    signal.signal(signal.SIGTERM,stop)
    serve(args.config,args.once,lambda:requested[0])

if __name__=='__main__':main()
