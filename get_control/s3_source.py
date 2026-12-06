"""Browse and restore existing private S3 dataset objects into the shared catalog."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from uuid import UUID,uuid4
from s3_datasets import DEFAULT_BUCKET,DEFAULT_REGION,client,restore
from .ingest import import_file

PREFIX='internet-map/datasets/'
MAX_BYTES=64*1024**3


def key_format(key):
    if not isinstance(key,str) or not key.startswith(PREFIX) or any(ord(c)<32 for c in key):raise ValueError('Invalid dataset object key')
    pieces=key[len(PREFIX):].split('/')
    if len(pieces)!=2 or not re.fullmatch('[a-f0-9]{64}',pieces[0]):raise ValueError('Expected a content-addressed dataset object')
    name=pieces[1].lower()
    if re.search(r'(^|-)domain-vertices\.txt(\.gz)?$',name):return 'commoncrawl_vertices','.txt.gz' if name.endswith('.gz') else '.txt'
    for suffix,kind in [('.csv.gz','csv'),('.txt.gz','txt'),('.csv','csv'),('.txt','txt')]:
        if name.endswith(suffix):return kind,suffix
    raise ValueError('Only TXT, CSV, TXT.gz and CSV.gz dataset objects are supported')


def list_objects(cursor=None,s3=None):
    if cursor is not None and (not isinstance(cursor,str) or len(cursor)>4096):raise ValueError('Invalid AWS page cursor')
    args={'Bucket':DEFAULT_BUCKET,'Prefix':PREFIX,'MaxKeys':1000}
    if cursor:args['ContinuationToken']=cursor
    response=(s3 or client()).list_objects_v2(**args);items=[]
    for obj in response.get('Contents',[]):
        try:kind,suffix=key_format(obj['Key'])
        except ValueError:continue
        items.append({'key':obj['Key'],'name':obj['Key'].rsplit('/',1)[-1],'bytes':obj['Size'],'format':kind,'compressed':suffix.endswith('.gz'),
                      'last_modified':str(obj.get('LastModified',''))})
    return {'bucket':DEFAULT_BUCKET,'region':os.environ.get('DATASET_S3_REGION',DEFAULT_REGION),'items':items,'next_cursor':response.get('NextContinuationToken')}


def manifest(key,s3=None):
    kind,suffix=key_format(key);s3=s3 or client()
    response=s3.get_object(Bucket=DEFAULT_BUCKET,Key=key+'.manifest.json')
    with response['Body'] as stream:raw=stream.read(65537)
    if len(raw)>65536:raise ValueError('Oversized dataset manifest')
    data=json.loads(raw)
    if not isinstance(data,dict) or data.get('format')!='internet-map-dataset-v1' or data.get('bucket')!=DEFAULT_BUCKET or data.get('key')!=key:
        raise ValueError('Dataset manifest identity mismatch')
    if data.get('sha256')!=key[len(PREFIX):].split('/',1)[0]:raise ValueError('Dataset manifest SHA-256 mismatch')
    if type(data.get('bytes')) is not int or not 0<=data['bytes']<=MAX_BYTES:raise ValueError('Dataset exceeds the 64 GiB import limit')
    version=data.get('version_id')
    if version is not None and (not isinstance(version,str) or len(version)>1024):raise ValueError('Invalid object version')
    args={'Bucket':DEFAULT_BUCKET,'Key':key,'ChecksumMode':'ENABLED'}
    if version:args['VersionId']=version
    remote=s3.head_object(**args)
    if remote['ContentLength']!=data['bytes'] or remote.get('Metadata',{}).get('sha256')!=data['sha256']:
        raise ValueError('Dataset object does not match its verified manifest')
    receipt={k:data.get(k) for k in ('format','bucket','key','sha256','bytes','version_id','s3_checksum_sha256')}
    receipt['manifest_key']=key+'.manifest.json'
    return receipt,kind,suffix


def register(db,key,column=None,name=None,s3=None,verified=None):
    receipt,kind,suffix=verified if verified is not None else manifest(key,s3)
    if receipt['key']!=key:raise ValueError('Dataset identity changed during registration')
    if kind=='csv' and (not isinstance(column,str) or not column.strip() or len(column)>200):raise ValueError('Specify the CSV domain column')
    if kind!='csv':column=None
    if name is not None and (not isinstance(name,str) or not name.strip() or len(name)>200):raise ValueError('Invalid dataset name')
    uri='s3://'+DEFAULT_BUCKET+'/'+key
    with db.transaction():
        db.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('s3-import:'+uri+str(column),))
        existing=db.execute('''SELECT id,state,source_type FROM get_datasets WHERE state!='archived'
            AND (state IN ('ready','importing') OR source_type='s3')
            AND (coalesce(source_config->>'column','')=%s)
            AND ((source_uri=%s AND source_sha256=%s)
                OR (source_config->'raw_receipt'->>'bucket'=%s AND source_config->'raw_receipt'->>'key'=%s AND source_config->'raw_receipt'->>'sha256'=%s)
                OR (source_config->'normalized_receipt'->>'bucket'=%s AND source_config->'normalized_receipt'->>'key'=%s AND source_config->'normalized_receipt'->>'sha256'=%s))
            ORDER BY CASE WHEN state='ready' THEN 0 ELSE 1 END,created_at LIMIT 1''',
            (column or '',uri,receipt['sha256'],DEFAULT_BUCKET,key,receipt['sha256'],DEFAULT_BUCKET,key,receipt['sha256'])).fetchone()
        if existing:
            if existing[1]=='failed':db.execute("UPDATE get_datasets SET state='importing',error=NULL WHERE id=%s",(existing[0],))
            return {'id':str(existing[0]),'state':'importing' if existing[1]=='failed' else existing[1],'existing':True}
        ident=uuid4();config={'provider':'aws_s3','s3_receipt':receipt,'raw_receipt':receipt,'import_format':kind,'suffix':suffix,'column':column,'scan_after_import':False}
        db.execute("INSERT INTO get_datasets(id,name,source_type,state,source_uri,source_sha256,source_config) VALUES (%s,%s,'s3','importing',%s,%s,%s::jsonb)",
                   (ident,name or key.rsplit('/',1)[-1],uri,receipt['sha256'],json.dumps(config)))
    return {'id':str(ident),'state':'importing','existing':False}


def finish(db,dataset,data_dir,s3=None):
    dataset=UUID(str(dataset));s3=s3 or client()
    if not db.execute('SELECT pg_try_advisory_lock(hashtext(%s))',(str(dataset),)).fetchone()[0]:return
    try:
        row=db.execute("SELECT state,source_config FROM get_datasets WHERE id=%s AND source_type='s3'",(dataset,)).fetchone()
        if not row or row[0] not in ('importing','failed'):return
        config=row[1];receipt=config['s3_receipt'];path=Path(data_dir)/('s3-'+str(dataset)+config['suffix'])
        if path.is_symlink():raise ValueError('Invalid restore destination')
        if path.exists():
            with path.open('rb') as stream:valid=path.stat().st_size==receipt['bytes'] and hashlib.file_digest(stream,'sha256').hexdigest()==receipt['sha256']
            if not valid:raise ValueError('Existing restored source failed checksum verification')
        else:
            if shutil.disk_usage(path.parent).free<receipt['bytes']+64*1024**2:raise ValueError('Insufficient disk space to restore this dataset')
            restore(receipt,path,s3)
        config['local_path']=str(path)
        db.execute('UPDATE get_datasets SET source_config=%s::jsonb WHERE id=%s',(json.dumps(config),dataset))
        import_file(db,dataset,path,config['import_format'],config.get('column'))
        # The source already has a verified S3 receipt; do not upload a duplicate.
        db.execute("UPDATE get_datasets SET state='ready',error=NULL,updated_at=now() WHERE id=%s",(dataset,))
    except Exception as error:
        code=getattr(error,'response',{}).get('Error',{}).get('Code')
        message='AWS dataset access failed ('+str(code)+')' if code else type(error).__name__+': '+str(error)[:200]
        db.execute("UPDATE get_datasets SET state='failed',error=%s,updated_at=now() WHERE id=%s",(message,dataset));raise
    finally:db.execute('SELECT pg_advisory_unlock(hashtext(%s))',(str(dataset),))
