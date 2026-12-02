#!/usr/bin/env python3
"""Export public SSH connections for the workers in a private deployment state."""
import argparse
import ipaddress
import json
from pathlib import Path
import re


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--identity', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    identity = args.identity.expanduser().resolve(strict=True)
    if any(c in str(identity) for c in '\n\r"\0'):
        raise ValueError('Unsupported SSH key path')
    nodes = json.loads(args.state.read_text())['nodes']
    entries = []
    for role, node in sorted(nodes.items()):
        if not role.startswith('worker-'):
            continue
        name = node['name']
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name):
            raise ValueError('Invalid worker alias')
        address = str(ipaddress.IPv4Address(node['public_ip']))
        entries.append(f'Host {name}\n  HostName {address}\n  User root\n  Port 22\n  IdentityFile "{identity}"\n  IdentitiesOnly yes\n')
    if not entries:
        raise ValueError('No worker addresses found')
    if args.output.is_symlink():
        raise ValueError('Refusing a symlink output')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('w') as output:
        args.output.chmod(0o600)
        output.write('\n'.join(entries))
    print(f'Exported {len(entries)} worker connections to {args.output}')


if __name__ == '__main__':
    main()
