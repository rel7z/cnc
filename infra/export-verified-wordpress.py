"""Create an audited, domains-only snapshot from live Common Crawl WordPress results."""
import argparse
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import pwd
import sys
from urllib.parse import urlsplit
from uuid import UUID, uuid4


class InsufficientVerifiedDomains(RuntimeError):
    pass


def snapshot(db, run, dataset, destination, target=500000):
    from get_control.domain import normalize
    run, dataset = UUID(str(run)), UUID(str(dataset))
    if type(target) is not int or not 1 <= target <= 10000000:
        raise ValueError('Invalid snapshot size')
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name('.'+destination.name+'.'+uuid4().hex+'.partial')
    count = 0
    seen = set()
    earliest = latest = None
    try:
        with db.transaction():
            db.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            row = db.execute('''SELECT d.state,d.source_config,d.source_sha256 FROM get_datasets d
                JOIN get_run_datasets rd ON rd.dataset_id=d.id AND rd.run_id=%s WHERE d.id=%s''', (run, dataset)).fetchone()
            if not row or row[0] != 'ready':
                raise ValueError('Expected a ready dataset linked to this run')
            config = row[1]
            source = urlsplit(config.get('source_url', ''))
            if source.scheme != 'https' or source.hostname != 'data.commoncrawl.org' or not source.path.startswith('/projects/hyperlinkgraph/') or not source.path.endswith('domain-vertices.txt.gz'):
                raise ValueError('Expected an official Common Crawl domain source')
            plain_sha = hashlib.sha256()
            with temporary.open('xb') as output, gzip.GzipFile(filename='',fileobj=output,mode='wb',mtime=0,compresslevel=6) as compressed, db.cursor(name='verified_wp_snapshot') as cursor:
                cursor.execute('''SELECT substring(lower(r.final_url) from '^https?://([^/:?#]+)') AS host,
                    min(r.observed_at),max(r.observed_at)
                    FROM get_results r JOIN get_tasks t ON t.id=r.task_id
                    JOIN get_dataset_domains m ON m.dataset_id=t.dataset_id AND m.domain_id=t.domain_id
                    WHERE t.run_id=%s AND t.dataset_id=%s AND t.state='done'
                    AND r.outcome='http_response' AND r.status_code BETWEEN 100 AND 599 AND r.cms->>'name'='wordpress'
                    AND r.cms->>'verdict'='verified' AND r.final_url~'^https?://'
                    AND jsonb_typeof(r.cms->'evidence')='array'
                    AND ((r.cms->'evidence') ? 'WordPress generator metadata'
                        OR ((r.cms->'evidence') ? 'wp-content resource' AND (r.cms->'evidence') ? 'wp-includes resource'))
                    GROUP BY host ORDER BY host''', (run, dataset))
                for host, first, last in cursor:
                    if not isinstance(host,str):continue
                    try: canonical = normalize(host)
                    except (ValueError, TypeError): continue
                    if canonical in seen:continue
                    seen.add(canonical)
                    line = (canonical+'\n').encode('ascii')
                    compressed.write(line);plain_sha.update(line);count += 1
                    earliest = min(earliest, first) if earliest else first
                    latest = max(latest, last) if latest else last
                    if count == target: break
            if count != target:
                raise InsufficientVerifiedDomains(f'Only {count} unique verified WordPress domains; need {target}')
        with temporary.open('rb') as stream: os.fsync(stream.fileno())
        os.replace(temporary, destination)
        return {'format':'internet-map-verified-wordpress-v1','domains':count,'run_id':str(run),'dataset_id':str(dataset),
                'source_url':config['source_url'],'source_sha256':row[2],'source_receipt':config.get('raw_receipt'),
                'uncompressed_sha256':plain_sha.hexdigest(),'observed_from':earliest.isoformat(),'observed_through':latest.isoformat(),
                'created_at':datetime.now(timezone.utc).isoformat(),'criteria':'same run and source membership; done task; HTTP response; wordpress CMS; verified verdict with generator or paired asset evidence; unique canonical final hostname'}
    finally: temporary.unlink(missing_ok=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',required=True,type=UUID)
    parser.add_argument('--dataset',required=True,type=UUID)
    parser.add_argument('--target',type=int,default=500000)
    parser.add_argument('--directory',type=Path,required=True)
    args=parser.parse_args()
    if os.geteuid()==0:
        for line in Path('/etc/internet-map/control.env').read_text().splitlines():
            if '=' in line:
                key,value=line.split('=',1);os.environ[key]=value.strip(chr(34))
        user=pwd.getpwnam('internet-map');os.setgroups([]);os.setgid(user.pw_gid);os.setuid(user.pw_uid)
    sys.path.insert(0,'/opt/internet-map')
    import psycopg
    from s3_datasets import upload
    destination=args.directory/'wordpress-verified-commoncrawl.txt.gz'
    with psycopg.connect(os.environ['GET_DATABASE_URL'],autocommit=True) as db:
        report=snapshot(db,args.run,args.dataset,destination,args.target)
    digest=hashlib.sha256();lines=0
    with gzip.open(destination,'rb') as stream:
        for line in stream:digest.update(line);lines+=1
    if lines!=report['domains'] or digest.hexdigest()!=report['uncompressed_sha256']:
        raise RuntimeError('Compressed snapshot verification failed')
    report['s3_receipt']=upload(destination)
    audit=args.directory/'wordpress-verified-commoncrawl.audit.json'
    audit.write_text(json.dumps(report,indent=2)+'\n')
    audit_receipt=upload(audit)
    print(json.dumps({'domains':report['domains'],'data_receipt':report['s3_receipt'],'audit_receipt':audit_receipt}),flush=True)


if __name__=='__main__':main()
