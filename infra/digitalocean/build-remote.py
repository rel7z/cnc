#!/usr/bin/env python3
"""Build the CNC release on its controller, pruning private processor tools."""
import argparse,hashlib,json,os,subprocess,tarfile,tempfile
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--ssh-config',type=Path,required=True);p.add_argument('--controller',default='cnc-do-controller');p.add_argument('--output',type=Path,default=ROOT/'.digitalocean/release');a=p.parse_args()
 folders=['cnc-api','processor','cnc-backend/enum','cnc-backend/cms-scan','cnc-backend/subnet-finder','cnc-backend/reverseip/src1','cnc-backend/reverseip/src2','cnc-backend/reverseip/src3','cnc-backend/google-parser/dork2','cnc-ui/app','cnc-ui/components','cnc-ui/lib','cnc-ui/public']
 files=set()
 for folder in folders:
  for base,dirs,names in os.walk(ROOT/folder,followlinks=False):
   dirs[:]=[d for d in dirs if d not in ('tools','node_modules','.git','.next','__pycache__','bin','dist','build') and not (Path(base)/d).is_symlink()]
   for name in names:
    path=Path(base)/name
    if path.is_symlink() or name.startswith('.env') or name.endswith(('.log','.tsbuildinfo')):continue
    if path.suffix in ('.go','.mod','.sum','.s','.c','.h','.py','.html','.sql','.json','.js','.mjs','.ts','.tsx','.css','.svg','.png','.jpg','.ico','.woff','.woff2'):files.add(path)
 for name in ['package.json','package-lock.json','tsconfig.json','next-env.d.ts','next.config.ts','postcss.config.mjs','proxy.ts']:files.add(ROOT/'cnc-ui'/name)
 for name in ['digitalocean/build-release.py','internet_map_recovery.py','worker_rebuild_queue.py']:files.add(ROOT/'infra'/name)
 ssh=['ssh','-F',str(a.ssh_config),a.controller]
 with tempfile.TemporaryDirectory(prefix='cnc-core-build-') as temp:
  archive=Path(temp)/'source.tgz'
  with tarfile.open(archive,'w:gz') as package:
   for path in sorted(files):
    if path.is_file():package.add(path,arcname=str(path.relative_to(ROOT)),recursive=False)
  subprocess.run(['scp','-q','-F',str(a.ssh_config),str(archive),a.controller+':/var/tmp/cnc-build-source.tgz'],check=True)
  remote="""import os,subprocess,tarfile
from pathlib import Path
root=Path('/opt/cnc-build');root.mkdir(exist_ok=True)
with tarfile.open('/var/tmp/cnc-build-source.tgz') as t:
 for m in t.getmembers():
  if not m.isfile() or Path(m.name).is_absolute() or '..' in Path(m.name).parts:raise RuntimeError('Unsafe source archive')
 t.extractall(root,filter='data')
env=dict(os.environ,PATH='/opt/internet-map/go-runtime/go/bin:'+os.environ['PATH'],GOPROXY='https://proxy.golang.org,direct',GOCACHE='/opt/cnc-build/cache',GOMAXPROCS='2',GOFLAGS='-p=2')
with Path('/var/tmp/cnc-release-build.log').open('w') as log:subprocess.run(['python3',str(root/'infra/digitalocean/build-release.py')],env=env,stdout=log,stderr=subprocess.STDOUT,check=True)
"""
  subprocess.run([*ssh,'python3 -'],input=remote,text=True,check=True)
  a.output.mkdir(parents=True,exist_ok=True)
  subprocess.run(['scp','-q','-F',str(a.ssh_config),a.controller+':/opt/cnc-build/.digitalocean/release/manifest.json',str(a.output/'manifest.json')],check=True)
  manifest=json.loads((a.output/'manifest.json').read_text())
  for name,digest in manifest['sha256'].items():
   path=a.output/name;path.parent.mkdir(parents=True,exist_ok=True)
   subprocess.run(['scp','-q','-F',str(a.ssh_config),a.controller+':/opt/cnc-build/.digitalocean/release/'+name,str(path)],check=True)
   if hashlib.sha256(path.read_bytes()).hexdigest()!=digest:raise RuntimeError('Release transfer mismatch')
  print('Remote release built and all artifact hashes verified')
if __name__=='__main__':main()
