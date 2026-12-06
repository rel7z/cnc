"""Bypass a saturated DNS stub on dedicated scanner workers, without restart."""
import json
import os
from pathlib import Path
import subprocess

backup=Path('/opt/cnc/data/scanner-dns-before.json')
resolv=Path('/etc/resolv.conf')
if not backup.exists():
    backup.write_text(json.dumps({'symlink':os.readlink(resolv) if resolv.is_symlink() else None,
                                 'content':resolv.read_text()}))
# Verify the upstream before changing resolution for any process.
answer=subprocess.check_output(['dig','@10.104.15.254','wordpress.org','A','+time=2','+tries=1','+short'],text=True,timeout=5)
if not answer.strip():raise RuntimeError('Upstream DNS check failed; unchanged')
target=Path('/etc/internet-map-resolv.conf')
target.write_text('nameserver 10.104.15.254\nnameserver 1.1.1.1\nnameserver 8.8.8.8\noptions rotate timeout:2 attempts:2\n')
temp=Path('/etc/.internet-map-resolv-link')
if temp.is_symlink():temp.unlink()
temp.symlink_to(target)
os.replace(temp,resolv)
try:
    result=subprocess.check_output(['getent','ahostsv4','wordpress.org'],text=True,timeout=8)
    if not result.strip():raise RuntimeError('Empty resolver result')
except Exception:
    saved=json.loads(backup.read_text())
    if saved['symlink']:
        temp.symlink_to(saved['symlink']);os.replace(temp,resolv)
    else:
        temp.write_text(saved['content']);os.replace(temp,resolv)
    raise
print('DNS upstream bypass verified; worker was not restarted')
