from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit

from gdrive_lake import (
    GoogleDriveClient,
    fetch_record_from_drive,
    get_drive_lake_status,
    init_lake_tables,
    load_cloud_config,
    offload_local_payloads,
    restore_dataset_from_drive,
    restore_index_from_drive,
    save_cloud_config,
    save_runtime_drive_credentials,
    sync_index_to_drive,
    upload_dataset_to_drive,
)
from intel import index_page


class FakeDriveState:
    def __init__(self):
        self.files = {}  # id -> {"name": str, "parents": [], "mimeType": str, "data": bytearray}
        self.sessions = {}  # upload_id -> {"name": str, "parents": [], "total": int, "buf": bytearray}
        self.counter = 0
        self.range_calls = 0


def start_fake_drive_server(state: FakeDriveState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply_json(self, code, obj, extra_headers=None):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parsed = urlsplit(self.path)
            if parsed.path == "/drive/v3/about":
                self.reply_json(200, {
                    "user": {"emailAddress": "tester@example.com"},
                    "storageQuota": {"limit": "2199023255552", "usage": "104857600", "usageInDrive": "104857600"},
                })
                return
            if parsed.path == "/drive/v3/files":
                qs = parse_qs(parsed.query)
                q = qs.get("q", [""])[0]
                matched = []
                for fid, f in state.files.items():
                    if f"name='{f['name']}'" in q or "name=" not in q:
                        if "mimeType='application/vnd.google-apps.folder'" in q and f["mimeType"] != "application/vnd.google-apps.folder":
                            continue
                        matched.append({
                            "id": fid,
                            "name": f["name"],
                            "mimeType": f["mimeType"],
                            "size": str(len(f["data"])),
                        })
                self.reply_json(200, {"files": matched})
                return
            if parsed.path.startswith("/drive/v3/files/"):
                fid = parsed.path.split("/")[-1]
                f = state.files.get(fid)
                if not f:
                    self.reply_json(404, {"error": "not found"})
                    return
                rng = self.headers.get("Range", "")
                if rng.startswith("bytes="):
                    state.range_calls += 1
                    start_s, end_s = rng[6:].split("-")
                    start, end = int(start_s), int(end_s)
                    slice_bytes = bytes(f["data"][start:end + 1])
                    self.send_response(206)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(slice_bytes)))
                    self.send_header("Content-Range", f"bytes {start}-{start + len(slice_bytes) - 1}/{len(f['data'])}")
                    self.end_headers()
                    self.wfile.write(slice_bytes)
                    return
                raw = bytes(f["data"])
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self.reply_json(404, {"error": "unknown"})

        def do_POST(self):
            parsed = urlsplit(self.path)
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length else b""
            if parsed.path == "/token":
                self.reply_json(200, {"access_token": "fake-access-token", "expires_in": 3600})
                return
            if parsed.path == "/drive/v3/files":
                meta = json.loads(body)
                state.counter += 1
                fid = f"file_{state.counter}"
                state.files[fid] = {
                    "name": meta["name"],
                    "parents": meta.get("parents", []),
                    "mimeType": meta.get("mimeType", "application/octet-stream"),
                    "data": bytearray(),
                }
                self.reply_json(200, {"id": fid, "name": meta["name"]})
                return
            if parsed.path == "/upload/drive/v3/files":
                meta = json.loads(body)
                state.counter += 1
                uid = f"upload_{state.counter}"
                total = int(self.headers.get("X-Upload-Content-Length", 0))
                state.sessions[uid] = {
                    "name": meta["name"],
                    "parents": meta.get("parents", []),
                    "mimeType": meta.get("mimeType", "application/octet-stream"),
                    "total": total,
                    "buf": bytearray(),
                }
                port = self.server.server_port
                loc = f"http://127.0.0.1:{port}/upload/session/{uid}"
                self.reply_json(200, {"status": "session_created"}, extra_headers={"Location": loc})
                return
            self.reply_json(404, {"error": "unknown post"})

        def do_PUT(self):
            parsed = urlsplit(self.path)
            if parsed.path.startswith("/upload/session/"):
                uid = parsed.path.split("/")[-1]
                sess = state.sessions[uid]
                length = int(self.headers.get("Content-Length", 0))
                chunk = self.rfile.read(length) if length else b""
                sess["buf"].extend(chunk)
                if len(sess["buf"]) < sess["total"]:
                    self.send_response(308)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                state.counter += 1
                fid = f"file_{state.counter}"
                state.files[fid] = {
                    "name": sess["name"],
                    "parents": sess["parents"],
                    "mimeType": sess["mimeType"],
                    "data": sess["buf"],
                }
                self.reply_json(200, {"id": fid, "name": sess["name"], "size": str(len(sess["buf"]))})
                return
            self.reply_json(404, {"error": "unknown put"})

        def do_PATCH(self):
            parsed = urlsplit(self.path)
            if parsed.path.startswith("/upload/drive/v3/files/"):
                fid = parsed.path.split("/")[-1]
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length) if length else b""
                if fid in state.files:
                    state.files[fid]["data"] = bytearray(body)
                self.reply_json(200, {"id": fid, "size": str(len(body))})
                return
            self.reply_json(404, {"error": "unknown patch"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class GDriveLakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db_path = self.dir / "catalog.db"
        with sqlite3.connect(self.db_path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS sites (url TEXT PRIMARY KEY, host TEXT NOT NULL)")
            init_lake_tables(db)
        self.fake_state = FakeDriveState()
        self.srv = start_fake_drive_server(self.fake_state)
        base = f"http://127.0.0.1:{self.srv.server_port}"
        self.client = GoogleDriveClient(
            client_id="cid-123",
            client_secret="sec-456",
            refresh_token="ref-789",
            oauth_base=base,
            drive_api_base=f"{base}/drive/v3",
            drive_upload_base=f"{base}/upload/drive/v3",
        )

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_offload_evicts_local_html_and_streams_via_byte_range(self):
        html_a = "<html><head><title>Site Alpha</title></head><body>" + ("A" * 5000) + "</body></html>"
        html_b = "<html><head><title>Site Beta</title></head><body>" + ("wp-content " * 400) + "</body></html>"
        with sqlite3.connect(self.db_path) as db:
            index_page(db, "https://alpha.org/", html_a, status_code=200, headers={"server": "nginx"})
            index_page(db, "https://beta.org/", html_b, status_code=200, headers={"server": "Apache"})

        # Verify status before offload
        pre = get_drive_lake_status(self.db_path, query_remote=True, client=self.client)
        self.assertTrue(pre["drive"]["connected"])
        self.assertTrue(pre["drive"]["quota"]["unlimited_or_tb_ready"])  # 2TB quota returned by fake Drive
        self.assertEqual(pre["lake"]["total_assets"], 2)
        self.assertGreater(pre["lake"]["local_pending_html_bytes"], 5000)

        # Offload to Drive and evict local HTML
        res = offload_local_payloads(self.db_path, client=self.client, evict_local=True)
        self.assertTrue(res["success"])
        self.assertEqual(res["offloaded"], 2)
        self.assertTrue(res["drive_file_id"].startswith("file_"))

        # Check local DB has zero raw HTML remaining, but preserves pointers & metadata
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT url, title, server, html, storage_tier, drive_file_id, shard_offset, shard_length FROM page_contents ORDER BY url").fetchall()
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertEqual(row["storage_tier"], "drive")
                self.assertEqual(row["html"], "")
                self.assertEqual(row["drive_file_id"], res["drive_file_id"])
                self.assertGreater(row["shard_length"], 0)

        # Stream record Beta using HTTP 206 Byte-Range Read without downloading full shard
        beta_row = rows[1]
        fetched = fetch_record_from_drive(
            self.db_path,
            beta_row["drive_file_id"],
            beta_row["shard_offset"],
            beta_row["shard_length"],
            client=self.client,
        )
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["url"], "https://beta.org/")
        self.assertEqual(fetched["html"], html_b)
        self.assertEqual(self.fake_state.range_calls, 1)

        # Sync compact index & restore onto brand new node DB
        sync_res = sync_index_to_drive(self.db_path, client=self.client)
        self.assertTrue(sync_res["success"])
        restored_db = self.dir / "fresh-vps.db"
        rest_res = restore_index_from_drive(restored_db, client=self.client)
        self.assertTrue(rest_res["success"])
        with sqlite3.connect(restored_db) as rdb:
            cnt = rdb.execute("SELECT count(*) FROM page_contents WHERE storage_tier='drive'").fetchone()[0]
            self.assertEqual(cnt, 2)

    def test_config_and_credentials_permissions_and_redaction(self):
        save_cloud_config(self.db_path, {"storage_mode": "drive_lake", "local_spill_cap_mb": 64, "shard_target_mb": 16})
        cfg = load_cloud_config(self.db_path)
        self.assertEqual(cfg["local_spill_cap_mb"], 64)
        self.assertEqual(cfg["shard_target_mb"], 16)

        save_runtime_drive_credentials(self.db_path, "cid-x", "secret-val-do-not-expose", "refresh-tok-secret", "folder-99")
        status = get_drive_lake_status(self.db_path, query_remote=False)
        status_json = json.dumps(status)
        self.assertNotIn("secret-val-do-not-expose", status_json)
        self.assertNotIn("refresh-tok-secret", status_json)

    def test_get_v2_gdrive_dataset_storage_and_restore(self):
        from get_control.ingest import Storage
        sample = self.dir / "domains-batch.txt"
        content = "example.org\nwordpress.org\nwhitehouse.gov\n" * 100
        sample.write_text(content, encoding="utf-8")

        storage = Storage(mode="gdrive", drive_client=self.client, evict_local=True)
        receipt = storage.put(sample)
        self.assertEqual(receipt["storage"], "gdrive")
        self.assertTrue(receipt["key"].startswith("gdrive://"))
        self.assertEqual(receipt["bytes"], len(content.encode("utf-8")))

        restored = self.dir / "restored-domains.txt"
        restore_dataset_from_drive(receipt, restored, client=self.client, database_path=self.db_path)
        self.assertEqual(restored.read_text(encoding="utf-8"), content)


if __name__ == "__main__":
    unittest.main()
