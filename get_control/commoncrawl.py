"""Official Common Crawl URL-index ingestion, without website requests or WARC downloads."""
import gzip
import hashlib
import json
from pathlib import Path
import re
from urllib.request import urlopen
from .domain import normalize
from .ingest import commit_batch,normalized_file

COLLECTION=re.compile(r'CC-MAIN-\d{4}-\d{2}')
PART=re.compile(r'cc-index/table/cc-main/warc/crawl=(CC-MAIN-\d{4}-\d{2})/subset=(warc|crawldiagnostics|robotstxt)/[A-Za-z0-9_.-]+\.parquet')

def collections():
    with urlopen('https://index.commoncrawl.org/collinfo.json',timeout=30) as response:
        data=response.read(4*1024*1024)
    return [{'id':r['id'],'name':r.get('name',r['id'])} for r in json.loads(data) if COLLECTION.fullmatch(r.get('id',''))]


def manifest(collection):
    if not COLLECTION.fullmatch(collection):raise ValueError('Invalid Common Crawl collection')
    url=f'https://data.commoncrawl.org/crawl-data/{collection}/cc-index-table.paths.gz'
    with urlopen(url,timeout=60) as response:raw=response.read(4*1024*1024)
    text=gzip.decompress(raw)
    if len(text)>16*1024*1024:raise ValueError('Oversized index manifest')
    paths=[]
    for line in text.decode('ascii').splitlines():
        match=PART.fullmatch(line)
        if not match or match[1]!=collection:raise ValueError('Invalid index partition in official manifest')
        if match[2]=="warc":paths.append(line)
    if not paths:raise ValueError('Empty index manifest')
    return {'collection':collection,'manifest_url':url,'manifest_sha256':hashlib.sha256(raw).hexdigest(),'paths':paths}


def finish(db,dataset,storage,data_dir):
    import duckdb
    row=db.execute('SELECT source_config FROM get_datasets WHERE id=%s',(dataset,)).fetchone()
    config=row[0]
    locked=db.execute('SELECT pg_try_advisory_lock(hashtext(%s))',(str(dataset),)).fetchone()[0]
    if not locked:return
    try:
        if 'paths' not in config:
            config.update(manifest(config['collection']))
            if config.get('max_parts'):config['paths']=config['paths'][:int(config['max_parts'])]
            source=Path(data_dir)/(str(dataset)+'-commoncrawl.json')
            source.write_text(json.dumps(config,sort_keys=True))
            config['raw_receipt']=storage.put(source)
            db.execute('UPDATE get_datasets SET source_uri=%s,source_sha256=%s,source_config=%s::jsonb WHERE id=%s',
                       (config['raw_receipt']['key'],config['raw_receipt']['sha256'],json.dumps(config),dataset))
        progress=db.execute('SELECT record_offset,config FROM get_import_progress WHERE dataset_id=%s',(dataset,)).fetchone()
        total=progress[0] if progress else 0;position=progress[1] if progress else {}
        start=int(position.get('part',0));offset=int(position.get('row',0))
        with duckdb.connect(config={'memory_limit':'512MB','threads':'2'}) as reader:
            reader.execute('INSTALL httpfs');reader.execute('LOAD httpfs')
            for part in range(start,len(config['paths'])):
                reader.execute('SELECT url_host_name FROM read_parquet(?) WHERE url_host_name IS NOT NULL OFFSET ?',
                               ('https://data.commoncrawl.org/'+config['paths'][part],offset))
                while rows:=reader.fetchmany(10000):
                    values=[];invalid=0
                    for (value,) in rows:
                        try:values.append(normalize(value))
                        except (ValueError,UnicodeError):invalid+=1
                    total+=len(rows);offset+=len(rows)
                    with db.transaction():
                        commit_batch(db,dataset,values,invalid,total)
                        db.execute('UPDATE get_import_progress SET config=%s::jsonb WHERE dataset_id=%s',(json.dumps({'part':part,'row':offset,'total_parts':len(config['paths'])}),dataset))
                offset=0
                db.execute('''INSERT INTO get_import_progress(dataset_id,record_offset,config) VALUES (%s,%s,%s::jsonb)
                    ON CONFLICT(dataset_id) DO UPDATE SET record_offset=excluded.record_offset,config=excluded.config''',
                    (dataset,total,json.dumps({'part':part+1,'row':0,'total_parts':len(config['paths'])})))
        normalized=Path(data_dir)/('normalized-'+str(dataset)+'.txt.gz')
        normalized_file(db,dataset,normalized)
        config['normalized_receipt']=storage.put(normalized)
        db.execute("UPDATE get_datasets SET state='ready',source_config=%s::jsonb,error=NULL,updated_at=now() WHERE id=%s",(json.dumps(config),dataset))
    except Exception as error:
        db.execute("UPDATE get_datasets SET state='failed',error=%s,updated_at=now() WHERE id=%s",(type(error).__name__+': '+str(error)[:250],dataset))
        raise
    finally:db.execute('SELECT pg_advisory_unlock(hashtext(%s))',(str(dataset),))
