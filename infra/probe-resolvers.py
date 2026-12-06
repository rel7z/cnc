"""Read-only UDP DNS comparison; never changes the host resolver configuration."""
import argparse
import concurrent.futures
import ipaddress
import json
from pathlib import Path
import secrets
import socket
import statistics
import struct
import time

HOSTS=['example.com','example.org','iana.org','techcrunch.com','wordpress.org','wpbeginner.com','kernel.org','python.org','wikipedia.org','debian.org','ubuntu.com','eff.org','whitehouse.gov','wordpress.com']


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--hosts-json',default='[]');args=parser.parse_args()
    hosts=list(dict.fromkeys(HOSTS+json.loads(args.hosts_json)))[:128]
    servers=[]
    for file in ['/run/systemd/resolve/resolv.conf','/etc/resolv.conf']:
        try:lines=Path(file).read_text().splitlines()
        except OSError:continue
        for line in lines:
            fields=line.split()
            if len(fields)>1 and fields[0]=='nameserver':
                try:value=str(ipaddress.ip_address(fields[1]))
                except ValueError:continue
                if not ipaddress.ip_address(value).is_loopback and value not in servers:servers.append(value)
    servers=list(dict.fromkeys(servers+['1.1.1.1','8.8.8.8']))
    def query(item):
        server,host,qtype=item;ident=secrets.randbelow(65536)
        packet=struct.pack('!HHHHHH',ident,0x0100,1,0,0,1)+b''.join(bytes([len(x)])+x.encode() for x in host.split('.'))+b'\x00'+struct.pack('!HH',qtype,1)+b'\x00'+struct.pack('!HHIH',41,1232,0,0)
        started=time.monotonic();outcome='timeout'
        try:
            family=socket.AF_INET6 if ':' in server else socket.AF_INET
            with socket.socket(family,socket.SOCK_DGRAM) as sock:
                sock.settimeout(2);sock.connect((server,53));sock.send(packet);data=sock.recv(4096)
            if len(data)>=4 and struct.unpack('!H',data[2:4])[0]&0x0200:
                with socket.socket(family,socket.SOCK_STREAM) as tcp:
                    tcp.settimeout(2);tcp.connect((server,53));tcp.sendall(struct.pack('!H',len(packet))+packet)
                    raw=b''
                    while len(raw)<2:
                        block=tcp.recv(2-len(raw))
                        if not block:raise OSError('short DNS frame')
                        raw+=block
                    size=struct.unpack('!H',raw)[0];data=b''
                    while len(data)<size:
                        block=tcp.recv(size-len(data))
                        if not block:raise OSError('short DNS frame')
                        data+=block
            tx,flags,questions,answers,_,_=struct.unpack('!HHHHHH',data[:12])
            if tx!=ident or not flags&0x8000:outcome='invalid'
            elif flags&0x0200:outcome='truncated'
            elif flags&15:outcome='rcode_'+str(flags&15)
            elif answers:outcome='answer'
            else:outcome='nodata'
        except (OSError,struct.error):pass
        return {'server':server,'host':host,'qtype':qtype,'outcome':outcome,'ms':(time.monotonic()-started)*1000}
    jobs=[(server,host,qtype) for host in hosts for qtype in [1,28] for server in servers]
    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:rows=list(pool.map(query,jobs))
    results=[]
    for server in servers:
        subset=[r for r in rows if r['server']==server];lat=sorted(r['ms'] for r in subset)
        results.append({'server':server,'queries':len(subset),'answers':sum(r['outcome']=='answer' for r in subset),'valid_replies':sum(r['outcome'] in ('answer','nodata','rcode_3') for r in subset),'p95_ms':lat[int((len(lat)-1)*.95)],'mean_ms':statistics.mean(lat),'outcomes':{k:sum(r['outcome']==k for r in subset) for k in set(r['outcome'] for r in subset)}})
    results.sort(key=lambda r:(-r['valid_replies'],r['p95_ms']))
    print(json.dumps({'results':results,'recommended':results[0]['server'],'rows':rows}))


if __name__=='__main__':main()
