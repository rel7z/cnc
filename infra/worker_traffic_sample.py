#!/usr/bin/env python3
"""One read-only sample, exposed through an SNMPv3 extend entry."""
import json,time
from pathlib import Path


def counters(dev_text,route_text):
    devices={}
    for line in dev_text.splitlines()[2:]:
        name,_,data=line.partition(':');fields=data.split()
        if len(fields)>=16:devices[name.strip()]=(int(fields[0]),int(fields[8]))
    routes=[]
    for line in route_text.splitlines()[1:]:
        fields=line.split()
        if len(fields)>6 and fields[1]=='00000000' and int(fields[3],16)&1 and fields[0] in devices:routes.append((int(fields[6]),fields[0]))
    if not routes:raise RuntimeError('No active default-route interface')
    device=min(routes)[1];rx,tx=devices[device]
    return {'t':time.monotonic(),'interface':device,'rx':rx,'tx':tx}

if __name__=='__main__':
    try:print(json.dumps(counters(Path('/proc/net/dev').read_text(),Path('/proc/net/route').read_text())))
    except Exception as error:print(json.dumps({'error':type(error).__name__}))
