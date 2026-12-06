#!/usr/bin/env python3
"""Cyberspace Intelligence Engine for Internet Map (Shodan & FOFA style)."""
import base64
from datetime import datetime, timezone
import html as html_module
import json
import re
import socket
import sqlite3
from urllib.parse import urlsplit, urljoin
import urllib.request
import urllib.error

from main import normalize

# MurmurHash3 32-bit implementation matching Shodan & FOFA icon_hash standard
def murmurhash3_32(key: bytes, seed: int = 0) -> int:
    """MurmurHash3 32-bit implementation returning signed 32-bit integer."""
    c1 = 0xcc9e2d51
    c2 = 0x1b873593
    length = len(key)
    h1 = seed
    rounded_end = (length & 0xfffffffc)
    for i in range(0, rounded_end, 4):
        k1 = (key[i] & 0xff) | ((key[i + 1] & 0xff) << 8) | \
             ((key[i + 2] & 0xff) << 16) | (key[i + 3] << 24)
        k1 = (k1 * c1) & 0xffffffff
        k1 = ((k1 << 15) | (k1 >> 17)) & 0xffffffff
        k1 = (k1 * c2) & 0xffffffff

        h1 ^= k1
        h1 = ((h1 << 13) | (h1 >> 19)) & 0xffffffff
        h1 = (h1 * 5 + 0xe6546b64) & 0xffffffff

    k1 = 0
    val = length & 0x03
    if val == 3:
        k1 = (key[rounded_end + 2] & 0xff) << 16
    if val in [2, 3]:
        k1 |= (key[rounded_end + 1] & 0xff) << 8
    if val in [1, 2, 3]:
        k1 |= key[rounded_end] & 0xff
        k1 = (k1 * c1) & 0xffffffff
        k1 = ((k1 << 15) | (k1 >> 17)) & 0xffffffff
        k1 = (k1 * c2) & 0xffffffff
        h1 ^= k1

    h1 ^= length
    h1 ^= (h1 >> 16)
    h1 = (h1 * 0x85ebca6b) & 0xffffffff
    h1 ^= (h1 >> 13)
    h1 = (h1 * 0xc2b2ae35) & 0xffffffff
    h1 ^= (h1 >> 16)

    # Convert to signed 32-bit int
    if h1 & 0x80000000:
        return -((h1 ^ 0xffffffff) + 1)
    return h1


def calculate_favicon_hash(content: bytes) -> str:
    """Calculate Shodan/FOFA icon_hash from raw favicon bytes."""
    if not content:
        return ""
    b64_fav = base64.encodebytes(content)
    return str(murmurhash3_32(b64_fav))


def format_http_banner(status_code: int, headers: dict) -> str:
    """Format raw HTTP response header banner (Shodan style)."""
    status_reasons = {
        200: "OK", 201: "Created", 204: "No Content",
        301: "Moved Permanently", 302: "Found", 304: "Not Modified",
        307: "Temporary Redirect", 308: "Permanent Redirect",
        400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed",
        500: "Internal Server Error", 502: "Bad Gateway", 503: "Service Unavailable", 504: "Gateway Timeout"
    }
    reason = status_reasons.get(status_code, "OK" if 200 <= status_code < 300 else "Response")
    lines = [f"HTTP/1.1 {status_code} {reason}"]
    if headers and isinstance(headers, dict):
        for k, v in headers.items():
            clean_k = "-".join(part.capitalize() for part in str(k).split("-"))
            lines.append(f"{clean_k}: {v}")
    return "\r\n".join(lines)


# Comprehensive web technology signatures (CMS, Web Servers, Frameworks, Analytics, Security)
SIGNATURE_RULES = [
    ("WordPress", [
        (r'wp-content/', re.IGNORECASE),
        (r'wp-includes/', re.IGNORECASE),
        (r'<meta[^>]+name=["\']generator["\'][^>]+content=["\']WordPress', re.IGNORECASE),
        (r'/wp-json/', re.IGNORECASE),
    ]),
    ("Nginx", [
        (r'server:\s*nginx', re.IGNORECASE),
    ]),
    ("Apache", [
        (r'server:\s*apache', re.IGNORECASE),
    ]),
    ("Cloudflare", [
        (r'cdnjs\.cloudflare\.com', re.IGNORECASE),
        (r'challenges\.cloudflare\.com/turnstile', re.IGNORECASE),
        (r'cloudflare-static', re.IGNORECASE),
        (r'server:\s*cloudflare', re.IGNORECASE),
    ]),
    ("LiteSpeed", [
        (r'server:\s*(?:litespeed|openlitespeed)', re.IGNORECASE),
    ]),
    ("Microsoft-IIS", [
        (r'server:\s*microsoft-iis', re.IGNORECASE),
        (r'x-powered-by:\s*asp\.net', re.IGNORECASE),
    ]),
    ("Caddy", [
        (r'server:\s*caddy', re.IGNORECASE),
    ]),
    ("OpenResty", [
        (r'server:\s*openresty', re.IGNORECASE),
    ]),
    ("PHP", [
        (r'x-powered-by:\s*php', re.IGNORECASE),
        (r'PHPSESSID', 0),
        (r'\.php(?:\?|["\'])', re.IGNORECASE),
    ]),
    ("Laravel", [
        (r'laravel_session', 0),
        (r'XSRF-TOKEN', 0),
        (r'<meta[^>]+name=["\']csrf-token["\']', re.IGNORECASE),
    ]),
    ("React / Next.js", [
        (r'__NEXT_DATA__', 0),
        (r'data-reactroot', 0),
        (r'/_next/static/', re.IGNORECASE),
        (r'react-dom(?:\.production)?\.min\.js', re.IGNORECASE),
    ]),
    ("Vue / Nuxt", [
        (r'__NUXT__', 0),
        (r'data-v-[a-f0-9]{6,10}', re.IGNORECASE),
        (r'vue(?:\.runtime)?(?:\.min)?\.js', re.IGNORECASE),
    ]),
    ("Tailwind CSS", [
        (r'tailwindcss', re.IGNORECASE),
    ]),
    ("Bootstrap", [
        (r'bootstrap(?:\.bundle)?(?:\.min)?\.(?:css|js)', re.IGNORECASE),
    ]),
    ("jQuery", [
        (r'jquery(?:\.min)?\.js', re.IGNORECASE),
    ]),
    ("FontAwesome", [
        (r'font-?awesome', re.IGNORECASE),
    ]),
    ("Google Analytics", [
        (r'gtag\s*\(\s*["\']config["\']', re.IGNORECASE),
        (r'google-analytics\.com/(?:ga|analytics)\.js', re.IGNORECASE),
        (r'_gaq\.push', re.IGNORECASE),
        (r'["\']UA-\d+-\d+["\']', re.IGNORECASE),
        (r'["\']G-[A-Z0-9]+["\']', 0),
    ]),
    ("Google Tag Manager", [
        (r'googletagmanager\.com/gtm\.js', re.IGNORECASE),
        (r'["\']GTM-[A-Z0-9]+["\']', 0),
    ]),
    ("Google AdSense", [
        (r'adsbygoogle', re.IGNORECASE),
        (r'pagead2\.googlesyndication\.com/pagead/js/adsbygoogle\.js', re.IGNORECASE),
        (r'pub-\d{16}', re.IGNORECASE),
    ]),
    ("Shopify", [
        (r'cdn\.shopify\.com', re.IGNORECASE),
        (r'Shopify\.theme', re.IGNORECASE),
        (r'myshopify\.com', re.IGNORECASE),
    ]),
    ("Meta / Facebook Pixel", [
        (r'connect\.facebook\.net/[a-zA-Z_]+/fbevents\.js', re.IGNORECASE),
        (r'fbq\s*\(\s*["\']init["\']', re.IGNORECASE),
    ]),
    ("WooCommerce", [
        (r'woocommerce', re.IGNORECASE),
        (r'wc-ajax=', re.IGNORECASE),
    ]),
    ("Drupal", [
        (r'Drupal\.settings', 0),
        (r'sites/all/themes', re.IGNORECASE),
        (r'sites/default/files', re.IGNORECASE),
    ]),
    ("Joomla", [
        (r'<meta[^>]+content=["\']Joomla', re.IGNORECASE),
        (r'templates/[^"\']+/css', re.IGNORECASE),
    ]),
    ("Squarespace", [
        (r'static1\.squarespace\.com', re.IGNORECASE),
        (r'squarespace-core', re.IGNORECASE),
    ]),
    ("Wix", [
        (r'wix\.com/', re.IGNORECASE),
        (r'parastorage\.com', re.IGNORECASE),
    ]),
    ("Webflow", [
        (r'assets\.website-files\.com', re.IGNORECASE),
        (r'wf-page', re.IGNORECASE),
    ]),
    ("reCAPTCHA", [
        (r'google\.com/recaptcha', re.IGNORECASE),
        (r'grecaptcha', re.IGNORECASE),
    ]),
    ("hCaptcha", [
        (r'hcaptcha\.com/1/api\.js', re.IGNORECASE),
    ]),
    ("Stripe", [
        (r'js\.stripe\.com/v[23]', re.IGNORECASE),
    ]),
    ("PayPal", [
        (r'paypal\.com/sdk/js', re.IGNORECASE),
    ]),
    ("Hotjar", [
        (r'static\.hotjar\.com/c/hotjar-', re.IGNORECASE),
    ]),
    ("Microsoft Clarity", [
        (r'clarity\.ms/tag/', re.IGNORECASE),
    ]),
    ("Intercom", [
        (r'widget\.intercom\.io', re.IGNORECASE),
        (r'Intercom\s*\(\s*["\']boot["\']', re.IGNORECASE),
    ]),
    ("HubSpot", [
        (r'js\.hs-scripts\.com', re.IGNORECASE),
        (r'hbspt\.forms\.create', re.IGNORECASE),
    ]),
    ("Sentry", [
        (r'browser\.sentry-cdn\.com', re.IGNORECASE),
        (r'Sentry\.init', re.IGNORECASE),
    ]),
]


def init_intel_tables(db):
    """Ensure database schema has page_contents with asset and cloud-shard fields."""
    db.executescript("""
        CREATE TABLE IF NOT EXISTS page_contents (
            url TEXT PRIMARY KEY,
            host TEXT NOT NULL,
            status_code INTEGER DEFAULT 200,
            title TEXT DEFAULT '',
            html TEXT NOT NULL,
            headers_json TEXT DEFAULT '{}',
            signatures_json TEXT DEFAULT '[]',
            content_length INTEGER DEFAULT 0,
            server TEXT DEFAULT '',
            banner TEXT DEFAULT '',
            icon_hash TEXT DEFAULT '',
            ip_address TEXT DEFAULT '',
            port INTEGER DEFAULT 80,
            storage_tier TEXT DEFAULT 'local',
            drive_file_id TEXT DEFAULT '',
            shard_name TEXT DEFAULT '',
            shard_offset INTEGER DEFAULT 0,
            shard_length INTEGER DEFAULT 0,
            scanned_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS page_contents_host ON page_contents(host);
        CREATE INDEX IF NOT EXISTS page_contents_scanned ON page_contents(scanned_at);
    """)

    # Self-healing migration for existing databases
    try:
        cols = {r[1] for r in db.execute("PRAGMA table_info(page_contents)").fetchall()}
        migrations = [
            ("server", "TEXT DEFAULT ''"),
            ("banner", "TEXT DEFAULT ''"),
            ("icon_hash", "TEXT DEFAULT ''"),
            ("ip_address", "TEXT DEFAULT ''"),
            ("port", "INTEGER DEFAULT 80"),
            ("storage_tier", "TEXT DEFAULT 'local'"),
            ("drive_file_id", "TEXT DEFAULT ''"),
            ("shard_name", "TEXT DEFAULT ''"),
            ("shard_offset", "INTEGER DEFAULT 0"),
            ("shard_length", "INTEGER DEFAULT 0"),
        ]
        for col_name, col_def in migrations:
            if col_name not in cols:
                db.execute(f"ALTER TABLE page_contents ADD COLUMN {col_name} {col_def}")
    except Exception:
        pass

    try:
        db.executescript("""
            CREATE INDEX IF NOT EXISTS page_contents_server ON page_contents(server);
            CREATE INDEX IF NOT EXISTS page_contents_status ON page_contents(status_code);
            CREATE INDEX IF NOT EXISTS page_contents_icon ON page_contents(icon_hash);
            CREATE INDEX IF NOT EXISTS page_contents_tier ON page_contents(storage_tier);
        """)
    except Exception:
        pass

    # Check if FTS5 is available and create trigram virtual table
    try:
        db.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS html_intel_fts USING fts5(
                url UNINDEXED,
                host UNINDEXED,
                title,
                html,
                tokenize='trigram'
            )
        """)
    except sqlite3.OperationalError:
        pass


def extract_title(html: str) -> str:
    """Extract <title> from HTML source code."""
    if not html:
        return ""
    match = re.search(r'<title[^>]*>(.*?)</title>', html, re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    raw = match.group(1).strip()
    unescaped = html_module.unescape(raw)
    return re.sub(r'\s+', ' ', unescaped).strip()


def detect_signatures(html: str, headers: dict = None) -> list[str]:
    """Detect technologies and frameworks from HTML source and HTTP headers."""
    detected = set()
    html_lower = html.lower() if html else ""

    # Match regex rules
    if html:
        for name, patterns in SIGNATURE_RULES:
            for pat, flags in patterns:
                if re.search(pat, html, flags):
                    detected.add(name)
                    break

    # Inspect HTTP response headers
    if headers and isinstance(headers, dict):
        server = headers.get("server", "").lower()
        if "nginx" in server:
            detected.add("Nginx")
        if "apache" in server:
            detected.add("Apache")
        if "cloudflare" in server:
            detected.add("Cloudflare")
        if "litespeed" in server or "openlitespeed" in server:
            detected.add("LiteSpeed")
        if "microsoft-iis" in server:
            detected.add("Microsoft-IIS")
        if "caddy" in server:
            detected.add("Caddy")
        if "openresty" in server:
            detected.add("OpenResty")

        xpb = headers.get("x-powered-by", "").lower()
        if "php" in xpb:
            detected.add("PHP")
        if "asp.net" in xpb:
            detected.add("ASP.NET")
        if "next.js" in xpb:
            detected.add("React / Next.js")
        if "express" in xpb:
            detected.add("Express / Node.js")

        link = headers.get("link", "").lower()
        if "api.w.org" in link or "wp-json" in link:
            detected.add("WordPress")

        cookie = headers.get("set-cookie", "").lower()
        if "laravel_session" in cookie:
            detected.add("Laravel")
        if "phpsessid" in cookie:
            detected.add("PHP")
        if "wp-" in cookie or "wordpress" in cookie:
            detected.add("WordPress")

    return sorted(detected)


def extract_snippets(html: str, query: str, max_snippets: int = 4, context_lines: int = 1, max_line_len: int = 300) -> dict:
    """Find line occurrences of query in HTML with context (PublicWWW style)."""
    if not query or not html:
        return {"match_count": 0, "snippets": []}
    lines = html.splitlines()
    matches = []
    q_lower = query.lower()
    total_count = 0
    for idx, line in enumerate(lines):
        line_lower = line.lower()
        pos = line_lower.find(q_lower)
        if pos != -1:
            total_count += 1
            if len(matches) < max_snippets:
                start_ctx = max(0, idx - context_lines)
                end_ctx = min(len(lines), idx + context_lines + 1)
                ctx_lines = []
                for c_idx in range(start_ctx, end_ctx):
                    raw_c_line = lines[c_idx]
                    if len(raw_c_line) > max_line_len:
                        c_line = raw_c_line[:max_line_len] + "…"
                    else:
                        c_line = raw_c_line
                    ctx_lines.append({
                        "line_number": c_idx + 1,
                        "content": c_line,
                        "is_match": (c_idx == idx),
                    })
                matches.append({
                    "line_number": idx + 1,
                    "matched_line": (line[:max_line_len] + "…") if len(line) > max_line_len else line,
                    "context": ctx_lines,
                })
    return {"match_count": total_count, "snippets": matches}


def index_page(
    db,
    url_val: str,
    html_content: str,
    status_code: int = 200,
    headers: dict = None,
    scanned_at: str = None,
    ip_address: str = "",
    icon_hash: str = "",
    server: str = "",
    banner: str = ""
):
    """Index a webpage's asset footprint into the intelligence database."""
    host, url = normalize(url_val)
    if scanned_at is None:
        scanned_at = datetime.now(timezone.utc).isoformat()
    title = extract_title(html_content)
    signatures = detect_signatures(html_content, headers)
    headers_dict = headers or {}
    headers_str = json.dumps(headers_dict)
    sigs_str = json.dumps(signatures)
    content_len = len(html_content.encode("utf-8", errors="replace"))

    if not server and headers_dict:
        server = headers_dict.get("server", "").strip()
    if not banner:
        banner = format_http_banner(status_code, headers_dict)

    port = 443 if url.startswith("https") else 80
    parsed = urlsplit(url)
    if parsed.port:
        port = parsed.port

    with db:
        db.execute("INSERT OR IGNORE INTO sites VALUES (?, ?)", (url, host))
        db.execute("""
            INSERT INTO page_contents(
                url, host, status_code, title, html, headers_json, signatures_json,
                content_length, server, banner, icon_hash, ip_address, port, scanned_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(url) DO UPDATE SET
                host = excluded.host,
                status_code = excluded.status_code,
                title = excluded.title,
                html = CASE WHEN excluded.html != '' THEN excluded.html ELSE page_contents.html END,
                storage_tier = CASE WHEN excluded.html != '' THEN 'local' ELSE page_contents.storage_tier END,
                headers_json = excluded.headers_json,
                signatures_json = excluded.signatures_json,
                content_length = excluded.content_length,
                server = excluded.server,
                banner = excluded.banner,
                icon_hash = CASE WHEN excluded.icon_hash != '' THEN excluded.icon_hash ELSE page_contents.icon_hash END,
                ip_address = CASE WHEN excluded.ip_address != '' THEN excluded.ip_address ELSE page_contents.ip_address END,
                port = excluded.port,
                scanned_at = excluded.scanned_at
        """, (url, host, status_code, title, html_content, headers_str, sigs_str,
              content_len, server, banner, icon_hash, ip_address, port, scanned_at))

        # Update FTS5 if available
        try:
            db.execute("DELETE FROM html_intel_fts WHERE url=?", (url,))
            db.execute("INSERT INTO html_intel_fts(url, host, title, html) VALUES (?, ?, ?, ?)",
                       (url, host, title, html_content))
        except sqlite3.OperationalError:
            pass

    return {
        "url": url,
        "host": host,
        "status_code": status_code,
        "title": title,
        "server": server,
        "banner": banner,
        "icon_hash": icon_hash,
        "ip_address": ip_address,
        "port": port,
        "signatures": signatures,
        "content_length": content_len,
        "scanned_at": scanned_at,
    }


def index_pages_batch(db, records: list[dict]) -> list[dict]:
    """Index a batch of pages in a single SQLite transaction for max throughput."""
    if not records:
        return []
    results = []
    with db:
        for rec in records:
            url_val = rec["url"]
            html_content = rec.get("html", "")
            status_code = rec.get("status_code", 200)
            headers = rec.get("headers") or {}
            scanned_at = rec.get("scanned_at") or datetime.now(timezone.utc).isoformat()
            ip_address = rec.get("ip_address", "")
            icon_hash = rec.get("icon_hash", "")
            server = rec.get("server", "") or headers.get("server", "").strip()
            banner = rec.get("banner", "") or format_http_banner(status_code, headers)

            try:
                host, url = normalize(url_val)
            except Exception:
                continue

            title = rec.get("title") or extract_title(html_content)
            signatures = rec.get("signatures") or detect_signatures(html_content, headers)
            headers_str = json.dumps(headers)
            sigs_str = json.dumps(signatures)
            content_len = rec.get("content_length") or len(html_content.encode("utf-8", errors="replace"))

            port = 443 if url.startswith("https") else 80
            parsed = urlsplit(url)
            if parsed.port:
                port = parsed.port

            db.execute("INSERT OR IGNORE INTO sites VALUES (?, ?)", (url, host))
            db.execute("""
                INSERT INTO page_contents(
                    url, host, status_code, title, html, headers_json, signatures_json,
                    content_length, server, banner, icon_hash, ip_address, port, scanned_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    host = excluded.host,
                    status_code = excluded.status_code,
                    title = excluded.title,
                    html = CASE WHEN excluded.html != '' THEN excluded.html ELSE page_contents.html END,
                    storage_tier = CASE WHEN excluded.html != '' THEN 'local' ELSE page_contents.storage_tier END,
                    headers_json = excluded.headers_json,
                    signatures_json = excluded.signatures_json,
                    content_length = excluded.content_length,
                    server = excluded.server,
                    banner = excluded.banner,
                    icon_hash = CASE WHEN excluded.icon_hash != '' THEN excluded.icon_hash ELSE page_contents.icon_hash END,
                    ip_address = CASE WHEN excluded.ip_address != '' THEN excluded.ip_address ELSE page_contents.ip_address END,
                    port = excluded.port,
                    scanned_at = excluded.scanned_at
            """, (url, host, status_code, title, html_content, headers_str, sigs_str,
                  content_len, server, banner, icon_hash, ip_address, port, scanned_at))

            results.append({
                "url": url,
                "host": host,
                "status_code": status_code,
                "title": title,
                "server": server,
                "banner": banner,
                "icon_hash": icon_hash,
                "signatures": signatures,
                "content_length": content_len,
                "scanned_at": scanned_at,
            })
    return results


# Regex for parsing Shodan & FOFA dork syntax tokens
DORK_TOKEN_RE = re.compile(
    r'(?P<neg>!|-)?(?P<field>[a-zA-Z_]+)(?::|=|!=)(?:\"(?P<val_q1>[^\"]*)\"|\'(?P<val_q2>[^\']*)\'|(?P<val_bare>[^\s&|()]+))|'
    r'\"(?P<phrase>[^\"]+)\"|\'(?P<sphrase>[^\']+)\'|(?P<word>[^\s&|()]+)'
)


def parse_dork_query(q: str) -> list[dict]:
    """Parse a FOFA / Shodan search query string into structured dork filter terms."""
    if not q:
        return []
    terms = []
    for m in DORK_TOKEN_RE.finditer(q):
        d = m.groupdict()
        if d.get("field"):
            val = d["val_q1"] if d["val_q1"] is not None else (d["val_q2"] if d["val_q2"] is not None else d["val_bare"])
            is_neg = bool(d.get("neg")) or ("!=" in m.group(0))
            field = d["field"].lower()
            terms.append({"field": field, "value": val, "negated": is_neg})
        elif d.get("phrase") or d.get("sphrase") or d.get("word"):
            w = d.get("phrase") or d.get("sphrase") or d.get("word")
            if w.upper() in ("AND", "&&", "OR", "||"):
                continue
            terms.append({"field": "text", "value": w, "negated": False})
    return terms


def search_intel(db, query: str = "", signature: str = "", page: int = 1, limit: int = 25, with_facets: bool = True) -> dict:
    """Cyberspace search engine supporting Shodan & FOFA dork queries, HTML snippets, and live facets."""
    query = (query or "").strip()
    signature = (signature or "").strip()
    offset = max(0, (page - 1) * limit)

    init_intel_tables(db)
    db.row_factory = sqlite3.Row

    dork_terms = parse_dork_query(query)
    if signature and not any(t["field"] in ("app", "tech", "signature") for t in dork_terms):
        dork_terms.append({"field": "app", "value": signature, "negated": False})

    where_clauses = ["1=1"]
    params = []
    text_targets = []

    for t in dork_terms:
        field = t["field"]
        val = t["value"]
        neg = t["negated"]

        clause = None
        if field == "title":
            clause = "instr(lower(p.title), lower(?)) > 0"
            params.append(val)
        elif field in ("server",):
            clause = "(instr(lower(coalesce(p.server, '')), lower(?)) > 0 OR instr(lower(p.headers_json), lower(?)) > 0)"
            params.extend([val, val])
        elif field in ("header", "headers"):
            clause = "instr(lower(p.headers_json), lower(?)) > 0"
            params.append(val)
        elif field in ("body", "html"):
            clause = "instr(lower(p.html), lower(?)) > 0"
            params.append(val)
            text_targets.append(val)
        elif field in ("app", "tech", "signature"):
            clause = "p.signatures_json LIKE ?"
            params.append(f'%"{val}"%')
        elif field in ("status_code", "status"):
            try:
                code_int = int(val)
                clause = "p.status_code = ?"
                params.append(code_int)
            except ValueError:
                clause = "1=1"
        elif field in ("host", "domain"):
            clause = "instr(lower(p.host), lower(?)) > 0"
            params.append(val)
        elif field in ("port",):
            try:
                port_int = int(val)
                clause = "p.port = ?"
                params.append(port_int)
            except ValueError:
                clause = "1=1"
        elif field in ("icon_hash", "icon"):
            clause = "p.icon_hash = ?"
            params.append(str(val))
        elif field in ("ip", "ip_address"):
            clause = "p.ip_address LIKE ?"
            params.append(f"%{val}%")
        elif field in ("tier", "storage_tier"):
            clause = "lower(coalesce(p.storage_tier, 'local')) = lower(?)"
            params.append(val)
        elif field == "text":
            clause = "(instr(lower(p.title), lower(?)) > 0 OR instr(lower(p.host), lower(?)) > 0 OR instr(lower(coalesce(p.server, '')), lower(?)) > 0 OR instr(lower(p.html), lower(?)) > 0)"
            params.extend([val, val, val, val])
            text_targets.append(val)

        if clause:
            if neg:
                where_clauses.append(f"NOT ({clause})")
            else:
                where_clauses.append(clause)

    where_sql = " AND ".join(where_clauses)

    # 1. Total matching count
    count_sql = f"SELECT count(*) FROM page_contents p WHERE {where_sql}"
    count_row = db.execute(count_sql, params).fetchone()
    total = count_row[0] if count_row else 0

    # 2. Fetch paginated results
    fetch_sql = f"""
        SELECT p.url, p.host, p.title, p.status_code, p.content_length, p.scanned_at,
               p.server, p.banner, p.icon_hash, p.ip_address, p.port,
               coalesce(p.storage_tier, 'local') as storage_tier,
               coalesce(p.drive_file_id, '') as drive_file_id,
               coalesce(p.shard_name, '') as shard_name,
               p.signatures_json, p.headers_json, p.html
        FROM page_contents p
        WHERE {where_sql}
        ORDER BY p.scanned_at DESC
        LIMIT ? OFFSET ?
    """
    rows = db.execute(fetch_sql, params + [limit, offset]).fetchall()

    items = []
    primary_target = text_targets[0] if text_targets else ""

    for r in rows:
        sigs = json.loads(r["signatures_json"]) if r["signatures_json"] else []
        hdrs = json.loads(r["headers_json"]) if r["headers_json"] else {}
        html_str = r["html"] or ""

        banner_str = r["banner"]
        if not banner_str:
            banner_str = format_http_banner(r["status_code"], hdrs)

        snips = {"match_count": 0, "snippets": []}
        if primary_target and html_str:
            snips = extract_snippets(html_str, primary_target)
        elif html_str:
            # First few lines as fallback preview
            lines = [line.strip() for line in html_str.splitlines()[:8] if line.strip()][:2]
            snips = {
                "match_count": 1,
                "snippets": [{
                    "line_number": idx + 1,
                    "matched_line": line[:150],
                    "context": [{"line_number": idx + 1, "content": line[:150], "is_match": True}]
                } for idx, line in enumerate(lines)]
            }

        items.append({
            "url": r["url"],
            "host": r["host"],
            "title": r["title"] or r["host"],
            "status_code": r["status_code"],
            "server": r["server"] or hdrs.get("server", ""),
            "banner": banner_str,
            "icon_hash": r["icon_hash"] or "",
            "ip_address": r["ip_address"] or "",
            "port": r["port"] or (443 if r["url"].startswith("https") else 80),
            "storage_tier": r["storage_tier"],
            "drive_file_id": r["drive_file_id"],
            "shard_name": r["shard_name"],
            "content_length": r["content_length"],
            "scanned_at": r["scanned_at"],
            "signatures": sigs,
            "headers": hdrs,
            "match_count": snips["match_count"],
            "snippets": snips["snippets"],
        })

    # 3. Calculate Real-time Shodan / FOFA Facets
    facets = {
        "top_servers": [],
        "top_apps": [],
        "top_status_codes": [],
        "top_hosts": [],
    }

    if with_facets:
        try:
            # Top Web Servers
            srv_sql = f"""
                SELECT p.server as name, count(*) as count
                FROM page_contents p
                WHERE {where_sql} AND p.server != ''
                GROUP BY p.server
                ORDER BY count DESC
                LIMIT 8
            """
            srv_rows = db.execute(srv_sql, params).fetchall()
            facets["top_servers"] = [{"name": r["name"], "count": r["count"]} for r in srv_rows]

            # Top Status Codes
            sc_sql = f"""
                SELECT p.status_code as code, count(*) as count
                FROM page_contents p
                WHERE {where_sql} AND p.status_code > 0
                GROUP BY p.status_code
                ORDER BY count DESC
                LIMIT 6
            """
            sc_rows = db.execute(sc_sql, params).fetchall()
            facets["top_status_codes"] = [{"code": r["code"], "count": r["count"]} for r in sc_rows]

            # Top Host Domains
            host_sql = f"""
                SELECT p.host as name, count(*) as count
                FROM page_contents p
                WHERE {where_sql}
                GROUP BY p.host
                ORDER BY count DESC
                LIMIT 6
            """
            host_rows = db.execute(host_sql, params).fetchall()
            facets["top_hosts"] = [{"name": r["name"], "count": r["count"]} for r in host_rows]

            # Top Technology Applications (Aggregated from sample)
            app_sample_sql = f"""
                SELECT p.signatures_json
                FROM page_contents p
                WHERE {where_sql}
                LIMIT 500
            """
            app_rows = db.execute(app_sample_sql, params).fetchall()
            app_map = {}
            for ar in app_rows:
                try:
                    for s in json.loads(ar[0] or "[]"):
                        app_map[s] = app_map.get(s, 0) + 1
                except Exception:
                    pass
            facets["top_apps"] = sorted([{"name": k, "count": v} for k, v in app_map.items()], key=lambda x: -x["count"])[:10]
        except Exception:
            pass

    return {
        "query": query,
        "signature": signature,
        "dorks": dork_terms,
        "total": total,
        "page": page,
        "limit": limit,
        "has_more": (offset + len(items)) < total,
        "items": items,
        "facets": facets,
    }


def get_signatures_summary(db) -> list[dict]:
    """Return count of occurrences of each technology signature across page_contents."""
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute("SELECT signatures_json FROM page_contents WHERE signatures_json != '[]'").fetchall()
    except sqlite3.OperationalError:
        return []

    counts = {}
    for r in rows:
        try:
            sigs = json.loads(r["signatures_json"])
            for s in sigs:
                counts[s] = counts.get(s, 0) + 1
        except Exception:
            pass

    all_rule_names = [rule[0] for rule in SIGNATURE_RULES]
    for name in all_rule_names:
        if name not in counts:
            counts[name] = 0

    return sorted([{"name": k, "count": v} for k, v in counts.items()], key=lambda x: (-x["count"], x["name"]))


def fetch_and_index_url(db, target_url: str, timeout: int = 10, max_size: int = 2 * 1024 * 1024) -> dict:
    """Fetch live web page, resolve IP, compute favicon hash, and index asset fingerprint."""
    _, norm_url = normalize(target_url)
    parsed = urlsplit(norm_url)
    host = parsed.netloc

    ip_address = ""
    try:
        ip_address = socket.gethostbyname(host)
    except Exception:
        pass

    req = urllib.request.Request(
        norm_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 (compatible; CyberspaceIntel/2.0)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
        }
    )
    status_code = 200
    headers = {}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            status_code = response.status
            for k, v in response.headers.items():
                headers[k.lower()] = v
            content_bytes = response.read(max_size)
    except urllib.error.HTTPError as e:
        status_code = e.code
        for k, v in e.headers.items():
            headers[k.lower()] = v
        content_bytes = e.read(max_size)
    except Exception as e:
        raise RuntimeError(f"Failed to fetch {norm_url}: {e}")

    # Determine encoding
    encoding = "utf-8"
    content_type = headers.get("content-type", "")
    if "charset=" in content_type.lower():
        encoding = content_type.lower().split("charset=")[-1].split(";")[0].strip()

    try:
        html_str = content_bytes.decode(encoding, errors="replace")
    except Exception:
        html_str = content_bytes.decode("utf-8", errors="replace")

    # Try to fetch and hash favicon for icon_hash
    icon_hash = ""
    fav_url = urljoin(norm_url, "/favicon.ico")
    fav_match = re.search(r'<link[^>]+rel=["\'](?:shortcut )?icon["\'][^>]+href=["\']([^"\']+)["\']', html_str, re.IGNORECASE)
    if fav_match:
        fav_url = urljoin(norm_url, fav_match.group(1))

    try:
        fav_req = urllib.request.Request(
            fav_url,
            headers={"User-Agent": "Mozilla/5.0 (compatible; CyberspaceIntel/2.0)"}
        )
        with urllib.request.urlopen(fav_req, timeout=3) as fav_resp:
            if fav_resp.status == 200:
                icon_hash = calculate_favicon_hash(fav_resp.read(65536))
    except Exception:
        pass

    return index_page(
        db,
        norm_url,
        html_str,
        status_code=status_code,
        headers=headers,
        ip_address=ip_address,
        icon_hash=icon_hash,
    )
