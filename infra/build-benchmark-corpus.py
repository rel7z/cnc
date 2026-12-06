"""Server-only reproducible benchmark corpus from official Common Crawl vertices."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import time
import urllib.request
from uuid import uuid4


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,required=True)
    parser.add_argument('--source-url',required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--remainder',type=int,default=0)
    parser.add_argument('--upstream-provenance',type=Path)
    args=parser.parse_args()
    if not 0<=args.remainder<13:raise ValueError('Remainder must be 0..12')
    if os.geteuid()==0:
        for line in Path('/etc/internet-map/control.env').read_text().splitlines():
            if '=' in line:
                key,value=line.split('=',1);os.environ[key]=value.strip('"')
        user=pwd.getpwnam('internet-map');os.setgroups([]);os.setgid(user.pw_gid);os.setuid(user.pw_uid)
    sys.path.insert(0,'/opt/internet-map')
    from get_control.domain import normalize
    from s3_datasets import upload
    root=args.output.parent;root.mkdir(exist_ok=True)
    provenance=root/'corpus-provenance.json'
    state=json.loads(provenance.read_text()) if provenance.exists() else {'source_url':args.source_url,'sampling':f'canonical vertex ID modulo 13 == {args.remainder}; order by SHA256(host + benchmark-v2)','started_at':time.time()}
    expected_sampling=f'canonical vertex ID modulo 13 == {args.remainder}; order by SHA256(host + benchmark-v2)'
    if state.get('sampling')!=expected_sampling or state.get('source_url')!=args.source_url:
        raise ValueError('Output provenance belongs to a different source/sample; use a new output directory')
    if 'upstream_receipt' not in state:
        previous=json.loads(args.upstream_provenance.read_text()) if args.upstream_provenance else {}
        if previous and previous.get('source_url')!=args.source_url:raise ValueError('Upstream receipt belongs to another source')
        state['upstream_receipt']=previous.get('upstream_receipt') or upload(args.source)
        provenance.write_text(json.dumps(state,indent=2))
    keyed=root/'corpus-keyed.tmp';ordered=root/'corpus-ordered.tmp'
    if not args.output.exists():
        rows=selected=invalid=0
        with gzip.open(args.source,'rt',encoding='utf-8') as source,keyed.open('w') as out:
            for line in source:
                fields=line.rstrip('\n').split('\t');rows+=1
                if int(fields[0])%13!=args.remainder:continue
                try:host=normalize('.'.join(reversed(fields[1].split('.'))))
                except (ValueError,UnicodeError):invalid+=1;continue
                selected+=1
                out.write(hashlib.sha256((host+' benchmark-v2').encode()).hexdigest()+'\t'+host+'\n')
                if selected%250000==0:print(json.dumps({'source_rows':rows,'selected':selected}),flush=True)
        if selected<3000000:raise RuntimeError('Corpus smaller than required three million unique domains')
        env=dict(os.environ,LC_ALL='C')
        subprocess.run(['sort','-u','-S','256M','--parallel=2','-T',str(root),'-o',str(ordered),str(keyed)],check=True,env=env)
        temp=args.output.with_suffix('.partial')
        selected=0
        with ordered.open() as source,temp.open('w') as out:
            for line in source:out.write(line.split('\t',1)[1]);selected+=1
        if selected<3000000:raise RuntimeError('Not enough unique canonical domains')
        os.replace(temp,args.output);keyed.unlink();ordered.unlink()
        state.update(source_rows=rows,unique_domains=selected,invalid_rows=invalid)
        provenance.write_text(json.dumps(state,indent=2))
    if 'corpus_receipt' not in state:
        state['corpus_receipt']=upload(args.output);provenance.write_text(json.dumps(state,indent=2))
    # Register once; ingestion is the same durable production path as an uploaded TXT.
    if 'dataset_id' not in state:
        import psycopg
        ident=uuid4()
        with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True) as db:
            db.execute("INSERT INTO get_datasets(id,name,source_type,state,source_config) VALUES (%s,%s,'txt','uploading',%s::jsonb)",
                (ident,'Common Crawl corpus modulo13 remainder '+str(args.remainder),json.dumps({'local_path':str(args.output),'raw_receipt':state['corpus_receipt'],'provenance':state})))
        state['dataset_id']=str(ident);provenance.write_text(json.dumps(state,indent=2))
    req=urllib.request.Request('http://127.0.0.1:3510/api/v2/datasets/'+state['dataset_id']+'/import',data=b'{}',headers={'Authorization':'Bearer '+os.environ['INTERNET_MAP_V2_KEY'],'Content-Type':'application/json'})
    with urllib.request.urlopen(req,timeout=30) as response:print(response.read().decode(),flush=True)
    print(json.dumps({'dataset_id':state['dataset_id'],'unique_domains':state['unique_domains'],'provenance':str(provenance)}),flush=True)


if __name__=='__main__':main()
