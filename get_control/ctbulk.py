"""Collect a 10–50M-domain dataset from public RFC 6962 CT log snapshots, without scans."""
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import time
import urllib.error
from urllib.parse import urlencode
from urllib.request import Request,build_opener
from uuid import UUID,uuid4
from .crtsh import NoRedirect
from .domain import normalize

LOG_LIST='https://www.gstatic.com/ct/log_list/v3/all_logs_list.json'
MAX_BODY=8*1024*1024
PAGE_SIZE=256


def get_json(url):
    for attempt in range(4):
        try:
            with build_opener(NoRedirect()).open(Request(url,headers={'User-Agent':'InternetMap/CT-dataset-collector','Accept':'application/json'}),timeout=45) as response:
                raw=response.read(MAX_BODY+1)
            if len(raw)>MAX_BODY:raise ValueError('CT response exceeds 8 MiB')
            return json.loads(raw)
        except urllib.error.HTTPError as error:
            code=error.code;retry=error.headers.get('Retry-After','') if error.headers else '';error.close()
            if code not in (429,502,503,504) or attempt==3:raise
            time.sleep(min(300,max(1,int(retry))) if retry.isdigit() else 2**(attempt+1))


def known_logs():
    data=get_json(LOG_LIST);logs=[]
    for operator in data.get('operators',[]):
        for log in operator.get('logs',[]):
            url=log.get('url','');state=log.get('state',{})
            if url.startswith('https://') and 'rejected' not in state:
                logs.append({'url':url.rstrip('/')+'/','name':log.get('description',url),'operator':operator.get('name','')})
    if not logs:raise ValueError('Official log list has no RFC 6962 sources')
    return logs


def certificate_names(entry):
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    leaf=base64.b64decode(entry['leaf_input'],validate=True)
    if len(leaf)<12 or leaf[:2]!=b'\x00\x00':raise ValueError('Unsupported CT leaf')
    kind=int.from_bytes(leaf[10:12],'big')
    if kind==0:encoded=leaf[12:]
    elif kind==1:encoded=base64.b64decode(entry['extra_data'],validate=True)
    else:raise ValueError('Unsupported CT entry type')
    if len(encoded)<3:raise ValueError('Truncated certificate length')
    size=int.from_bytes(encoded[:3],'big')
    if not size or len(encoded)<size+3:raise ValueError('Truncated certificate')
    certificate=x509.load_der_x509_certificate(encoded[3:3+size])
    try:values=certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound:values=[attribute.value for attribute in certificate.subject.get_attributes_for_oid(NameOID.COMMON_NAME)]
    names=set()
    for value in values:
        value=value.strip()
        if value.startswith('*.'):value=value[2:]
        if any(c in value for c in '/*:@?#\\'):continue
        try:names.add(normalize(value))
        except (ValueError,UnicodeError):continue
    return names


class Client:
    def head(self,url):
        head=get_json(url+'ct/v1/get-sth')
        if type(head.get('tree_size')) is not int or head['tree_size']<0:raise ValueError('Invalid CT tree size')
        return head
    def entries(self,url,start,end):
        result=get_json(url+'ct/v1/get-entries?'+urlencode({'start':start,'end':end}))
        entries=result.get('entries')
        if not isinstance(entries,list) or not entries or len(entries)>end-start+1:raise ValueError('Invalid or empty CT page before snapshot end')
        return entries


def create(db,target=10000000,urls=None,available=None):
    if type(target) is not int or not 10000000<=target<=50000000:raise ValueError('Select 10..50 million unique domains')
    available=known_logs() if available is None else available;allowed={log['url'] for log in available}
    if urls is None:
        urls=[];operators=set()
        for log in available:
            if log['operator'] not in operators:
                urls.append(log['url']);operators.add(log['operator'])
            if len(urls)==4:break
    if not isinstance(urls,list) or not 1<=len(urls)<=16 or any(not isinstance(url,str) for url in urls):raise ValueError('Choose 1..16 approved log URLs')
    urls=list(dict.fromkeys(url.rstrip('/')+'/' for url in urls))
    if any(url not in allowed for url in urls):raise ValueError('Log URL must appear in the official CT log list')
    ident=uuid4();config={'provider':'ct-logs','target_domains':target,'logs':urls,'log_list_url':LOG_LIST,'content':'domains-only','new_only':True,'scan_after_import':False,'checkpoint_every_domains':1000000,'backup_domains':0}
    db.execute("INSERT INTO get_datasets(id,name,source_type,state,source_config) VALUES (%s,%s,'ctlog','importing',%s::jsonb)",(ident,'Bulk CT · '+str(target)+' new domains',json.dumps(config)))
    return {'id':str(ident),'state':'importing','target_domains':target,'logs':urls,'scan_after_import':False}


def save_progress(db,dataset,progress,byte_offset):
    db.execute('''INSERT INTO get_import_progress(dataset_id,byte_offset,record_offset,config) VALUES (%s,%s,%s,%s::jsonb)
        ON CONFLICT(dataset_id) DO UPDATE SET byte_offset=excluded.byte_offset,record_offset=excluded.record_offset,config=excluded.config''',
        (dataset,byte_offset,progress['entries_processed'],json.dumps(progress)))


def extend(db,dataset,urls,available):
    if not isinstance(urls,list) or not urls or any(not isinstance(url,str) for url in urls):raise ValueError('Choose additional approved CT logs')
    urls=[url.rstrip('/')+'/' for url in urls];allowed={log['url'] for log in available}
    if any(url not in allowed for url in urls):raise ValueError('Log URL must appear in the official CT log list')
    with db.transaction():
        row=db.execute("SELECT source_config FROM get_datasets WHERE id=%s AND source_type='ctlog' AND state='failed' FOR UPDATE",(dataset,)).fetchone()
        if not row:raise ValueError('Only failed CT acquisitions can append sources')
        config=row[0];config['logs']=list(dict.fromkeys(config['logs']+urls))
        if len(config['logs'])>16:raise ValueError('At most 16 logs per acquisition')
        db.execute('UPDATE get_datasets SET source_config=%s::jsonb WHERE id=%s',(json.dumps(config),dataset))
    return config


def commit_page(db,dataset,names,target,progress,path,committed_bytes):
    # File first, then database commit: resume truncates any uncommitted suffix.
    with db.transaction():
        count=db.execute('SELECT unique_domains FROM get_datasets WHERE id=%s FOR NO KEY UPDATE',(dataset,)).fetchone()[0]
        db.execute('CREATE TEMP TABLE ct_candidates(host text) ON COMMIT DROP')
        with db.cursor() as cursor:
            with cursor.copy('COPY ct_candidates FROM STDIN') as copy:
                for name in sorted(set(names)):copy.write_row((name,))
        added=db.execute('''WITH fresh AS (
            INSERT INTO get_domains(host)
            SELECT i.host FROM ct_candidates i LEFT JOIN LATERAL
                (SELECT id FROM get_domains WHERE host=i.host LIMIT 1) known ON true
            WHERE known.id IS NULL ORDER BY i.host LIMIT %s ON CONFLICT DO NOTHING RETURNING id,host
        ), linked AS (
            INSERT INTO get_dataset_domains(dataset_id,domain_id) SELECT %s::uuid,id FROM fresh RETURNING domain_id
        ) SELECT f.host FROM fresh f JOIN linked l ON l.domain_id=f.id ORDER BY f.host''',(max(0,target-count),dataset)).fetchall()
        with Path(path).open('r+b') as output:
            output.truncate(committed_bytes);output.seek(committed_bytes)
            if added:
                with gzip.GzipFile(filename='',fileobj=output,mode='wb',mtime=0,compresslevel=6) as compressed:
                    for (host,) in added:compressed.write((host+'\n').encode('ascii'))
            output.flush();os.fsync(output.fileno());size=output.tell()
        db.execute('''UPDATE get_datasets SET valid_rows=valid_rows+%s,invalid_rows=%s,
            unique_domains=unique_domains+%s,updated_at=now() WHERE id=%s''',(len(names),progress['invalid_entries'],len(added),dataset))
        save_progress(db,dataset,progress,size)
    return count+len(added),size


def remove_checkpoint(storage,receipt,dataset,keep_key):
    if getattr(storage,'mode',None)!='s3' or not receipt or receipt['key']==keep_key:return
    key=receipt['key']
    if not key.startswith('internet-map/datasets/') or not key.endswith('/normalized-'+str(dataset)+'.txt.gz'):raise ValueError('Unexpected CT checkpoint namespace')
    from s3_datasets import client
    client().delete_object(Bucket=receipt['bucket'],Key=key)


def backup_checkpoint(db,dataset,config,storage,path,count):
    previous=config.get('partial_receipt')
    receipt=storage.put(path);config.update(partial_receipt=receipt,backup_domains=count)
    db.execute('UPDATE get_datasets SET source_config=%s::jsonb WHERE id=%s',(json.dumps(config),dataset))
    try:remove_checkpoint(storage,previous,dataset,receipt['key'])
    except Exception:
        config.setdefault('checkpoint_cleanup_pending',[]).append(previous)
        db.execute('UPDATE get_datasets SET source_config=%s::jsonb WHERE id=%s',(json.dumps(config),dataset))


def finish(db,dataset,storage,data_dir,client=None,extract=certificate_names):
    dataset=UUID(str(dataset));client=client or Client()
    if not db.execute('SELECT pg_try_advisory_lock(hashtext(%s))',(str(dataset),)).fetchone()[0]:return
    try:
        row=db.execute("SELECT state,source_config,unique_domains FROM get_datasets WHERE id=%s AND source_type='ctlog'",(dataset,)).fetchone()
        if not row or row[0] not in ('importing','failed'):return
        config=row[1];target=config['target_domains'];count=row[2]
        checkpoint=db.execute('SELECT byte_offset,config FROM get_import_progress WHERE dataset_id=%s',(dataset,)).fetchone()
        size,progress=checkpoint if checkpoint else (0,{'log_index':0,'next_index':0,'heads':[],'entries_processed':0,'invalid_entries':0})
        path=Path(data_dir)/('normalized-'+str(dataset)+'.txt.gz')
        if not path.exists():
            if size:raise RuntimeError('Committed CT dataset file is missing')
            path.touch()
        if path.stat().st_size<size:raise RuntimeError('Committed CT dataset file is truncated')
        with path.open('r+b') as output:output.truncate(size)
        while count<target:
            index=progress['log_index']
            if index>=len(config['logs']):raise RuntimeError(f'CT snapshots exhausted at {count} new domains; target {target} not reached')
            url=config['logs'][index]
            if index>=len(progress['heads']):
                progress['heads'].append(client.head(url));save_progress(db,dataset,progress,size)
            upper=progress['heads'][index]['tree_size'];start=progress['next_index']
            if start>=upper:
                progress.update(log_index=index+1,next_index=0);save_progress(db,dataset,progress,size);continue
            entries=client.entries(url,start,min(start+PAGE_SIZE-1,upper-1));names=set()
            for entry in entries:
                try:names.update(extract(entry))
                except (ImportError,MemoryError,OSError):raise
                except Exception:progress['invalid_entries']+=1
                if len(names)>100000:raise ValueError('CT page exceeds 100,000 domain names')
            # Advance by returned entries, not requested page size (RFC 6962).
            progress['next_index']+=len(entries);progress['entries_processed']+=len(entries)
            count,size=commit_page(db,dataset,names,target,progress,path,size)
            if count-config.get('backup_domains',0)>=config.get('checkpoint_every_domains',1000000):
                backup_checkpoint(db,dataset,config,storage,path,count)
        digest=hashlib.sha256();verified_count=0
        with gzip.open(path,'rb') as source:
            for line in source:digest.update(line);verified_count+=1
        if verified_count!=count:raise RuntimeError('CT file count differs from committed catalog membership')
        receipt=storage.put(path);previous=config.pop('partial_receipt',None)
        config.update(raw_receipt=receipt,normalized_receipt=receipt,uncompressed_sha256=digest.hexdigest(),snapshot_heads=progress['heads'],backup_domains=count)
        try:remove_checkpoint(storage,previous,dataset,receipt['key'])
        except Exception:config.setdefault('checkpoint_cleanup_pending',[]).append(previous)
        provenance=Path(data_dir)/(str(dataset)+'-ct-provenance.json');provenance.write_text(json.dumps(config,indent=2)+'\n');config['provenance_receipt']=storage.put(provenance)
        db.execute("UPDATE get_datasets SET state='ready',source_uri=%s,source_sha256=%s,source_config=%s::jsonb,error=NULL,updated_at=now() WHERE id=%s",(receipt['key'],receipt['sha256'],json.dumps(config),dataset))
    except Exception as error:
        db.execute("UPDATE get_datasets SET state='failed',error=%s,updated_at=now() WHERE id=%s",(type(error).__name__+': '+str(error)[:250],dataset));raise
    finally:db.execute('SELECT pg_advisory_unlock(hashtext(%s))',(str(dataset),))
