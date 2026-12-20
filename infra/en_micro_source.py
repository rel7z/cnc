#!/usr/bin/env python3
"""Resume en-micro CSV time windows and distribute unique URL lists over SSH."""
import argparse, csv, fcntl, hashlib, io, ipaddress, json, os, shutil, sqlite3, time
import urllib.error, urllib.parse, urllib.request
from pathlib import Path
from worker_fleet import SUPPORT, private_json, profile, distribute

BASE_QUERY = 'app="wordpress" && status_code="200"'
KEY_FILE = Path.home()/'Library/Application Support/CNC Manager/en-micro-key'

class Client:
    def __init__(self, key_file):
        self.key = Path(key_file).read_text().strip()
        if not self.key: raise ValueError('Missing en-micro API key')
    def request(self, path, parameters=None):
        url = 'https://en-micro.online/api/lens/v1'+path
        if parameters: url += '?'+urllib.parse.urlencode(parameters)
        for attempt in range(4):
            request = urllib.request.Request(url, headers={'Authorization':'Bearer '+self.key,'User-Agent':'CNC-EnMicro-Connector/1.0'})
            try: return urllib.request.urlopen(request, timeout=120)
            except urllib.error.HTTPError as error:
                retryable=error.code in (429,500,502,503,504)
                if error.code==422:
                    try:retryable=json.loads(error.read(4096)).get('error',{}).get('code')=='query_too_broad'
                    except (ValueError,AttributeError):retryable=False
                if not retryable or attempt == 3:
                    raise RuntimeError('en-micro HTTP '+str(error.code)+'; export state retained') from None
                retry = error.headers.get('Retry-After','10')
                time.sleep(min(30, max(1, int(retry) if retry.isdigit() else 5)))
            except (OSError, TimeoutError):
                if attempt == 3: raise RuntimeError('en-micro connection failed; export state retained') from None
                time.sleep(2**attempt)
    def account(self):
        with self.request('/auth/me') as response: return json.load(response)
    def export(self, query, path, until=None, limit=100000):
        path = Path(path); temporary = path.with_suffix('.part')
        parameters={'q':query,'seen':'last'}
        if until:parameters['until']=until
        # An Owner export can stream the full database. Bound consumption to
        # this collection's remaining need, then close the HTTP response.
        with self.request('/export.csv', parameters) as response, io.TextIOWrapper(response,encoding='utf-8-sig',newline='') as text, temporary.open('w',encoding='utf-8',newline='') as output:
            reader=csv.DictReader(text)
            if not reader.fieldnames:raise ValueError('Empty CSV response')
            writer=csv.DictWriter(output,fieldnames=reader.fieldnames);writer.writeheader()
            for number,row in enumerate(reader,1):
                writer.writerow(row)
                if number>=limit:break
            output.flush(); os.fsync(output.fileno())
        os.replace(temporary, path)
        return path


def canonical(row):
    if str(row.get('status')) != '200' or str(row.get('cms','')).lower() != 'wordpress': return None
    host = row.get('host','').rstrip('.').lower()
    try: host = host.encode('idna').decode('ascii')
    except UnicodeError: return None
    if not host or len(host)>253 or '.' not in host: return None
    if any(not label or len(label)>63 or label.startswith('-') or label.endswith('-') or not all(c.isalnum() or c=='-' for c in label) for label in host.split('.')): return None
    try: ipaddress.ip_address(host); return None
    except ValueError: pass
    scheme = urllib.parse.urlsplit(row.get('url','')).scheme
    return host, (scheme if scheme in ('http','https') else 'https')+'://'+host+'/'


def database(path, target, order='sequential'):
    db = sqlite3.connect(path)
    db.execute('PRAGMA journal_mode=WAL'); db.execute('PRAGMA synchronous=FULL')
    db.execute('PRAGMA cache_size=-32768'); db.execute('PRAGMA temp_store=FILE')
    db.executescript('CREATE TABLE IF NOT EXISTS config(k TEXT PRIMARY KEY,v TEXT NOT NULL); CREATE TABLE IF NOT EXISTS hosts(host TEXT PRIMARY KEY,url TEXT NOT NULL,r BLOB NOT NULL); CREATE TABLE IF NOT EXISTS pages(n INTEGER PRIMARY KEY,until_time TEXT,done INTEGER NOT NULL DEFAULT 0,rows INTEGER,oldest TEXT);')
    for key,value in [('format','time-v1'),('target',str(target)),('order',order)]:
        prior=db.execute('SELECT v FROM config WHERE k=?',(key,)).fetchone()
        if prior and prior[0]!=value:
            db.close(); raise ValueError('Resume with the same target and output order; use a new source directory for another export')
        with db:db.execute('INSERT OR IGNORE INTO config VALUES(?,?)',(key,value))
    with db:db.execute('INSERT OR IGNORE INTO pages(n) VALUES(0)')
    return db


def ingest(db, path, number, target):
    count = db.execute('SELECT count(*) FROM hosts').fetchone()[0]; rows=0;oldest=None
    boundary=db.execute('SELECT until_time FROM pages WHERE n=?',(number,)).fetchone()
    if not boundary:raise ValueError('Unknown export page')
    with Path(path).open(newline='',encoding='utf-8-sig') as input_file, db:
        reader=csv.DictReader(input_file)
        if not {'host','cms','status','last_seen'} <= set(reader.fieldnames or []): raise ValueError('Unexpected en-micro CSV columns')
        for row in reader:
            rows+=1;seen=row.get('last_seen')
            if not seen:raise ValueError('Missing observation timestamp; previous progress retained')
            oldest=min(oldest,seen) if oldest else seen
            if count>=target: continue
            item=canonical(row)
            if item:
                cursor=db.execute('INSERT OR IGNORE INTO hosts VALUES(?,?,?)',(*item,os.urandom(16)))
                count+=cursor.rowcount
        if rows and boundary[0] and oldest>=boundary[0]:raise ValueError('API time boundary did not advance; stopped to avoid repeated downloads')
        db.execute('UPDATE pages SET done=1,rows=?,oldest=? WHERE n=?',(rows,oldest,number))
        if rows and count<target:db.execute('INSERT OR IGNORE INTO pages(n,until_time) VALUES(?,?)',(number+1,oldest))
    return count,rows


def write_master(db, path, target):
    if db.execute('SELECT count(*) FROM hosts').fetchone()[0]!=target: raise ValueError('Not enough unique WordPress hosts')
    order=db.execute("SELECT v FROM config WHERE k='order'").fetchone()[0]
    if order=='shuffle':
        with db: db.execute('CREATE INDEX IF NOT EXISTS shuffled ON hosts(r,host)')
    temporary=Path(path).with_suffix('.part'); count=0; digest=hashlib.sha256()
    query='SELECT url FROM hosts ORDER BY '+('r,host' if order=='shuffle' else 'rowid')
    with temporary.open('wb') as output:
        for (url,) in db.execute(query):
            line=(url+'\n').encode();output.write(line);digest.update(line);count+=1
        output.flush();os.fsync(output.fileno())
    os.replace(temporary,path)
    return {'lines':count,'sha256':digest.hexdigest(),'path':str(path),'order':order}


def collect(client, root, target, order='sequential'):
    root=Path(root);root.mkdir(mode=0o700,parents=True,exist_ok=True)
    if shutil.disk_usage(root).free<2*1024**3: raise ValueError('At least 2 GiB free disk required for resumable export')
    with (root/'export.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        db=database(root/'state.sqlite',target,order)
        try:
            count=db.execute('SELECT count(*) FROM hosts').fetchone()[0]
            while count<target:
                page=db.execute('SELECT n,until_time FROM pages WHERE done=0 ORDER BY n LIMIT 1').fetchone()
                if not page: raise RuntimeError('API export exhausted at '+str(count)+' unique hosts')
                n,until=page;path=root/('export-'+str(n)+'.csv')
                if not path.exists():client.export(BASE_QUERY,path,until,target-count+1000)
                count,rows=ingest(db,path,n,target)
                print('Unique WordPress URLs: '+format(count,',')+'/'+format(target,',')+' (export '+str(n)+', '+str(rows)+' rows)',flush=True)
                path.unlink()  # data and next boundary were committed together
            proof=write_master(db,root/'wordpress.txt',target)
            private_json(root/'export.json',proof)
            return proof
        finally: db.close()


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--key-file',type=Path,default=KEY_FILE);p.add_argument('--root',type=Path,default=SUPPORT/'sources/wordpress-3m-sequential');p.add_argument('--target',type=int,default=3000000);p.add_argument('--order',choices=['sequential','shuffle'],default='sequential');p.add_argument('--send',action='store_true');p.add_argument('--profile',type=Path,default=SUPPORT/'workers.json');a=p.parse_args()
    if a.target<1:raise ValueError('Positive target required')
    client=Client(a.key_file);account=client.account();plan=account.get('plan',{})
    if plan.get('plan')!='owner':raise ValueError('This bulk command requires the saved Owner API key; no paid bulk export started')
    print('Owner API verified; resumable CSV time windows; output order: '+a.order,flush=True)
    proof=collect(client,a.root,a.target,a.order);print(json.dumps(proof),flush=True)
    if a.send:
        inventory=profile(a.profile)
        if a.target%len(inventory['workers']):raise ValueError('Target must divide equally across this worker fleet')
        if not distribute(inventory,inventory['workers'],proof['path'],True,a.profile.parent/'transfers'):raise RuntimeError('Some uploads failed; use the reported transfer ID to resume')

if __name__=='__main__':
    try:main()
    except (ValueError,RuntimeError,OSError) as error:raise SystemExit('CNC Source: '+str(error))
