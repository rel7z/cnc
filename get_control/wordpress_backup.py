"""Default asynchronous S3 backup of the deduplicated strict WordPress inventory.

Runs separately from GET workers. A failed immutable snapshot is retried before
new generation; success requires a full S3 download/hash verification.
"""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
from datetime import datetime,timezone
from s3_datasets import DEFAULT_BUCKET,client,upload,restore

SCHEMA='''
CREATE TABLE IF NOT EXISTS get_wordpress_backup (
 id integer PRIMARY KEY CHECK(id=1),source_id uuid NOT NULL DEFAULT gen_random_uuid(),
 mode text NOT NULL DEFAULT 's3',state text NOT NULL DEFAULT 'waiting',domains bigint NOT NULL DEFAULT 0,
 bytes bigint NOT NULL DEFAULT 0,sha256 text,receipt jsonb NOT NULL DEFAULT '{}',pending jsonb,
 error text,last_success_at timestamptz,updated_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO get_wordpress_backup(id) VALUES (1) ON CONFLICT DO NOTHING;
'''


def snapshot(db,path):
    count=0
    with db.transaction():
        db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        with path.open('wb') as output,gzip.GzipFile(filename='',fileobj=output,mode='wb',mtime=0,compresslevel=6) as compressed,db.cursor(name='wordpress_cloud_snapshot') as cursor:
            cursor.execute('SELECT origin FROM get_wordpress_live WHERE origin IS NOT NULL ORDER BY host')
            for (origin,) in cursor:
                compressed.write((origin+'\n').encode('ascii'));count+=1
        with path.open('rb') as stream:os.fsync(stream.fileno())
    with path.open('rb') as stream:sha=hashlib.file_digest(stream,'sha256').hexdigest()
    return {'format':'internet-map-wordpress-all-time-v1','domains':count,'bytes':path.stat().st_size,'sha256':sha,'generated_at':datetime.now(timezone.utc).isoformat(),'criteria':'successful HTTP 2xx, strong WP evidence, matching target host; one observed origin per canonical hostname'}


def sync(db,directory,s3=None):
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    if not db.execute("SELECT pg_try_advisory_lock(hashtext('internet-map-wordpress-s3-backup'))").fetchone()[0]:return {'state':'busy'}
    path=directory/'wordpress-all-time.txt.gz'
    try:
        source,pending,previous_sha=db.execute('SELECT source_id,pending,sha256 FROM get_wordpress_backup WHERE id=1').fetchone()
        if pending is None:
            if not db.execute('SELECT unique_hosts FROM get_wordpress_live_progress WHERE id=1').fetchone()[0]:
                db.execute("UPDATE get_wordpress_backup SET state='waiting',error=NULL,updated_at=now() WHERE id=1")
                return {'state':'waiting','domains':0}
            db.execute("UPDATE get_wordpress_backup SET state='generating',error=NULL,updated_at=now() WHERE id=1")
            temporary=path.with_suffix('.partial');metadata=snapshot(db,temporary);os.replace(temporary,path)
            if metadata['sha256']==previous_sha:
                db.execute("UPDATE get_wordpress_backup SET state='ready',error=NULL,updated_at=now() WHERE id=1")
                return {'state':'unchanged','domains':metadata['domains']}
            metadata['source_id']=str(source);pending=metadata
            db.execute("UPDATE get_wordpress_backup SET pending=%s::jsonb,state='uploading',updated_at=now() WHERE id=1",(json.dumps(pending),))
        if not path.is_file():raise ValueError('Pending WordPress snapshot is missing; retain its database record for recovery')
        with path.open('rb') as stream:actual=hashlib.file_digest(stream,'sha256').hexdigest()
        if actual!=pending['sha256']:raise ValueError('Pending WordPress snapshot hash mismatch')
        s3=s3 or client();receipt=upload(path,s3=s3)
        verified=directory/'wordpress-cloud-verified.txt.gz';verified.unlink(missing_ok=True)
        try:restore(receipt,verified,s3=s3)
        finally:verified.unlink(missing_ok=True)
        # Namespaced per durable source DB identity; a new deployment cannot
        # overwrite another deployment's all-time manifest with an empty set.
        key='internet-map/wordpress/all-time/'+str(source)+'/latest.json'
        pointer=dict(pending,receipt=receipt,storage_state='backed_up')
        body=json.dumps(pointer,sort_keys=True).encode()
        s3.put_object(Bucket=DEFAULT_BUCKET,Key=key,Body=body,ContentType='application/json',ServerSideEncryption='AES256')
        with s3.get_object(Bucket=DEFAULT_BUCKET,Key=key)['Body'] as stream:readback=stream.read(len(body)+1)
        if readback!=body:raise ValueError('WordPress latest manifest read-back mismatch')
        receipt['latest_manifest_key']=key
        db.execute("""UPDATE get_wordpress_backup SET state='ready',domains=%s,bytes=%s,sha256=%s,
            receipt=%s::jsonb,pending=NULL,error=NULL,last_success_at=now(),updated_at=now() WHERE id=1""",(pending['domains'],pending['bytes'],pending['sha256'],json.dumps(receipt)))
        return {'state':'ready','domains':pending['domains'],'bytes':pending['bytes'],'receipt':receipt}
    except Exception as error:
        # Never publish credentials or signed request details into the API row.
        db.execute("UPDATE get_wordpress_backup SET state='failed',error=%s,updated_at=now() WHERE id=1",('WordPress S3 backup failed ('+type(error).__name__+'); pending data retained for retry.',))
        raise
    finally:db.execute("SELECT pg_advisory_unlock(hashtext('internet-map-wordpress-s3-backup'))")


def main():
    import psycopg
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--directory',type=Path,default=Path('/var/lib/internet-map/wordpress-backup'));args=parser.parse_args()
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True) as db:
        db.execute(SCHEMA);result=sync(db,args.directory)
        print(json.dumps(result,default=str))


if __name__=='__main__':main()
