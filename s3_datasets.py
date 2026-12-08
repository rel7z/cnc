"""Content-addressed S3 dataset storage with verified upload receipts."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile

DEFAULT_BUCKET='remotionlambda-datasets-web'
DEFAULT_REGION='us-east-2'


def client():
    import boto3
    from botocore.config import Config
    return boto3.client('s3',region_name=os.environ.get('DATASET_S3_REGION',DEFAULT_REGION),
        aws_access_key_id=os.environ.get('AWS_ACCESS_KEY_ID') or os.environ.get('REMOTION_AWS_ACCESS_KEY_ID'),
        aws_secret_access_key=os.environ.get('AWS_SECRET_ACCESS_KEY') or os.environ.get('REMOTION_AWS_SECRET_ACCESS_KEY'),
        aws_session_token=os.environ.get('AWS_SESSION_TOKEN'),
        config=Config(connect_timeout=5,read_timeout=20,retries={'max_attempts':2}))


def upload(path,s3=None,bucket=DEFAULT_BUCKET,prefix='internet-map/datasets',progress=None):
    path=Path(path)
    if not path.is_file():raise ValueError('Expected a dataset file')
    before=path.stat()
    digest=hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda:stream.read(8*1024*1024),b''):digest.update(block)
    sha=digest.hexdigest()
    key=prefix.strip('/')+'/'+sha+'/'+path.name
    if not key.startswith('internet-map/datasets/'):
        raise ValueError('Dataset prefix must stay inside internet-map/datasets/')
    s3=s3 or client()
    from boto3.s3.transfer import TransferConfig
    s3.upload_file(str(path),bucket,key,
        ExtraArgs={'Metadata':{'sha256':sha},'ChecksumAlgorithm':'SHA256','ServerSideEncryption':'AES256'},
        **({'Callback':lambda transferred:progress()} if progress else {}),
        Config=TransferConfig(multipart_threshold=64*1024*1024,multipart_chunksize=64*1024*1024,max_concurrency=4))
    after=path.stat()
    if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):
        raise RuntimeError('Source changed during upload; no receipt published')
    remote=s3.head_object(Bucket=bucket,Key=key,ChecksumMode='ENABLED')
    if remote['ContentLength']!=before.st_size or remote.get('Metadata',{}).get('sha256')!=sha:
        raise RuntimeError('S3 verification failed')
    receipt={'format':'internet-map-dataset-v1','bucket':bucket,'key':key,
             'sha256':sha,'bytes':before.st_size,'version_id':remote.get('VersionId'),
             's3_checksum_sha256':remote.get('ChecksumSHA256')}
    manifest_key=key+'.manifest.json'
    payload=json.dumps(receipt,sort_keys=True).encode()
    s3.put_object(Bucket=bucket,Key=manifest_key,Body=payload,ContentType='application/json',ServerSideEncryption='AES256')
    if s3.get_object(Bucket=bucket,Key=manifest_key)['Body'].read()!=payload:
        raise RuntimeError('S3 manifest read-back mismatch')
    return dict(receipt,manifest_key=manifest_key)


def restore(receipt,path,s3=None,progress=None):
    s3=s3 or client()
    path=Path(path)
    if path.exists():raise ValueError('Restore destination already exists')
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.'+path.name+'-',suffix='.partial',dir=path.parent);temp=Path(name)
    try:
        with os.fdopen(fd,'wb') as output:
            args={'Bucket':receipt['bucket'],'Key':receipt['key']}
            if receipt.get('version_id'):args['VersionId']=receipt['version_id']
            response=s3.get_object(**args)
            digest=hashlib.sha256();size=0
            with response['Body'] as stream:
                for block in iter(lambda:stream.read(8*1024*1024),b''):
                    if progress:progress()
                    size+=len(block)
                    if size>receipt['bytes']:raise RuntimeError('S3 object exceeds manifest size')
                    output.write(block);digest.update(block)
            if size!=receipt['bytes'] or digest.hexdigest()!=receipt['sha256']:
                raise RuntimeError('Restored dataset checksum mismatch; destination not published')
            output.flush();os.fsync(output.fileno())
        # Hard-link publication refuses concurrent overwrites as well.
        os.link(temp,path)
    finally:temp.unlink(missing_ok=True)
    return path


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='action',required=True)
    u=sub.add_parser('upload');u.add_argument('files',type=Path,nargs='+')
    u.add_argument('--bucket',default=DEFAULT_BUCKET)
    r=sub.add_parser('restore');r.add_argument('receipt',type=Path);r.add_argument('destination',type=Path)
    a=p.parse_args()
    if a.action=='upload':
        for file in a.files:print(json.dumps(upload(file,bucket=a.bucket)),flush=True)
    else:print(restore(json.loads(a.receipt.read_text()),a.destination))
