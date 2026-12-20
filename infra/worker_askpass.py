#!/usr/bin/env python3
"""Optional OpenSSH askpass: password stays in the caller's environment."""
import os,sys
value=os.environ.get('CNC_WORKER_PASSWORD')
if not value:sys.exit(1)
print(value)
