"""Publish a compressed domains-only copy without interrupting database import."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import pwd
import shutil
import sys
import time


def main():
    root=Path(sys.argv[1])
    if os.geteuid()==0:
        for line in Path('/etc/internet-map/control.env').read_text().splitlines():
            if '=' in line:
                k,v=line.split('=',1);os.environ[k]=v.strip(chr(34))
        u=pwd.getpwnam('internet-map');os.setgroups([]);os.setgid(u.pw_gid);os.setuid(u.pw_uid)
    sys.path.insert(0,'/opt/internet-map')
    from s3_datasets import upload
    import psycopg
    source=root/'commoncrawl-random-domains.txt';destination=source.with_suffix('.txt.gz')
    if not destination.exists():
        partial=destination.with_suffix('.partial')
        with source.open('rb') as incoming,partial.open('wb') as out,gzip.GzipFile(filename='',fileobj=out,mode='wb',mtime=0,compresslevel=6) as compressed:
            shutil.copyfileobj(incoming,compressed,1<<20)
        os.replace(partial,destination)
    state=json.loads((root/'acquisition.json').read_text())
    expected=state['s3_receipt']['sha256']
    with gzip.open(destination,'rb') as stream:actual=hashlib.file_digest(stream,'sha256').hexdigest()
    if actual!=expected:raise RuntimeError('Compressed dataset does not match canonical input')
    receipt=upload(destination)
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True) as db:
        db.execute('UPDATE get_datasets SET source_config=source_config || %s::jsonb WHERE id=%s',(json.dumps({'normalized_receipt':receipt,'normalized_uncompressed_sha256':expected,'dataset_content':'domains-only'}),state['dataset_id']))
    result={'dataset_id':state['dataset_id'],'domains':state['unique_domains'],'uncompressed_bytes':source.stat().st_size,'compressed_bytes':destination.stat().st_size,'s3_receipt':receipt,'decompressed_sha256':actual}
    (root/'compressed-receipt.json').write_text(json.dumps(result,indent=2));print(json.dumps(result),flush=True)


if __name__=='__main__':main()
