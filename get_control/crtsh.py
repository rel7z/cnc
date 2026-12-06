"""Bounded, cached Certificate Transparency expansion using the existing domain catalog."""
import hashlib
import json
from pathlib import Path
import time
import urllib.error
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from uuid import UUID, uuid4
from .domain import normalize
from .ingest import commit_batch, normalized_file

MAX_BYTES=8*1024*1024
MAX_NAMES=100000


def names_from_json(raw,seed):
    seed=normalize(seed)
    if len(raw)>MAX_BYTES:raise ValueError('crt.sh response exceeds 8 MiB')
    records=json.loads(raw)
    if not isinstance(records,list) or any(not isinstance(row,dict) for row in records):raise ValueError('Expected crt.sh JSON array')
    names=set();invalid=outside=0
    for row in records:
        for field in ('name_value','common_name'):
            value=row.get(field)
            if value is None:continue
            if not isinstance(value,str):raise ValueError('Certificate names must be text')
            for name in value.splitlines():
                name=name.strip()
                if not name:continue
                if name.startswith('*.'):name=name[2:]
                # Certificate DNS names are not URLs, email addresses or paths.
                if any(c in name for c in '/*:@?#\\'):
                    invalid+=1;continue
                try:host=normalize(name)
                except (ValueError,UnicodeError):invalid+=1;continue
                if host!=seed and not host.endswith('.'+seed):outside+=1;continue
                names.add(host)
                if len(names)>MAX_NAMES:raise ValueError('crt.sh seed exceeds 100,000 names')
    return sorted(names),{'invalid_names':invalid,'out_of_scope_names':outside,'certificate_records':len(records)}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


class Client:
    def fetch(self,seed):
        url='https://crt.sh/?'+urlencode({'q':'%.'+normalize(seed),'output':'json'})
        request=Request(url,headers={'Accept':'application/json','User-Agent':'InternetMap/CT-domain-import'})
        with build_opener(NoRedirect()).open(request,timeout=45) as response:
            raw=response.read(MAX_BYTES+1)
        names,stats=names_from_json(raw,seed)
        return names,hashlib.sha256(raw).hexdigest(),stats


def cached_fetch(db,seed,client):
    db.execute("SELECT pg_advisory_lock(hashtext('internet-map-crtsh-client'))")
    try:
        cached=db.execute("SELECT domains,response_sha256 FROM get_ct_cache WHERE seed=%s AND queried_at>clock_timestamp()-interval '24 hours'",(seed,)).fetchone()
        if cached:return cached[0],cached[1],{'cached':True}
        db.execute("INSERT INTO get_source_rate(source) VALUES ('crtsh') ON CONFLICT DO NOTHING")
        delay=db.execute("SELECT greatest(0,extract(epoch FROM next_at-clock_timestamp())) FROM get_source_rate WHERE source='crtsh'").fetchone()[0]
        if delay:time.sleep(float(delay))
        db.execute("UPDATE get_source_rate SET next_at=clock_timestamp()+interval '1 second' WHERE source='crtsh'")
        try:names,digest,stats=client.fetch(seed)
        except urllib.error.HTTPError as error:
            try:
                if error.code in (429,502,503,504):
                    retry=error.headers.get('Retry-After','60') if error.headers else '60'
                    seconds=min(300,max(1,int(retry))) if retry.isdigit() else 60
                    db.execute("UPDATE get_source_rate SET next_at=clock_timestamp()+(%s*interval '1 second') WHERE source='crtsh'",(seconds,))
            finally:error.close()
            raise
        db.execute('''INSERT INTO get_ct_cache(seed,domains,response_sha256) VALUES (%s,%s::jsonb,%s)
            ON CONFLICT(seed) DO UPDATE SET domains=excluded.domains,response_sha256=excluded.response_sha256,queried_at=clock_timestamp()''',(seed,json.dumps(names),digest))
        return names,digest,dict(stats,cached=False)
    finally:db.execute("SELECT pg_advisory_unlock(hashtext('internet-map-crtsh-client'))")


def create(db,source_dataset,seed_limit=20,after=0,new_only=True,name=None):
    source_dataset=UUID(str(source_dataset))
    if type(seed_limit) is not int or not 1<=seed_limit<=100:raise ValueError('Choose 1..100 seeds per batch')
    if type(after) is not int or after<0:raise ValueError('Invalid seed cursor')
    if type(new_only) is not bool:raise ValueError('new_only must be boolean')
    if name is not None and (not isinstance(name,str) or not name.strip() or len(name)>200):raise ValueError('Invalid dataset name')
    with db.transaction():
        parent=db.execute("SELECT name FROM get_datasets WHERE id=%s AND state='ready' FOR SHARE",(source_dataset,)).fetchone()
        if not parent:raise ValueError('Choose an existing ready dataset')
        seeds=db.execute('''SELECT m.id,d.host FROM get_dataset_domains m JOIN get_domains d ON d.id=m.domain_id
            WHERE m.dataset_id=%s AND m.id>%s ORDER BY m.id LIMIT %s''',(source_dataset,after,seed_limit+1)).fetchall()
        if not seeds:raise ValueError('No seeds left after this cursor')
        selected=seeds[:seed_limit];ident=uuid4()
        config={'provider':'crt.sh','source_dataset':str(source_dataset),'seed_after':after,'seeds':selected,
                'next_seed_cursor':selected[-1][0],'has_more_seeds':len(seeds)>seed_limit,'new_only':new_only,'content':'domains-only','queries':[],'known_skipped':0}
        db.execute("INSERT INTO get_datasets(id,name,source_type,state,source_config) VALUES (%s,%s,'crtsh','importing',%s::jsonb)",(ident,name or 'CT expansion · '+parent[0],json.dumps(config)))
    return {'id':str(ident),'state':'importing','seed_count':len(selected),'next_seed_cursor':selected[-1][0],'has_more_seeds':config['has_more_seeds']}


def finish(db,dataset,storage,data_dir,client=None):
    locked=db.execute('SELECT pg_try_advisory_lock(hashtext(%s))',(str(dataset),)).fetchone()[0]
    if not locked:return
    try:
        row=db.execute("SELECT state,source_config FROM get_datasets WHERE id=%s AND source_type='crtsh'",(dataset,)).fetchone()
        if not row or row[0] not in ('importing','failed'):return
        config=row[1];progress=db.execute('SELECT record_offset FROM get_import_progress WHERE dataset_id=%s',(dataset,)).fetchone()
        start=progress[0] if progress else 0
        for index in range(start,len(config['seeds'])):
            seed=config['seeds'][index][1]
            names,digest,stats=cached_fetch(db,seed,client or Client())
            with db.transaction():
                added=commit_batch(db,dataset,names,stats.get('invalid_names',0),index+1,new_only=config['new_only'])
                config['known_skipped']+=len(names)-added
                config['queries'].append({'seed':seed,'response_sha256':digest,'names':len(names),**stats})
                db.execute('UPDATE get_datasets SET source_config=%s::jsonb,error=NULL WHERE id=%s',(json.dumps(config),dataset))
        normalized=Path(data_dir)/('normalized-'+str(dataset)+'.txt.gz')
        normalized_file(db,dataset,normalized)
        receipt=storage.put(normalized)
        config.update(raw_receipt=receipt,normalized_receipt=receipt)
        provenance=Path(data_dir)/(str(dataset)+'-crtsh-provenance.json')
        provenance.write_text(json.dumps(config,indent=2)+'\n')
        config['provenance_receipt']=storage.put(provenance)
        db.execute("UPDATE get_datasets SET state='ready',source_uri=%s,source_sha256=%s,source_config=%s::jsonb,error=NULL,updated_at=now() WHERE id=%s",(receipt['key'],receipt['sha256'],json.dumps(config),dataset))
    except Exception as error:
        db.execute("UPDATE get_datasets SET state='failed',error=%s,updated_at=now() WHERE id=%s",(type(error).__name__+': '+str(error)[:250],dataset))
        raise
    finally:db.execute('SELECT pg_advisory_unlock(hashtext(%s))',(str(dataset),))
