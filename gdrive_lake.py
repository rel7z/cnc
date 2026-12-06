#!/usr/bin/env python3
"""Google Drive 1TB+ Sharded Cloud Data Lake & Byte-Range Streaming Engine for Internet Map."""
from collections import OrderedDict
from contextlib import closing
from datetime import datetime, timezone
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from intel import init_intel_tables

DEFAULT_LAKE_FOLDER = "InternetMap-Lake"
SHARD_FOLDER_NAME = "shards"
INDEX_FOLDER_NAME = "indexes"
MANIFEST_FILENAME = "manifest.json"
DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MiB resumable upload chunks

_OFFLOAD_LOCK = threading.Lock()
_PAYLOAD_LRU_LOCK = threading.Lock()
_PAYLOAD_LRU: "OrderedDict[tuple[str, int, int], dict]" = OrderedDict()
_PAYLOAD_LRU_MAX = 128


class DriveError(RuntimeError):
    """Raised when Google Drive API operations fail."""


def _validate_origin(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return url.rstrip("/")
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return url.rstrip("/")
    raise DriveError(f"Refusing unsafe Google Drive endpoint origin: {url}")


def get_cloud_config_path(database_path: Path) -> Path:
    db_p = Path(database_path).resolve()
    data_dir = db_p.parent if db_p.parent.name == "data" else db_p.parent
    return data_dir / "cloud-config.json"


def load_cloud_config(database_path: Path) -> dict:
    """Load non-secret cloud storage and orchestrator policy."""
    defaults = {
        "storage_mode": "drive_lake",  # "drive_lake" (zero-local raw storage) | "hybrid" | "local"
        "auto_offload": True,
        "local_spill_cap_mb": 128,
        "shard_target_mb": 32,
        "parent_folder_id": os.environ.get("INTERNET_MAP_GDRIVE_FOLDER_ID", ""),
        "lake_folder_name": DEFAULT_LAKE_FOLDER,
        "cnc_url": os.environ.get("INTERNET_MAP_CNC_URL", ""),
    }
    cfg_path = get_cloud_config_path(database_path)
    if cfg_path.is_file():
        try:
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k in defaults:
                    if k in saved and saved[k] is not None:
                        defaults[k] = saved[k]
        except Exception:
            pass
    if not defaults["parent_folder_id"]:
        creds = resolve_drive_credentials(database_path)
        if creds.get("parent_folder_id"):
            defaults["parent_folder_id"] = creds["parent_folder_id"]
    return defaults


def save_cloud_config(database_path: Path, patch: dict) -> dict:
    """Atomically save cloud policy with 0600 permissions (never writes secrets here)."""
    cfg_path = get_cloud_config_path(database_path)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    current = load_cloud_config(database_path)

    if "storage_mode" in patch:
        mode = str(patch["storage_mode"])
        if mode not in ("drive_lake", "hybrid", "local"):
            raise ValueError("storage_mode must be drive_lake, hybrid, or local")
        current["storage_mode"] = mode
    if "auto_offload" in patch:
        current["auto_offload"] = bool(patch["auto_offload"])
    if "local_spill_cap_mb" in patch:
        current["local_spill_cap_mb"] = max(1, min(65536, int(patch["local_spill_cap_mb"])))
    if "shard_target_mb" in patch:
        current["shard_target_mb"] = max(1, min(512, int(patch["shard_target_mb"])))
    if "parent_folder_id" in patch:
        fid = str(patch["parent_folder_id"]).strip()
        if any(c in fid for c in "\r\n "):
            raise ValueError("Invalid Drive folder ID")
        current["parent_folder_id"] = fid
    if "lake_folder_name" in patch and patch["lake_folder_name"]:
        name = str(patch["lake_folder_name"]).strip().replace("/", "-")
        current["lake_folder_name"] = name[:80]
    if "cnc_url" in patch:
        url = str(patch["cnc_url"]).strip()
        if url:
            url = _validate_origin(url)
        current["cnc_url"] = url

    tmp = cfg_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    os.replace(tmp, cfg_path)
    return current


def resolve_drive_credentials(database_path: Path = None) -> dict:
    """Resolve Google Drive OAuth credentials from env, runtime profile, CNC Manager, or /opt/cnc."""
    env_cid = os.environ.get("INTERNET_MAP_GDRIVE_CLIENT_ID", "").strip()
    env_sec = os.environ.get("INTERNET_MAP_GDRIVE_CLIENT_SECRET", "").strip()
    env_ref = os.environ.get("INTERNET_MAP_GDRIVE_REFRESH_TOKEN", "").strip()
    env_acc = os.environ.get("INTERNET_MAP_GDRIVE_ACCESS_TOKEN", "").strip()
    env_folder = os.environ.get("INTERNET_MAP_GDRIVE_FOLDER_ID", "").strip()

    if env_cid and env_sec and (env_ref or env_acc):
        return {
            "source": "environment",
            "client_id": env_cid,
            "client_secret": env_sec,
            "refresh_token": env_ref,
            "access_token": env_acc,
            "parent_folder_id": env_folder,
            "preferred_account": "",
        }

    candidates = []
    if database_path:
        db_p = Path(database_path).resolve()
        data_dir = db_p.parent if db_p.parent.name == "data" else db_p.parent
        candidates.append(("runtime", data_dir / ".drive-oauth-runtime.json"))
    candidates.append(("cnc_manager", Path.home() / "Library/Application Support/CNC Manager/drive-oauth-profile.json"))
    candidates.append(("cnc_config_linux", Path.home() / ".config/cnc-manager/drive-oauth-profile.json"))

    for source_name, path in candidates:
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                tok = raw.get("oauth_token") or raw
                cid = raw.get("client_id", "")
                sec = raw.get("client_secret", "")
                ref = tok.get("refresh_token", "") or raw.get("refresh_token", "")
                acc = tok.get("access_token", "") or raw.get("access_token", "")
                if cid and sec and (ref or acc):
                    return {
                        "source": source_name,
                        "client_id": cid,
                        "client_secret": sec,
                        "refresh_token": ref,
                        "access_token": acc,
                        "parent_folder_id": env_folder or raw.get("parent_folder_id", ""),
                        "preferred_account": raw.get("preferred_account", ""),
                    }
            except Exception:
                pass

    # Fallback: /opt/cnc/config.json + token_path
    cnc_cfg = Path("/opt/cnc/config.json")
    if cnc_cfg.is_file():
        try:
            gd = json.loads(cnc_cfg.read_text(encoding="utf-8")).get("gdrive", {})
            tok_path = Path(gd.get("token_path") or (Path(gd.get("watch_dir", "/opt/cnc/merged")) / ".gdrive_token.json"))
            if tok_path.is_file():
                tok = json.loads(tok_path.read_text(encoding="utf-8"))
                if gd.get("client_id") and gd.get("client_secret") and (tok.get("refresh_token") or tok.get("access_token")):
                    return {
                        "source": "opt_cnc",
                        "client_id": gd["client_id"],
                        "client_secret": gd["client_secret"],
                        "refresh_token": tok.get("refresh_token", ""),
                        "access_token": tok.get("access_token", ""),
                        "parent_folder_id": env_folder or gd.get("parent_folder_id", ""),
                        "preferred_account": "",
                    }
        except Exception:
            pass

    return {
        "source": "none",
        "client_id": "",
        "client_secret": "",
        "refresh_token": "",
        "access_token": "",
        "parent_folder_id": env_folder,
        "preferred_account": "",
    }


def save_runtime_drive_credentials(database_path: Path, client_id: str, client_secret: str, refresh_token: str, parent_folder_id: str = "") -> None:
    """Save Drive OAuth credentials atomically with strict 0600 permissions inside gitignored data dir."""
    db_p = Path(database_path).resolve()
    data_dir = db_p.parent if db_p.parent.name == "data" else db_p.parent
    data_dir.mkdir(parents=True, exist_ok=True)
    target = data_dir / ".drive-oauth-runtime.json"
    payload = {
        "client_id": client_id.strip(),
        "client_secret": client_secret.strip(),
        "refresh_token": refresh_token.strip(),
        "parent_folder_id": parent_folder_id.strip(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.chmod(0o600)
    os.replace(tmp, target)


def init_lake_tables(db: sqlite3.Connection) -> None:
    """Initialize cloud_shards, cloud_lake_meta, and shard pointer columns on page_contents."""
    init_intel_tables(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS cloud_shards (
            shard_id TEXT PRIMARY KEY,
            shard_name TEXT NOT NULL,
            drive_file_id TEXT NOT NULL,
            parent_folder_id TEXT DEFAULT '',
            record_count INTEGER NOT NULL DEFAULT 0,
            raw_bytes INTEGER NOT NULL DEFAULT 0,
            compressed_bytes INTEGER NOT NULL DEFAULT 0,
            sha256 TEXT NOT NULL,
            min_url TEXT DEFAULT '',
            max_url TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            status TEXT DEFAULT 'uploaded'
        );
        CREATE INDEX IF NOT EXISTS cloud_shards_created ON cloud_shards(created_at DESC);

        CREATE TABLE IF NOT EXISTS cloud_lake_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
    """)

    try:
        cols = {r[1] for r in db.execute("PRAGMA table_info(page_contents)").fetchall()}
        if "storage_tier" not in cols:
            db.execute("ALTER TABLE page_contents ADD COLUMN storage_tier TEXT DEFAULT 'local'")
        if "drive_file_id" not in cols:
            db.execute("ALTER TABLE page_contents ADD COLUMN drive_file_id TEXT DEFAULT ''")
        if "shard_name" not in cols:
            db.execute("ALTER TABLE page_contents ADD COLUMN shard_name TEXT DEFAULT ''")
        if "shard_offset" not in cols:
            db.execute("ALTER TABLE page_contents ADD COLUMN shard_offset INTEGER DEFAULT 0")
        if "shard_length" not in cols:
            db.execute("ALTER TABLE page_contents ADD COLUMN shard_length INTEGER DEFAULT 0")
        db.execute("CREATE INDEX IF NOT EXISTS page_contents_tier ON page_contents(storage_tier)")
        db.execute("CREATE INDEX IF NOT EXISTS page_contents_drive_file ON page_contents(drive_file_id)")
    except Exception:
        pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class GoogleDriveClient:
    """Google Drive v3 HTTP client with OAuth refresh, Resumable Chunk Upload, and Byte-Range Read."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str = "",
        access_token: str = "",
        oauth_base: str = "https://oauth2.googleapis.com",
        drive_api_base: str = "https://www.googleapis.com/drive/v3",
        drive_upload_base: str = "https://www.googleapis.com/upload/drive/v3",
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self._access_token = access_token
        self._expires_at = 0.0
        self.oauth_base = _validate_origin(oauth_base)
        self.drive_api_base = _validate_origin(drive_api_base)
        self.drive_upload_base = _validate_origin(drive_upload_base)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        self._lock = threading.Lock()

    def get_access_token(self, force_refresh: bool = False) -> str:
        with self._lock:
            now = time.time()
            if not force_refresh and self._access_token and (now < self._expires_at - 30):
                return self._access_token
            if not self.refresh_token:
                if self._access_token:
                    return self._access_token
                raise DriveError("Google Drive refresh_token missing; authorize Drive first")
            body = urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "refresh_token": self.refresh_token,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            }).encode("utf-8")
            req = urllib.request.Request(f"{self.oauth_base}/token", data=body, method="POST")
            try:
                with self._opener.open(req, timeout=20) as resp:
                    tok = json.load(resp)
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", errors="replace")[:300]
                raise DriveError(f"Drive OAuth refresh failed ({e.code}): {detail}") from None
            except Exception as e:
                raise DriveError(f"Drive OAuth request error: {e}") from None

            self._access_token = tok["access_token"]
            self._expires_at = now + int(tok.get("expires_in", 3500))
            return self._access_token

    def _request_json(self, method: str, url: str, payload: dict = None, timeout: int = 30) -> dict:
        for attempt in range(2):
            token = self.get_access_token(force_refresh=(attempt == 1))
            headers = {"Authorization": f"Bearer {token}"}
            data = None
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0 and self.refresh_token:
                    continue
                detail = e.read().decode("utf-8", errors="replace")[:300]
                raise DriveError(f"Drive API {method} HTTP {e.code}: {detail}") from None
            except Exception as e:
                raise DriveError(f"Drive API request failed: {e}") from None
        raise DriveError("Drive API authorization failed")

    def about(self) -> dict:
        url = f"{self.drive_api_base}/about?fields=user(emailAddress,displayName),storageQuota"
        return self._request_json("GET", url, timeout=20)

    def list_files(self, folder_id: str = "", name_filter: str = "", page_size: int = 100) -> list[dict]:
        clauses = ["trashed=false"]
        if folder_id:
            esc = folder_id.replace("'", "\\'")
            clauses.append(f"'{esc}' in parents")
        if name_filter:
            esc = name_filter.replace("'", "\\'")
            clauses.append(f"name='{esc}'")
        q = " and ".join(clauses)
        params = urllib.parse.urlencode({
            "q": q,
            "fields": "files(id,name,mimeType,size,md5Checksum,createdTime,modifiedTime,parents)",
            "pageSize": min(1000, max(1, page_size)),
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "orderBy": "modifiedTime desc",
        })
        data = self._request_json("GET", f"{self.drive_api_base}/files?{params}", timeout=30)
        return data.get("files", [])

    def ensure_folder(self, name: str, parent_id: str = "") -> str:
        clauses = [
            "trashed=false",
            "mimeType='application/vnd.google-apps.folder'",
            "name='" + name.replace("'", "\\'") + "'",
        ]
        if parent_id:
            clauses.append("'" + parent_id.replace("'", "\\'") + "' in parents")
        params = urllib.parse.urlencode({
            "q": " and ".join(clauses),
            "fields": "files(id,name)",
            "pageSize": 5,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        })
        existing = self._request_json("GET", f"{self.drive_api_base}/files?{params}").get("files", [])
        if existing:
            return existing[0]["id"]

        meta: dict = {
            "name": name,
            "mimeType": "application/vnd.google-apps.folder",
        }
        if parent_id:
            meta["parents"] = [parent_id]
        created = self._request_json(
            "POST",
            f"{self.drive_api_base}/files?supportsAllDrives=true&fields=id,name",
            payload=meta,
        )
        return created["id"]

    def ensure_lake_hierarchy(self, root_parent_id: str = "", lake_name: str = DEFAULT_LAKE_FOLDER) -> dict:
        lake_id = self.ensure_folder(lake_name, root_parent_id)
        shards_id = self.ensure_folder(SHARD_FOLDER_NAME, lake_id)
        indexes_id = self.ensure_folder(INDEX_FOLDER_NAME, lake_id)
        datasets_id = self.ensure_folder("datasets", lake_id)
        return {"lake_id": lake_id, "shards_id": shards_id, "indexes_id": indexes_id, "datasets_id": datasets_id}

    def resumable_upload(
        self,
        local_path: Path,
        filename: str,
        folder_id: str,
        mime_type: str = "application/octet-stream",
        description: str = "",
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> dict:
        """Stream a file to Google Drive using uploadType=resumable in bounded memory chunks."""
        local_path = Path(local_path)
        total_size = local_path.stat().st_size
        if total_size == 0:
            raise DriveError("Cannot upload empty file")
        # Resumable upload chunk size must be multiple of 256 KiB per Google Drive spec (except final chunk)
        granularity = 256 * 1024
        chunk_size = max(granularity, (chunk_size // granularity) * granularity)

        token = self.get_access_token()
        meta: dict = {"name": filename, "mimeType": mime_type}
        if folder_id:
            meta["parents"] = [folder_id]
        if description:
            meta["description"] = description

        init_url = f"{self.drive_upload_base}/files?uploadType=resumable&supportsAllDrives=true&fields=id,name,size,md5Checksum"
        meta_bytes = json.dumps(meta).encode("utf-8")
        init_req = urllib.request.Request(
            init_url,
            data=meta_bytes,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": mime_type,
                "X-Upload-Content-Length": str(total_size),
            },
        )
        try:
            with self._opener.open(init_req, timeout=30) as resp:
                upload_uri = resp.headers.get("Location")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:300]
            raise DriveError(f"Drive resumable init failed ({e.code}): {detail}") from None
        if not upload_uri:
            raise DriveError("Drive resumable session did not return Location URI")
        _validate_origin(upload_uri)

        offset = 0
        final_meta = None
        with local_path.open("rb") as stream:
            while offset < total_size:
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                end = offset + len(chunk) - 1
                headers = {
                    "Authorization": f"Bearer {self.get_access_token()}",
                    "Content-Length": str(len(chunk)),
                    "Content-Type": mime_type,
                    "Content-Range": f"bytes {offset}-{end}/{total_size}",
                }
                for attempt in range(4):
                    req = urllib.request.Request(upload_uri, data=chunk, headers=headers, method="PUT")
                    try:
                        with self._opener.open(req, timeout=180) as resp:
                            body = resp.read()
                            if resp.status in (200, 201):
                                final_meta = json.loads(body) if body else {"id": "", "name": filename, "size": str(total_size)}
                            break
                    except urllib.error.HTTPError as e:
                        if e.code == 308:
                            # 308 Resume Incomplete indicates chunk was accepted
                            break
                        if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        detail = e.read().decode("utf-8", errors="replace")[:300]
                        raise DriveError(f"Drive chunk upload failed at byte {offset} ({e.code}): {detail}") from None
                offset += len(chunk)

        if not final_meta or not final_meta.get("id"):
            raise DriveError("Drive resumable upload finished without returning file metadata")
        return final_meta

    def upsert_json(self, filename: str, payload_obj: dict, folder_id: str) -> dict:
        """Create or update a small JSON document (e.g., manifest.json) in a Drive folder."""
        raw = (json.dumps(payload_obj, indent=2) + "\n").encode("utf-8")
        existing = self.list_files(folder_id=folder_id, name_filter=filename, page_size=5)
        with tempfile.NamedTemporaryFile(prefix=".im-json-", suffix=".json", delete=False) as tf:
            tf.write(raw)
            tmp_path = Path(tf.name)
        try:
            if existing:
                file_id = existing[0]["id"]
                token = self.get_access_token()
                url = f"{self.drive_upload_base}/files/{urllib.parse.quote(file_id, safe='')}?uploadType=media&supportsAllDrives=true&fields=id,name,size,md5Checksum"
                req = urllib.request.Request(
                    url,
                    data=raw,
                    method="PATCH",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json; charset=UTF-8",
                    },
                )
                with self._opener.open(req, timeout=30) as resp:
                    return json.load(resp)
            return self.resumable_upload(tmp_path, filename, folder_id, mime_type="application/json")
        finally:
            tmp_path.unlink(missing_ok=True)

    def range_download(self, file_id: str, offset: int, length: int) -> bytes:
        """Fetch an exact compressed byte range from Google Drive (HTTP 206 Partial Content)."""
        if offset < 0 or length <= 0:
            raise ValueError("Invalid byte range requested")
        url = f"{self.drive_api_base}/files/{urllib.parse.quote(file_id, safe='')}?alt=media&supportsAllDrives=true"
        range_hdr = f"bytes={offset}-{offset + length - 1}"
        for attempt in range(2):
            token = self.get_access_token(force_refresh=(attempt == 1))
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {token}", "Range": range_hdr},
                method="GET",
            )
            try:
                with self._opener.open(req, timeout=30) as resp:
                    data = resp.read()
                    if resp.status == 200 and len(data) > length:
                        return data[offset:offset + length]
                    return data
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0 and self.refresh_token:
                    continue
                detail = e.read().decode("utf-8", errors="replace")[:300]
                raise DriveError(f"Drive range download HTTP {e.code}: {detail}") from None
            except Exception as e:
                raise DriveError(f"Drive range download error: {e}") from None
        raise DriveError("Drive range authorization failed")

    def download_to_path(self, file_id: str, dest: Path, max_bytes: int = 2 << 30) -> Path:
        """Stream a Drive file to disk without loading all bytes into RAM."""
        dest = Path(dest)
        url = f"{self.drive_api_base}/files/{urllib.parse.quote(file_id, safe='')}?alt=media&supportsAllDrives=true"
        for attempt in range(2):
            token = self.get_access_token(force_refresh=(attempt == 1))
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"}, method="GET")
            try:
                with self._opener.open(req, timeout=180) as resp, dest.open("wb") as out:
                    total = 0
                    while block := resp.read(1 << 20):
                        total += len(block)
                        if total > max_bytes:
                            raise DriveError("Downloaded Drive object exceeds limit")
                        out.write(block)
                    return dest
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0 and self.refresh_token:
                    continue
                raise DriveError(f"Drive download HTTP {e.code}") from None
        raise DriveError("Drive download failed")


def build_drive_client(database_path: Path = None, overrides: dict = None) -> tuple[GoogleDriveClient | None, dict]:
    """Instantiate GoogleDriveClient from resolved credentials (or optional test overrides)."""
    creds = resolve_drive_credentials(database_path)
    if overrides:
        creds.update({k: v for k, v in overrides.items() if v})
    if not creds.get("client_id") or not creds.get("client_secret") or not (creds.get("refresh_token") or creds.get("access_token")):
        return None, creds
    client = GoogleDriveClient(
        client_id=creds["client_id"],
        client_secret=creds["client_secret"],
        refresh_token=creds.get("refresh_token", ""),
        access_token=creds.get("access_token", ""),
        oauth_base=creds.get("oauth_base", "https://oauth2.googleapis.com"),
        drive_api_base=creds.get("drive_api_base", "https://www.googleapis.com/drive/v3"),
        drive_upload_base=creds.get("drive_upload_base", "https://www.googleapis.com/upload/drive/v3"),
    )
    return client, creds


def offload_local_payloads(
    database_path: Path,
    client: GoogleDriveClient = None,
    batch_limit: int = 5000,
    min_records: int = 1,
    evict_local: bool = True,
) -> dict:
    """Flush raw HTML payloads from local SQLite into block-framed Google Drive shards and evict local blobs."""
    database_path = Path(database_path).resolve()
    cfg = load_cloud_config(database_path)
    if client is None:
        client, _ = build_drive_client(database_path)
    if client is None:
        return {"success": False, "error": "Google Drive is not configured or authorized"}

    with _OFFLOAD_LOCK:
        with sqlite3.connect(database_path, timeout=30.0) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout = 30000")
            init_lake_tables(db)
            rows = db.execute("""
                SELECT url, host, status_code, title, html, headers_json, signatures_json,
                       content_length, server, banner, icon_hash, ip_address, port, scanned_at
                FROM page_contents
                WHERE html != '' AND html IS NOT NULL
                ORDER BY scanned_at ASC, url ASC
                LIMIT ?
            """, (batch_limit,)).fetchall()

        if len(rows) < min_records:
            return {"success": True, "offloaded": 0, "message": "No local payloads waiting for offload"}

        hierarchy = client.ensure_lake_hierarchy(cfg.get("parent_folder_id", ""), cfg.get("lake_folder_name", DEFAULT_LAKE_FOLDER))
        shard_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:10]}"
        shard_name = f"internet-map-shard-{shard_id}.imshard.gz"

        raw_bytes_total = 0
        pointers = []  # (url, offset, length)
        sha = hashlib.sha256()

        with tempfile.TemporaryDirectory(prefix=".im-shard-", dir=database_path.parent) as work:
            shard_file = Path(work) / shard_name
            with shard_file.open("wb") as out:
                for r in rows:
                    rec_obj = {
                        "url": r["url"],
                        "host": r["host"],
                        "status_code": r["status_code"],
                        "title": r["title"],
                        "server": r["server"],
                        "banner": r["banner"],
                        "icon_hash": r["icon_hash"],
                        "ip_address": r["ip_address"],
                        "port": r["port"],
                        "signatures": json.loads(r["signatures_json"] or "[]"),
                        "headers": json.loads(r["headers_json"] or "{}"),
                        "html": r["html"],
                        "scanned_at": r["scanned_at"],
                    }
                    raw_json = (json.dumps(rec_obj, ensure_ascii=False) + "\n").encode("utf-8")
                    raw_bytes_total += len(raw_json)
                    frame = gzip.compress(raw_json, compresslevel=6, mtime=0)
                    offset = out.tell()
                    out.write(frame)
                    sha.update(frame)
                    pointers.append((r["url"], offset, len(frame)))
                out.flush()
                os.fsync(out.fileno())

            compressed_bytes = shard_file.stat().st_size
            shard_sha = sha.hexdigest()
            drive_file = client.resumable_upload(
                shard_file,
                shard_name,
                hierarchy["shards_id"],
                mime_type="application/gzip",
                description=f"InternetMap Shard {shard_id} | {len(rows)} assets | sha256:{shard_sha[:16]}",
            )
            drive_file_id = drive_file["id"]

        now_iso = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(database_path, timeout=30.0) as db:
            db.execute("PRAGMA busy_timeout = 30000")
            init_lake_tables(db)
            db.execute("""
                INSERT INTO cloud_shards(
                    shard_id, shard_name, drive_file_id, parent_folder_id,
                    record_count, raw_bytes, compressed_bytes, sha256,
                    min_url, max_url, created_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'uploaded')
            """, (
                shard_id, shard_name, drive_file_id, hierarchy["shards_id"],
                len(rows), raw_bytes_total, compressed_bytes, shard_sha,
                rows[0]["url"], rows[-1]["url"], now_iso,
            ))

            if evict_local:
                db.executemany("""
                    UPDATE page_contents
                    SET storage_tier = 'drive',
                        drive_file_id = ?,
                        shard_name = ?,
                        shard_offset = ?,
                        shard_length = ?,
                        html = ''
                    WHERE url = ?
                """, [(drive_file_id, shard_name, off, ln, url) for (url, off, ln) in pointers])
                # Also slim down FTS5 raw HTML bloat for evicted URLs while preserving title & host
                try:
                    db.executemany("""
                        UPDATE html_intel_fts SET html = '' WHERE url = ?
                    """, [(url,) for (url, _, _) in pointers])
                except sqlite3.OperationalError:
                    pass
            else:
                db.executemany("""
                    UPDATE page_contents
                    SET drive_file_id = ?, shard_name = ?, shard_offset = ?, shard_length = ?
                    WHERE url = ?
                """, [(drive_file_id, shard_name, off, ln, url) for (url, off, ln) in pointers])

            db.execute("""
                INSERT INTO cloud_lake_meta(key, value, updated_at)
                VALUES ('last_offload', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """, (json.dumps({"shard_id": shard_id, "drive_file_id": drive_file_id, "records": len(rows)}), now_iso))

            try:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except Exception:
                pass

        return {
            "success": True,
            "shard_id": shard_id,
            "shard_name": shard_name,
            "drive_file_id": drive_file_id,
            "offloaded": len(rows),
            "raw_bytes": raw_bytes_total,
            "compressed_bytes": compressed_bytes,
            "compression_ratio": round(raw_bytes_total / max(1, compressed_bytes), 2),
            "sha256": shard_sha,
            "evicted_local": evict_local,
        }


def fetch_record_from_drive(
    database_path: Path,
    drive_file_id: str,
    offset: int,
    length: int,
    client: GoogleDriveClient = None,
) -> dict | None:
    """Stream one compressed asset record from a Google Drive shard via HTTP 206 Byte-Range Read."""
    if not drive_file_id or length <= 0:
        return None
    cache_key = (drive_file_id, int(offset), int(length))
    with _PAYLOAD_LRU_LOCK:
        cached = _PAYLOAD_LRU.get(cache_key)
        if cached is not None:
            _PAYLOAD_LRU.move_to_end(cache_key)
            return cached

    if client is None:
        client, _ = build_drive_client(database_path)
    if client is None:
        return None

    frame = client.range_download(drive_file_id, int(offset), int(length))
    raw_json = gzip.decompress(frame)
    record = json.loads(raw_json.decode("utf-8"))

    with _PAYLOAD_LRU_LOCK:
        _PAYLOAD_LRU[cache_key] = record
        while len(_PAYLOAD_LRU) > _PAYLOAD_LRU_MAX:
            _PAYLOAD_LRU.popitem(last=False)
    return record


def sync_index_to_drive(database_path: Path, client: GoogleDriveClient = None) -> dict:
    """Publish compact searchable metadata index + manifest.json to Drive for stateless VPS boots."""
    database_path = Path(database_path).resolve()
    cfg = load_cloud_config(database_path)
    if client is None:
        client, _ = build_drive_client(database_path)
    if client is None:
        return {"success": False, "error": "Google Drive not configured"}

    hierarchy = client.ensure_lake_hierarchy(cfg.get("parent_folder_id", ""), cfg.get("lake_folder_name", DEFAULT_LAKE_FOLDER))

    with tempfile.TemporaryDirectory(prefix=".im-idx-", dir=database_path.parent) as work:
        tmp_db = Path(work) / "catalog-index.db"
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as src, \
             closing(sqlite3.connect(tmp_db)) as dst:
            src.backup(dst, pages=1024, sleep=0.01)
            # Strip any remaining raw local HTML from the index snapshot so it stays lightweight!
            try:
                dst.execute("UPDATE page_contents SET html = '' WHERE storage_tier = 'drive'")
                dst.execute("VACUUM")
            except Exception:
                pass

        gz_path = Path(work) / "catalog-index-latest.db.gz"
        sha = hashlib.sha256()
        with tmp_db.open("rb") as f_in, gz_path.open("wb") as raw_out:
            with gzip.GzipFile(fileobj=raw_out, mode="wb", compresslevel=6, mtime=0) as gz:
                while chunk := f_in.read(1 << 20):
                    gz.write(chunk)
        with gz_path.open("rb") as h_in:
            while chunk := h_in.read(1 << 20):
                sha.update(chunk)

        gz_size = gz_path.stat().st_size
        index_file = client.resumable_upload(
            gz_path,
            "catalog-index-latest.db.gz",
            hierarchy["indexes_id"],
            mime_type="application/gzip",
            description=f"InternetMap Compact Search Index | sha256:{sha.hexdigest()[:16]}",
        )

        with sqlite3.connect(database_path, timeout=30.0) as db:
            db.row_factory = sqlite3.Row
            init_lake_tables(db)
            shards = [dict(r) for r in db.execute("SELECT * FROM cloud_shards ORDER BY created_at DESC").fetchall()]
            stats_row = db.execute("""
                SELECT count(*) as total_assets,
                       sum(case when storage_tier='drive' then 1 else 0 end) as drive_assets,
                       sum(content_length) as logical_bytes
                FROM page_contents
            """).fetchone()

        manifest = {
            "format": "internet-map-lake-v1",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "lake_folder_id": hierarchy["lake_id"],
            "shards_folder_id": hierarchy["shards_id"],
            "indexes_folder_id": hierarchy["indexes_id"],
            "latest_index": {
                "filename": "catalog-index-latest.db.gz",
                "drive_file_id": index_file["id"],
                "sha256": sha.hexdigest(),
                "compressed_bytes": gz_size,
            },
            "totals": {
                "shards": len(shards),
                "assets": stats_row["total_assets"] if stats_row else 0,
                "drive_sharded_assets": stats_row["drive_assets"] if stats_row else 0,
                "logical_bytes": stats_row["logical_bytes"] or 0 if stats_row else 0,
            },
            "shards": shards[:5000],
        }
        manifest_file = client.upsert_json(MANIFEST_FILENAME, manifest, hierarchy["lake_id"])

        now_iso = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(database_path, timeout=30.0) as db:
            db.execute("""
                INSERT INTO cloud_lake_meta(key, value, updated_at)
                VALUES ('last_index_sync', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """, (json.dumps({"manifest_file_id": manifest_file["id"], "index_file_id": index_file["id"]}), now_iso))

    return {
        "success": True,
        "manifest_file_id": manifest_file["id"],
        "index_file_id": index_file["id"],
        "index_compressed_bytes": gz_size,
        "shards_recorded": len(shards),
    }


def restore_index_from_drive(destination_db: Path, client: GoogleDriveClient = None, parent_folder_id: str = "") -> dict:
    """Bootstrap a stateless/fresh controller DB from Google Drive Lake manifest + compact index."""
    destination_db = Path(destination_db).resolve()
    cfg = load_cloud_config(destination_db)
    if client is None:
        client, _ = build_drive_client(destination_db)
    if client is None:
        return {"success": False, "error": "Google Drive not configured"}

    root_id = parent_folder_id or cfg.get("parent_folder_id", "")
    hierarchy = client.ensure_lake_hierarchy(root_id, cfg.get("lake_folder_name", DEFAULT_LAKE_FOLDER))
    manifests = client.list_files(folder_id=hierarchy["lake_id"], name_filter=MANIFEST_FILENAME, page_size=5)
    if not manifests:
        return {"success": False, "error": "No InternetMap-Lake manifest.json found on Google Drive"}

    with tempfile.TemporaryDirectory(prefix=".im-restore-", dir=destination_db.parent) as work:
        manifest_path = Path(work) / "manifest.json"
        client.download_to_path(manifests[0]["id"], manifest_path)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        idx_meta = manifest.get("latest_index") or {}
        idx_id = idx_meta.get("drive_file_id")
        if not idx_id:
            return {"success": False, "error": "Manifest has no index snapshot"}

        gz_path = Path(work) / "catalog-index.db.gz"
        client.download_to_path(idx_id, gz_path)
        if idx_meta.get("sha256"):
            got_sha = hashlib.sha256(gz_path.read_bytes()).hexdigest()
            if got_sha != idx_meta["sha256"]:
                raise DriveError("Drive index snapshot SHA-256 checksum mismatch")

        restored_tmp = Path(work) / "restored.db"
        with gzip.open(gz_path, "rb") as f_in, restored_tmp.open("wb") as f_out:
            while chunk := f_in.read(1 << 20):
                f_out.write(chunk)

        with closing(sqlite3.connect(restored_tmp)) as check_db:
            if check_db.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise DriveError("Restored index SQLite quick_check failed")

        destination_db.parent.mkdir(parents=True, exist_ok=True)
        os.replace(restored_tmp, destination_db)

    return {
        "success": True,
        "restored_db": str(destination_db),
        "shards": len(manifest.get("shards", [])),
        "totals": manifest.get("totals", {}),
    }


def get_drive_lake_status(database_path: Path, query_remote: bool = True, client: GoogleDriveClient = None) -> dict:
    """Return full Drive Data Lake status, quota telemetry, local footprint savings, and shard inventory."""
    database_path = Path(database_path).resolve()
    cfg = load_cloud_config(database_path)
    if client is None:
        client, creds = build_drive_client(database_path)
    else:
        creds = {"source": "custom", "preferred_account": ""}

    local_db_bytes = database_path.stat().st_size if database_path.exists() else 0
    local_html_bytes = 0
    local_assets = 0
    drive_assets = 0
    shards = []
    meta_map = {}

    if database_path.exists():
        try:
            with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True, timeout=15)) as db:
                db.row_factory = sqlite3.Row
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'").fetchall()}
                if "page_contents" in tables:
                    cols = {r[1] for r in db.execute("PRAGMA table_info(page_contents)").fetchall()}
                    if "storage_tier" in cols:
                        row = db.execute("""
                            SELECT count(*) as total,
                                   sum(case when storage_tier='drive' then 1 else 0 end) as drive_cnt,
                                   sum(length(coalesce(html,''))) as html_bytes
                            FROM page_contents
                        """).fetchone()
                    else:
                        row = db.execute("""
                            SELECT count(*) as total,
                                   0 as drive_cnt,
                                   sum(length(coalesce(html,''))) as html_bytes
                            FROM page_contents
                        """).fetchone()
                    if row:
                        local_assets = row["total"] or 0
                        drive_assets = row["drive_cnt"] or 0
                        local_html_bytes = row["html_bytes"] or 0
                if "cloud_shards" in tables:
                    shards = [dict(r) for r in db.execute("SELECT * FROM cloud_shards ORDER BY created_at DESC LIMIT 50").fetchall()]
                if "cloud_lake_meta" in tables:
                    for mr in db.execute("SELECT key, value, updated_at FROM cloud_lake_meta").fetchall():
                        try:
                            meta_map[mr["key"]] = {"value": json.loads(mr["value"]), "updated_at": mr["updated_at"]}
                        except Exception:
                            pass
        except Exception:
            pass

    total_shard_raw = sum(s.get("raw_bytes", 0) for s in shards)
    total_shard_compressed = sum(s.get("compressed_bytes", 0) for s in shards)

    drive_connected = False
    drive_email = creds.get("preferred_account", "")
    quota = {"limit_bytes": 0, "usage_bytes": 0, "usage_in_drive_bytes": 0, "unlimited_or_tb_ready": False}
    drive_error = ""

    if client is not None and query_remote:
        try:
            info = client.about()
            user = info.get("user") or {}
            sq = info.get("storageQuota") or {}
            drive_connected = True
            drive_email = user.get("emailAddress") or drive_email
            limit_b = int(sq.get("limit", 0) or 0)
            usage_b = int(sq.get("usage", 0) or 0)
            drive_b = int(sq.get("usageInDrive", 0) or 0)
            quota = {
                "limit_bytes": limit_b,
                "usage_bytes": usage_b,
                "usage_in_drive_bytes": drive_b,
                "limit_gb": round(limit_b / (1024 ** 3), 2) if limit_b else 0,
                "usage_gb": round(usage_b / (1024 ** 3), 2),
                "unlimited_or_tb_ready": (limit_b == 0) or (limit_b >= 1000 * (1024 ** 3)),
            }
        except Exception as e:
            drive_error = str(e)

    return {
        "policy": cfg,
        "drive": {
            "configured": client is not None,
            "connected": drive_connected,
            "source": creds.get("source", "none"),
            "account_email": drive_email,
            "parent_folder_id": cfg.get("parent_folder_id", ""),
            "quota": quota,
            "error": drive_error,
        },
        "lake": {
            "local_db_bytes": local_db_bytes,
            "local_db_mb": round(local_db_bytes / (1024 * 1024), 2),
            "local_pending_html_bytes": local_html_bytes,
            "local_pending_html_mb": round(local_html_bytes / (1024 * 1024), 2),
            "total_assets": local_assets,
            "drive_sharded_assets": drive_assets,
            "shards_count": len(shards),
            "total_offloaded_raw_bytes": total_shard_raw,
            "total_drive_compressed_bytes": total_shard_compressed,
            "saved_local_bytes": max(0, total_shard_raw - total_shard_compressed) + total_shard_compressed,
            "shards": shards,
            "meta": meta_map,
        },
    }


def upload_dataset_to_drive(
    path: Path,
    client: GoogleDriveClient = None,
    database_path: Path = None,
) -> dict:
    """Stream an immutable dataset or normalized domain list to Google Drive with SHA-256 receipt."""
    path = Path(path)
    if not path.is_file():
        raise ValueError("Expected a dataset file")
    before = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
            digest.update(block)
    sha = digest.hexdigest()

    db_ref = Path(database_path) if database_path else Path("data/catalog.db")
    cfg = load_cloud_config(db_ref)
    if client is None:
        client, _ = build_drive_client(db_ref)
    if client is None:
        raise DriveError("Google Drive OAuth credentials are not configured")

    hierarchy = client.ensure_lake_hierarchy(
        root_parent_id=cfg.get("parent_folder_id", ""),
        lake_name=cfg.get("lake_folder_name", DEFAULT_LAKE_FOLDER),
    )
    datasets_folder_id = hierarchy["datasets_id"]
    remote_name = f"{sha[:12]}-{path.name}"
    uploaded = client.resumable_upload(
        path,
        remote_name,
        datasets_folder_id,
        mime_type="application/gzip" if path.name.endswith(".gz") else "text/plain",
        description=f"Internet Map Dataset sha256={sha}",
    )
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise RuntimeError("Source dataset changed during Google Drive upload; receipt rejected")
    remote_size = int(uploaded.get("size", before.st_size) or before.st_size)
    if remote_size != before.st_size:
        raise RuntimeError("Google Drive size verification mismatch")

    drive_file_id = uploaded["id"]
    receipt = {
        "format": "internet-map-drive-dataset-v1",
        "storage": "gdrive",
        "key": f"gdrive://{drive_file_id}/{remote_name}",
        "drive_file_id": drive_file_id,
        "remote_name": remote_name,
        "sha256": sha,
        "bytes": before.st_size,
    }
    manifest_meta = client.upsert_json(f"{remote_name}.manifest.json", receipt, datasets_folder_id)
    receipt["manifest_file_id"] = manifest_meta.get("id", "")
    return receipt


def restore_dataset_from_drive(
    receipt: dict,
    destination: Path,
    client: GoogleDriveClient = None,
    database_path: Path = None,
) -> Path:
    """Download and verify a Google Drive dataset receipt before atomic publication."""
    destination = Path(destination)
    if destination.exists():
        raise ValueError("Restore destination already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    db_ref = Path(database_path) if database_path else Path("data/catalog.db")
    if client is None:
        client, _ = build_drive_client(db_ref)
    if client is None:
        raise DriveError("Google Drive OAuth credentials are not configured")

    temp = destination.with_name(destination.name + ".partial")
    temp.unlink(missing_ok=True)
    try:
        client.download_to_path(receipt["drive_file_id"], temp, max_bytes=max(2 << 30, int(receipt["bytes"]) + 1024 * 1024))
        digest = hashlib.sha256()
        size = 0
        with temp.open("rb") as stream:
            for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
                digest.update(block)
                size += len(block)
        if size != int(receipt["bytes"]) or digest.hexdigest() != receipt["sha256"]:
            raise RuntimeError("Restored Google Drive dataset checksum mismatch; destination not published")
        os.link(temp, destination)
        temp.unlink()
        return destination
    except Exception:
        temp.unlink(missing_ok=True)
        raise
