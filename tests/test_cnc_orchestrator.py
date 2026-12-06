from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from urllib.parse import urlsplit

from cnc_orchestrator import (
    CNCClient,
    execute_cnc_action,
    get_digitalocean_fleet,
    get_orchestrator_overview,
    save_cnc_runtime_config,
)


class FakeCNCState:
    def __init__(self):
        self.calls = []
        self.jobs = []


def start_fake_cnc_and_do(state: FakeCNCState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply_json(self, code, obj):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            parsed = urlsplit(self.path)
            auth = self.headers.get("Authorization", "")
            state.calls.append(("GET", parsed.path, auth))
            p = parsed.path.removeprefix("/api/rest/v1").removeprefix("/api")
            if not p.startswith("/"):
                p = "/" + p

            if parsed.path.startswith("/droplets"):
                self.reply_json(200, {
                    "droplets": [
                        {
                            "id": 1001,
                            "name": "cnc-do-worker-1",
                            "status": "active",
                            "memory": 8192,
                            "vcpus": 4,
                            "region": {"slug": "sgp1"},
                            "networks": {"v4": [
                                {"type": "public", "ip_address": "188.166.252.1"},
                                {"type": "private", "ip_address": "10.104.0.3"},
                            ]},
                        }
                    ]
                })
                return
            if parsed.path == "/account":
                self.reply_json(200, {"account": {"email": "ops@example.com", "status": "active", "droplet_limit": 25}})
                return

            if p == "/status":
                self.reply_json(200, {"status": "running", "version": "2.4.0"})
            elif p == "/stats":
                self.reply_json(200, {"active_workers": 2, "jobs_running": len(state.jobs)})
            elif p == "/workers":
                self.reply_json(200, [
                    {"id": "worker-sgp-1", "status": "online", "max_tasks": 500, "current_load": 120},
                    {"id": "worker-linode-2", "status": "online", "max_tasks": 500, "current_load": 45},
                ])
            elif p == "/jobs":
                self.reply_json(200, state.jobs)
            elif p == "/config/gdrive/auth-status":
                self.reply_json(200, {"authorized": True, "configured": True, "connected_email": "ops@example.com"})
            elif p == "/config/gdrive":
                self.reply_json(200, {"gdrive": {"enabled": True, "parent_folder_id": "fld-1"}})
            elif p == "/linode/settings":
                self.reply_json(200, {"configured": True})
            elif p == "/linode/instances":
                self.reply_json(200, [{"id": 99, "label": "cnc-linode-w1", "status": "running", "region": "ap-south"}])
            elif p == "/aws/settings":
                self.reply_json(200, {"configured": False, "reason": "not installed"})
            else:
                self.reply_json(404, {"error": f"not found: {parsed.path}"})

        def do_POST(self):
            parsed = urlsplit(self.path)
            auth = self.headers.get("Authorization", "")
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length)) if length else {}
            state.calls.append(("POST", parsed.path, auth))
            p = parsed.path.removeprefix("/api/rest/v1").removeprefix("/api")
            if not p.startswith("/"):
                p = "/" + p
            if p == "/jobs":
                job = {"id": f"job-{len(state.jobs) + 1}", **body}
                state.jobs.append(job)
                self.reply_json(201, job)
            elif p == "/config/gdrive/sync":
                self.reply_json(202, {"status": "queued"})
            elif p == "/linode/workers":
                self.reply_json(201, {"label": body.get("label", "w1"), "status": "provisioning"})
            else:
                self.reply_json(404, {"error": "unknown post"})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class CNCOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db_path = self.dir / "catalog.db"
        sqlite3.connect(self.db_path).close()
        self.state = FakeCNCState()
        self.srv = start_fake_cnc_and_do(self.state)
        self.base_url = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def test_authenticated_rest_v1_and_actions(self):
        save_cnc_runtime_config(self.db_path, {
            "cnc_url": self.base_url,
            "cnc_api_key": "cnc_" + ("x" * 36),
            "do_token": "dop_v1_" + ("a" * 36),
        })

        client = CNCClient(self.base_url, "cnc_" + ("x" * 36))
        workers = client.get_workers()
        self.assertEqual(len(workers), 2)
        self.assertTrue(any(p == "/api/rest/v1/workers" and "Bearer cnc_" in auth for (_, p, auth) in self.state.calls))

        # Dispatch job via orchestrator
        job_res = execute_cnc_action(self.db_path, "dispatch_job", {"command": "cluster_worker.py", "mode": "spread"})
        self.assertTrue(job_res["success"])
        self.assertEqual(job_res["result"]["id"], "job-1")

        # Require explicit confirm before billed VPS provisioning
        with self.assertRaises(ValueError):
            execute_cnc_action(self.db_path, "provision_linode", {"spec": {"label": "w1"}})

        prov = execute_cnc_action(self.db_path, "provision_linode", {"confirm": True, "spec": {"label": "w1"}})
        self.assertEqual(prov["result"]["status"], "provisioning")

        ov = get_orchestrator_overview(self.db_path, query_live=True)
        self.assertTrue(ov["cnc"]["reachable"])
        self.assertEqual(len(ov["cnc"]["workers"]), 2)
        self.assertTrue(ov["providers"]["linode"]["configured"])
        self.assertEqual(len(ov["providers"]["linode"]["instances"]), 1)

    def test_digitalocean_live_api_and_secret_safety(self):
        do_fleet = get_digitalocean_fleet(
            {"do_token": "dop_v1_secret_token_should_never_leak", "cnc_repo": "", "manager_cfg": {}},
            query_live_api=True,
            do_api_base=self.base_url,
        )
        self.assertTrue(do_fleet["live_api_ok"])
        self.assertEqual(do_fleet["nodes"][0]["name"], "cnc-do-worker-1")
        self.assertEqual(do_fleet["nodes"][0]["private_ip"], "10.104.0.3")
        self.assertNotIn("dop_v1_secret_token_should_never_leak", json.dumps(do_fleet))


if __name__ == "__main__":
    unittest.main()
