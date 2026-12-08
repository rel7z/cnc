"""Source acquisition role on CNC workers. No website scanning in this process."""
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import threading
import time
from urllib.request import Request,build_opener,ProxyHandler,HTTPRedirectHandler
from urllib.parse import urlsplit
from . import commoncrawl,crtsh


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args):return None


def rpc(action,payload):
    origin=os.environ['GET_CONTROLLER_URL'].rstrip('/')
    parsed=urlsplit(origin)
    import ipaddress
    if parsed.scheme!='http' or not ipaddress.ip_address(parsed.hostname).is_private or parsed.username or parsed.path:raise ValueError('Expected private controller origin')
    request=Request(origin+'/api/v2/agent/collection-'+action,data=json.dumps(payload).encode(),headers={'Content-Type':'application/json','Authorization':'Bearer '+os.environ['GET_WORKER_TOKEN']})
    with build_opener(ProxyHandler({}),NoRedirect()).open(request,timeout=120) as response:return json.load(response)


def source_url(url):
    parsed=urlsplit(url)
    if parsed.scheme!='https' or parsed.hostname!='data.commoncrawl.org' or parsed.port not in (None,443) or parsed.username or parsed.query or parsed.fragment:raise ValueError('Expected official Common Crawl source')
    match=commoncrawl.PART.fullmatch(parsed.path.lstrip('/'))
    if not match or match[2]!='warc':raise ValueError('Expected official WARC index partition')
    return url


def download(url,root):
    source_url(url);root.mkdir(parents=True,exist_ok=True)
    path=root/(hashlib.sha256(url.encode()).hexdigest()+'.parquet')
    if path.is_file():return path
    # At most one partition cache per worker, including after crash/reassignment.
    for old in root.iterdir():
        if old.is_file():old.unlink()
    if shutil.disk_usage(root).free<6*1024**3:raise OSError('Insufficient worker source cache space')
    temp=path.with_suffix('.partial');size=0
    try:
        with build_opener(ProxyHandler({}),NoRedirect()).open(url,timeout=60) as response,temp.open('wb') as output:
            while chunk:=response.read(1024*1024):
                size+=len(chunk)
                if size>4*1024**3:raise ValueError('Official partition exceeds cache budget')
                output.write(chunk)
        os.replace(temp,path);return path
    except BaseException:
        temp.unlink(missing_ok=True);raise


def parquet(job,root,alive,call=rpc):
    import duckdb
    path=download(job['url'],root);cursor=job['cursor'];size=job['limit']
    with duckdb.connect(config={'memory_limit':'384MB','threads':'1','max_temp_directory_size':'2GB','temp_directory':str(root/'spill')}) as reader:
        # DISTINCT saves repeated URL rows before transfer/dedup on controller.
        # Stable sorted output is essential for crash/reassignment cursor replay.
        reader.execute('SELECT DISTINCT lower(url_host_name) AS host FROM read_parquet(?) WHERE url_host_name IS NOT NULL ORDER BY host OFFSET ?',(str(path),cursor))
        while alive.is_set():
            rows=reader.fetchmany(size);hosts=[r[0] if len(r[0])<=253 else '' for r in rows];eof=len(hosts)<size
            body={'id':job['id'],'generation':job['generation'],'cursor':cursor,'hosts':hosts,'eof':eof}
            while alive.is_set():
                try:result=call('submit',body);break
                except Exception:logging.exception('Source upload awaiting acknowledgement');time.sleep(2)
            else:return
            if not result.get('accepted'):return
            cursor=result['cursor']
            if eof:path.unlink(missing_ok=True);return


def work(job,root):
    alive=threading.Event();alive.set();stop=threading.Event()
    def renew():
        while not stop.wait(20):
            try:
                if not rpc('heartbeat',{'id':job['id'],'generation':job['generation']})['renewed']:alive.clear();return
            except Exception:logging.exception('Collection lease heartbeat will retry')
    thread=threading.Thread(target=renew,daemon=True);thread.start()
    try:
        if job['kind']=='parquet':parquet(job,root,alive)
        elif job['kind']=='crtsh':
            names,digest,stats=crtsh.Client().fetch(job['seed'])
            rpc('submit',{'id':job['id'],'generation':job['generation'],'hosts':names,'sha256':digest})
        else:raise ValueError('Unsupported source work')
    except Exception as error:
        logging.exception('Source work failed; durable checkpoint retained')
        try:rpc('submit',{'id':job['id'],'generation':job['generation'],'error':{'http_status':getattr(error,'code',None),'invalid':isinstance(error,ValueError)}})
        except Exception:logging.exception('Failure acknowledgement will expire safely')
    finally:stop.set();thread.join(timeout=1)


def main():
    logging.basicConfig(level=logging.INFO)
    root=Path(os.environ.get('GET_COLLECTION_ROOT','/var/lib/internet-map-collection'))
    while True:
        try:
            job=rpc('claim',{})['job']
            if job:work(job,root)
            else:time.sleep(2)
        except Exception:logging.exception('Collection controller unavailable; reconnecting');time.sleep(3)


if __name__=='__main__':main()
