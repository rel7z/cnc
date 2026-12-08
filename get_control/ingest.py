"""Resumable dataset ingestion, independent of the GET execution queue."""
import csv
import gzip
import hashlib
import json
import os
from pathlib import Path
from .domain import normalize


def preview(path,kind):
    with Path(path).open(encoding='utf-8-sig',errors='replace',newline='') as stream:
        if kind=='csv':
            reader=csv.DictReader(stream)
            rows=[]
            for _,row in zip(range(10),reader):rows.append(row)
            columns=reader.fieldnames or []
            return {'columns':columns,'suggested_column':next((x for x in columns if x.lower() in ('url','domain','host')),None),'rows':rows}
        return {'columns':[],'rows':[line.strip() for _,line in zip(range(10),stream)]}


def records(path,kind,column):
    opener=gzip.open if str(path).lower().endswith('.gz') else open
    with opener(path,'rt',encoding='utf-8-sig',errors='replace',newline='') as stream:
        if kind=='csv':
            reader=csv.DictReader(stream)
            if column not in (reader.fieldnames or []):raise ValueError('Choose an existing CSV column')
            for row in reader:yield row.get(column,'')
        elif kind=='commoncrawl_vertices':
            for line in stream:
                fields=line.rstrip('\r\n').split('\t')
                # Domain-level releases may include a third num_hosts column.
                valid=len(fields) in (2,3) and fields[0].isascii() and fields[0].isdigit()
                if len(fields)==3:valid=valid and fields[2].isascii() and fields[2].isdigit()
                yield '.'.join(reversed(fields[1].rstrip('.').split('.'))) if valid else ''
        else:
            for line in stream:
                if line.strip():yield line.strip()


def commit_batch(db,dataset,values,invalid,offset,new_only=False):
    with db.transaction():
        db.execute('SELECT id FROM get_datasets WHERE id=%s FOR NO KEY UPDATE',(dataset,))
        db.execute('CREATE TEMP TABLE get_import_hosts(host text) ON COMMIT DROP')
        with db.cursor() as c:
            with c.copy('COPY get_import_hosts FROM STDIN') as copy:
                for host in values:copy.write_row((host,))
        if new_only:
            added=db.execute('''WITH fresh AS (
                INSERT INTO get_domains(host) SELECT DISTINCT host FROM get_import_hosts
                ON CONFLICT DO NOTHING RETURNING id
            ) INSERT INTO get_dataset_domains(dataset_id,domain_id)
                SELECT %s::uuid,id FROM fresh ON CONFLICT DO NOTHING''',(dataset,)).rowcount
        else:
            db.execute('INSERT INTO get_domains(host) SELECT DISTINCT host FROM get_import_hosts ON CONFLICT DO NOTHING')
            # Keep membership resolution bounded by the incoming batch. A normal
            # join can rescan and spill the entire domain catalog on every import.
            added=db.execute('''INSERT INTO get_dataset_domains(dataset_id,domain_id)
                SELECT DISTINCT %s::uuid,d.id FROM get_import_hosts i
                JOIN LATERAL (SELECT id FROM get_domains WHERE host=i.host LIMIT 1) d ON true
                ON CONFLICT DO NOTHING''',(dataset,)).rowcount
        db.execute('''UPDATE get_datasets SET valid_rows=valid_rows+%s,invalid_rows=invalid_rows+%s,
            unique_domains=unique_domains+%s,updated_at=now() WHERE id=%s''',(len(values),invalid,added,dataset))
        db.execute('INSERT INTO get_import_progress(dataset_id,record_offset) VALUES (%s,%s) ON CONFLICT(dataset_id) DO UPDATE SET record_offset=excluded.record_offset',(dataset,offset))
        return added


class ImportBusy(RuntimeError):pass


def import_file(db,dataset,path,kind,column=None):
    if kind not in ('txt','csv','legacy','commoncrawl_vertices'):raise ValueError('Unsupported import format')
    lock=db.execute('SELECT pg_try_advisory_lock(hashtext(%s))',(str(dataset),)).fetchone()[0]
    if not lock:raise ImportBusy('Dataset import already running')
    try:
        row=db.execute('SELECT record_offset FROM get_import_progress WHERE dataset_id=%s',(dataset,)).fetchone()
        offset=row[0] if row else 0
        values=[];invalid=0;current=0
        for current,value in enumerate(records(path,kind,column),1):
            if current<=offset:continue
            try:values.append(normalize(value))
            except (ValueError,UnicodeError):invalid+=1
            if len(values)+invalid>=10000:
                commit_batch(db,dataset,values,invalid,current);values=[];invalid=0
        if values or invalid:commit_batch(db,dataset,values,invalid,current)
    finally:db.execute('SELECT pg_advisory_unlock(hashtext(%s))',(str(dataset),))


def normalized_file(db,dataset,path):
    with gzip.open(path,'wt',encoding='ascii') as output:
        cursor=0
        while True:
            rows=db.execute('''SELECT m.id,d.host FROM get_dataset_domains m JOIN get_domains d ON d.id=m.domain_id
                WHERE m.dataset_id=%s AND m.id>%s ORDER BY m.id LIMIT 10000''',(dataset,cursor)).fetchall()
            if not rows:break
            output.writelines(host+'\n' for _,host in rows);cursor=rows[-1][0]


class Storage:
    def __init__(self,mode='s3',drive_client=None,evict_local=None):
        if mode not in ('s3','gdrive','local'):raise ValueError('Unsupported dataset storage')
        self.mode=mode
        self.drive_client=drive_client
        self.evict_local=(os.environ.get('GET_DATASET_EVICT_LOCAL')=='1') if evict_local is None else bool(evict_local)
    def put(self,path):
        if self.mode=='s3':
            from s3_datasets import upload
            return upload(path)
        if self.mode=='gdrive':
            from gdrive_lake import upload_dataset_to_drive
            return upload_dataset_to_drive(path,client=self.drive_client)
        path=Path(path)
        with path.open('rb') as stream:digest=hashlib.file_digest(stream,'sha256').hexdigest()
        return {'key':str(path.resolve()),'sha256':digest,'bytes':path.stat().st_size,'local':True}


def finish_dataset(db,dataset,storage):
    row=db.execute('SELECT state,source_type,source_config FROM get_datasets WHERE id=%s',(dataset,)).fetchone()
    if not row or row[0] not in ('importing','failed'):return
    _,kind,config=row
    source=Path(config['local_path'])
    try:
        raw=config.get('raw_receipt')
        if not raw:
            raw=storage.put(source);config['raw_receipt']=raw
            db.execute('UPDATE get_datasets SET source_uri=%s,source_sha256=%s,source_config=%s::jsonb WHERE id=%s',(raw['key'],raw['sha256'],json.dumps(config),dataset))
        import_file(db,dataset,source,kind,config.get('column'))
        normalized=source.with_name('normalized-'+str(dataset)+'.txt.gz')
        normalized_file(db,dataset,normalized)
        config['normalized_receipt']=storage.put(normalized)
        if getattr(storage,'evict_local',False) and storage.mode in ('s3','gdrive'):
            normalized.unlink(missing_ok=True)
            source.unlink(missing_ok=True)
            config['local_evicted']=True
        db.execute("UPDATE get_datasets SET state='ready',source_config=%s::jsonb,error=NULL,updated_at=now() WHERE id=%s",(json.dumps(config),dataset))
    except ImportBusy:
        return  # Another importer owns this dataset; contention is not failure.
    except Exception as error:
        db.execute("UPDATE get_datasets SET state='failed',error=%s,updated_at=now() WHERE id=%s",(type(error).__name__+': '+str(error)[:250],dataset))
        raise
