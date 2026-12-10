"""Content identities for release components; runtime/build trees are excluded."""
import hashlib,os
from pathlib import Path

IGNORED={'.git','node_modules','.next','__pycache__','.pytest_cache','.cache'}


def digest(directory):
    root=Path(directory).resolve();result=hashlib.sha256()
    for parent,dirs,files in os.walk(root,followlinks=False):
        dirs[:]=sorted(d for d in dirs if d not in IGNORED and not (Path(parent)/d).is_symlink())
        for name in sorted(files):
            path=Path(parent)/name
            if path.is_symlink() or name=='next-env.d.ts' or name.endswith(('.pyc','.log','.tsbuildinfo','_test.go')):continue
            relative=path.relative_to(root).as_posix().encode()
            result.update(len(relative).to_bytes(4,'big'));result.update(relative)
            data=hashlib.sha256()
            with path.open('rb') as stream:
                for block in iter(lambda:stream.read(1024*1024),b''):data.update(block)
            result.update(data.digest())
    return result.hexdigest()
