"""Homepage-only normalization shared by dataset adapters."""
import ipaddress
from urllib.parse import urlsplit


def normalize(value):
    if not isinstance(value,str):raise ValueError('Domain must be text')
    value=value.strip()
    if not value or any(c.isspace() for c in value):raise ValueError('Empty domain or whitespace')
    parsed=urlsplit(value if '://' in value else 'https://'+value)
    if parsed.scheme not in ('http','https') or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Expected HTTP(S) URL without credentials')
    if parsed.port not in (None,80,443):raise ValueError('Only standard web ports are supported')
    host=parsed.hostname.rstrip('.').encode('idna').decode('ascii').lower()
    try:ipaddress.ip_address(host)
    except ValueError:pass
    else:raise ValueError('Expected a domain, not an IP address')
    labels=host.split('.')
    if len(labels)<2 or len(host)>253:raise ValueError('Invalid hostname')
    for label in labels:
        if not label or len(label)>63 or label.startswith('-') or label.endswith('-') or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-' for c in label):
            raise ValueError('Invalid DNS label')
    if host.endswith(('.localhost','.local','.internal')):raise ValueError('Private hostname')
    return host
