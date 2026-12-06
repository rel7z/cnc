"""Synchronize the deployed Go WordPress binary across eight workers once."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import subprocess
import time


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--corpus',type=Path,required=True,help='JSON array of unique canonical hostnames')
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--concurrency',type=int,default=32)
    args=parser.parse_args()
    hosts=json.loads(args.corpus.read_text())
    if len(hosts)<8 or len(set(hosts))!=len(hosts):raise ValueError('Need at least eight unique hostnames')
    if not 1<=args.concurrency<=256:raise ValueError('Expected concurrency 1..256')
    baseline='systemctl show cnc-worker internet-map-get-agent -p Id -p MainPID -p NRestarts -p ActiveState'
    def ssh(host,command):return subprocess.check_output(['ssh','-o','BatchMode=yes',host,command],text=True,timeout=30)
    def prepare(i):
        host='cnc-do-worker-'+str(i+1)
        before=ssh(host,baseline)
        digest=ssh(host,'sha256sum /opt/internet-map/bin/get-agent').split()[0]
        command="printf 'READY\\n'; read -r signal; test \"$signal\" = GO || exit 2; exec runuser -u internet-map -- nice -n 10 /opt/internet-map/bin/get-agent -benchmark - -concurrency "+str(args.concurrency)
        process=subprocess.Popen(['ssh','-o','BatchMode=yes',host,command],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        if process.stdout.readline().strip()!='READY':raise RuntimeError(host+' did not reach barrier')
        return host,before,digest,process,hosts[i::8]
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs=list(pool.map(prepare,range(8)))
        assert len({j[2] for j in jobs})==1,'Mixed binary versions'
        started=time.monotonic()
        for _,_,_,process,partition in jobs:
            process.stdin.write('GO\n'+'\n'.join(partition)+'\n');process.stdin.flush();process.stdin.close();process.stdin=None
        def collect(job):
            host,before,digest,process,partition=job
            stdout,stderr=process.communicate(timeout=120)
            finished=time.monotonic()-started
            if process.returncode:raise RuntimeError(host+': '+stderr)
            result=json.loads(stdout)
            assert result['scanner_version']=='go-wordpress-v1'
            assert result['completed']==len(partition)
            assert sum(result['cms_counts'].values())==len(partition)
            after=ssh(host,baseline)
            assert before==after,host+' service baseline changed'
            return dict(worker=host,binary_sha256=digest,completion_seconds=finished,services_preserved=True,result=result)
        workers=list(pool.map(collect,jobs))
    elapsed=max(w['completion_seconds'] for w in workers)
    outcomes=Counter();cms=Counter();responses=0
    for w in workers:
        outcomes.update(w['result']['outcomes']);cms.update(w['result']['cms_counts']);responses+=w['result']['http_responses']
    report={'scope':'Deployed Go WordPress binary, synchronized eight-worker standalone benchmark; no central persistence in this timing',
      'workers':8,'unique_targets':len(hosts),'concurrency_per_worker':args.concurrency,
      'corpus_sha256':hashlib.sha256('\n'.join(hosts).encode()).hexdigest(),
      'cluster_wall_seconds':elapsed,'completed_hosts_per_second':len(hosts)/elapsed,
      'http_responses':responses,'http_responses_per_second':responses/elapsed,
      'outcomes':dict(outcomes),'cms_counts':dict(cms),'worker_results':workers,
      'limitations':['One bounded pass of a small corpus; not sustained internet-scale capacity.','Each host assigned once; no multiplication of a single-server rate.','Verified/probable are evidence classifications, not independently verified ground truth.','Central production persistence is validated separately.']}
    args.output.write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps({k:v for k,v in report.items() if k!='worker_results'},indent=2))


if __name__=='__main__':main()
