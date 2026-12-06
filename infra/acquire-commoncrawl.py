"""Acquire a fresh, seeded random Common Crawl domain sample and persist it to S3."""
import argparse
from datetime import datetime,timezone
import gzip
import hashlib
import itertools
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import subprocess
import sys
import time
import urllib.request
from uuid import uuid4

SOURCE='https://data.commoncrawl.org/projects/hyperlinkgraph/cc-main-2026-sep-oct-nov/domain/cc-main-2026-sep-oct-nov-domain-vertices.txt.gz'
LABEL=r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
DOMAIN=re.compile(LABEL+r'(?:\.'+LABEL+r')+')


def canonical(reversed_host):
    host='.'.join(reversed(reversed_host.rstrip('.').lower().split('.')))
    if len(host)>253 or not DOMAIN.fullmatch(host) or host.rsplit('.',1)[1].isdigit() or host.endswith(('.local','.localhost','.internal')):return None
    return host


def key(host,seed):return hashlib.sha256((seed+' '+host).encode()).hexdigest()+'\t'+host+'\n'


def save(path,state):
    state['updated_at']=datetime.now(timezone.utc).isoformat()
    temp=path.with_suffix('.partial');temp.write_text(json.dumps(state,indent=2));os.replace(temp,path)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--count',type=int,default=20000000)
    parser.add_argument('--directory',type=Path,required=True)
    parser.add_argument('--source-url',default=SOURCE)
    parser.add_argument('--benchmark',action='store_true')
    args=parser.parse_args()
    if not 10000000<=args.count<=20000000:raise ValueError('Select 10..20 million unique domains')
    if not args.source_url.startswith('https://data.commoncrawl.org/projects/hyperlinkgraph/') or not args.source_url.endswith('domain-vertices.txt.gz'):raise ValueError('Expected an official Common Crawl domain graph')
    if os.geteuid()==0:
        for line in Path('/etc/internet-map/control.env').read_text().splitlines():
            if '=' in line:
                name,value=line.split('=',1);os.environ[name]=value.strip(chr(34))
        user=pwd.getpwnam('internet-map');os.setgroups([]);os.setgid(user.pw_gid);os.setuid(user.pw_uid)
    sys.path.insert(0,'/opt/internet-map')
    from s3_datasets import upload
    import psycopg
    from get_control.ingest import commit_batch
    root=args.directory;root.mkdir(parents=True,exist_ok=True)
    state_path=root/'acquisition.json'
    state=json.loads(state_path.read_text()) if state_path.exists() else {'id':str(uuid4()),'source_url':args.source_url,'requested_domains':args.count,'seed':secrets.token_hex(16),'sampling_modulus':6,'started_at':datetime.now(timezone.utc).isoformat(),'state':'downloading'}
    if state['source_url']!=args.source_url or state['requested_domains']!=args.count:raise ValueError('Acquisition directory belongs to another source/sample')
    seed=state['seed'];remainder=int(seed[:8],16)%6;save(state_path,state)
    raw=root/'source-domain-vertices.txt.gz'
    if not raw.exists():
        partial=raw.with_suffix('.partial')
        with urllib.request.urlopen(args.source_url,timeout=60) as response,partial.open('wb') as out:
            checksum=hashlib.sha256();total=0;next_log=64<<20
            for block in iter(lambda:response.read(1<<20),b''):
                checksum.update(block);out.write(block);total+=len(block)
                if total>4<<30:raise RuntimeError('Unexpected source size')
                if total>=next_log:
                    state.update(downloaded_bytes=total);save(state_path,state);print(json.dumps({'downloaded_mib':total//(1<<20)}),flush=True);next_log+=64<<20
            out.flush();os.fsync(out.fileno())
        os.replace(partial,raw);state.update(source_sha256=checksum.hexdigest(),source_bytes=total,downloaded_bytes=total);save(state_path,state)
    output=root/'commoncrawl-random-domains.txt'
    env=dict(os.environ,LC_ALL='C')
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True) as db:
        if not output.exists():
            known=root/'known-keyed.tmp';candidates=root/'candidate-keyed.tmp';ordered=root/'candidate-sorted.tmp';known_sorted=root/'known-sorted.tmp'
            state['state']='sampling';save(state_path,state)
            existing=0
            with known.open('w') as out,db.cursor(name='acquisition_known_hosts',withhold=True) as cursor:
                cursor.execute('SELECT host FROM get_domains')
                while rows:=cursor.fetchmany(10000):
                    for (host,) in rows:out.write(key(host,seed));existing+=1
            rows=selected=invalid=0
            with gzip.open(raw,'rt',encoding='utf-8') as source,candidates.open('w') as out:
                for line in source:
                    fields=line.rstrip('\n').split('\t');rows+=1
                    if int(fields[0])%6!=remainder:continue
                    host=canonical(fields[1])
                    if host is None:invalid+=1;continue
                    out.write(key(host,seed));selected+=1
                    if selected%250000==0:
                        state.update(source_rows=rows,candidates=selected,excluded_existing=existing);save(state_path,state);print(json.dumps({'candidates':selected,'source_rows':rows}),flush=True)
            state.update(state='deduplicating',source_rows=rows,candidates=selected,invalid_rows=invalid,excluded_existing=existing);save(state_path,state)
            sort=['sort','-u','-S','256M','--parallel=2','-T',str(root)]
            subprocess.run([*sort,'-o',str(ordered),str(candidates)],check=True,env=env)
            subprocess.run([*sort,'-o',str(known_sorted),str(known)],check=True,env=env)
            partial=output.with_suffix('.partial');count=0
            with subprocess.Popen(['comm','-23',str(ordered),str(known_sorted)],stdout=subprocess.PIPE,env=env,text=True) as filtered,partial.open('w') as out:
                # Drain the stream after reaching the sample cap, so comm exits cleanly.
                for line in filtered.stdout:
                    if count<args.count:out.write(line.split('\t',1)[1]);count+=1
                if filtered.wait():raise RuntimeError('Domain exclusion failed')
                out.flush();os.fsync(out.fileno())
            if count!=args.count:raise RuntimeError('Insufficient unique unseen domains; use a wider candidate sample')
            os.replace(partial,output);state.update(unique_domains=count,state='uploading');save(state_path,state)
            for scratch in [known,candidates,ordered,known_sorted]:scratch.unlink(missing_ok=True)
        if 's3_receipt' not in state:
            state['s3_receipt']=upload(output);save(state_path,state)
        if 'dataset_id' not in state:
            ident=str(uuid4());state['dataset_id']=ident
            db.execute("SELECT pg_advisory_lock(hashtext(%s))",(ident,))
            config={'local_path':str(output),'raw_receipt':state['s3_receipt'],'source_url':state['source_url'],'provenance':dict(state),'pre_normalized':True}
            db.execute("INSERT INTO get_datasets(id,name,source_type,state,source_config,source_uri,source_sha256) VALUES (%s,%s,'txt','importing',%s::jsonb,%s,%s)",(ident,'Common Crawl fresh random '+str(args.count),json.dumps(config),state['s3_receipt']['key'],state['s3_receipt']['sha256']))
            save(state_path,state)
        ident=state['dataset_id'];db.execute("SELECT pg_advisory_lock(hashtext(%s))",(ident,))
        if not (root/'compressed-receipt.json').exists():
            subprocess.run([sys.executable,str(Path(__file__).with_name('compress-domain-dataset.py')),str(root)],check=True)
        state['state']='importing';save(state_path,state)
        done=db.execute('SELECT record_offset FROM get_import_progress WHERE dataset_id=%s',(ident,)).fetchone();offset=done[0] if done else 0
        with output.open() as source:
            for _ in range(offset):next(source)
            while lines:=list(itertools.islice(source,100000)):
                values=[line.rstrip('\n') for line in lines];offset+=len(values)
                commit_batch(db,ident,values,0,offset)
                if offset%500000==0:
                    state['imported_domains']=offset;save(state_path,state);print(json.dumps({'imported_domains':offset}),flush=True)
        actual=db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s',(ident,)).fetchone()[0]
        if actual!=args.count:raise RuntimeError('Database domain count mismatch')
        db.execute("UPDATE get_datasets SET state='ready',error=NULL,updated_at=now() WHERE id=%s",(ident,))
        state.update(state='ready',imported_domains=actual);save(state_path,state)
        state['provenance_receipt']=upload(state_path);save(state_path,state)
        print(json.dumps({'state':'ready','dataset_id':ident,'unique_domains':actual,'s3_sha256':state['s3_receipt']['sha256']}),flush=True)
    if args.benchmark:
        result=subprocess.run([sys.executable,'/opt/internet-map/infra/run-production-benchmark.py','--dataset',ident,'--mode','quick','--warmup','15','--duration','45','--confirm-if-target'])
        # Benchmark observation is independent of successful source ingestion.
        # A failed observer must not restart and replay the acquisition service.
        state['benchmark_exit_code']=result.returncode;save(state_path,state)


if __name__=='__main__':main()
