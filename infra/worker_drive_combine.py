#!/usr/bin/env python3
"""One worker publishes merged TXT files from isolated worker Drive folders."""
import fcntl, json, os, shutil, sqlite3, subprocess, tempfile, time
from pathlib import Path


def combine_files(sources, target, deduplicate=False):
    """Stream lines, normalize LF, and add missing final line separators."""
    target=Path(target);target.parent.mkdir(parents=True,exist_ok=True)
    database=None;count=0
    if deduplicate:
        database=sqlite3.connect(target.with_suffix(target.suffix+'.dedup.sqlite'))
        database.execute('PRAGMA cache_size=-8192');database.execute('PRAGMA journal_mode=OFF')
        database.execute('CREATE TABLE lines(value BLOB PRIMARY KEY) WITHOUT ROWID')
    try:
        with target.open('wb') as output:
            for source in sources:
                with Path(source).open('rb') as input_file:
                    while True:
                        line=input_file.readline(8*1024*1024+1)
                        if not line:break
                        if len(line)>8*1024*1024:raise ValueError('A line exceeds the 8 MiB combine limit')
                        if line.endswith(b'\n'):line=line[:-1]
                        if line.endswith(b'\r'):line=line[:-1]
                        if database and not database.execute('INSERT OR IGNORE INTO lines VALUES(?)',(line,)).rowcount:continue
                        output.write(line+b'\n');count+=1
            output.flush();os.fsync(output.fileno())
    finally:
        if database:database.close();target.with_suffix(target.suffix+'.dedup.sqlite').unlink(missing_ok=True)
    return count


def cycle(config,run=subprocess.run):
    settings=config.get('combine',{})
    if not settings.get('enabled'):return {'status':'disabled'}
    if config.get('worker_alias')!=settings['publisher']:return {'status':'another_worker_publishes','publisher':settings['publisher']}
    state=Path(config['state_root']);state.mkdir(parents=True,exist_ok=True,mode=0o700)
    prefix=[config.get('rclone','/usr/bin/rclone'),'--config',config['rclone_config']]
    flags=['--checksum','--retries','3','--low-level-retries','3','--contimeout','15s','--timeout','2m','--stats','0','--log-level','ERROR']
    if config.get('drive_folder_id'):flags+=['--drive-root-folder-id',config['drive_folder_id']]
    def command(args):
        result=run(prefix+args+flags,capture_output=True,text=True,timeout=600)
        if result.returncode:raise RuntimeError('Drive combine transfer failed (exit '+str(result.returncode)+'); previous merged files retained')
    with (state/'combine.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:return {'status':'already_running'}
        # Keep the configured destination visible even before any input arrives.
        command(['mkdir','cnc:'+settings['folder'].rstrip('/')])
        with tempfile.TemporaryDirectory(prefix='combine-',dir=state) as scratch:
            root=Path(scratch);groups={}
            # Fresh scratch each cycle prevents deleted/unlisted cloud inputs
            # lingering in an old download cache. No publishing on failed fetch.
            for worker in sorted(config['workers']):
                local=root/'inputs'/worker
                args=['copy','cnc:'+worker,str(local)]
                for pattern in settings['include']:args+=['--include',pattern]
                command(args)
                if not local.exists():continue
                for source in sorted(local.rglob('*')):
                    if source.is_file() and not source.is_symlink():groups.setdefault(source.name,[]).append(source)
            results=[]
            for name,sources in sorted(groups.items()):
                target=root/'merged'/name
                lines=combine_files(sources,target,settings['deduplicate'])
                results.append({'name':name,'parts':len(sources),'lines':lines,'path':str(target)})
            # Finish every local merge before replacing any cloud output.
            for item in results:command(['copyto',item['path'],'cnc:'+settings['folder'].rstrip('/')+'/'+item['name']])
            return {'status':'combined','publisher':settings['publisher'],'updated_at':time.time(),'files':[{k:v for k,v in item.items() if k!='path'} for item in results]}
