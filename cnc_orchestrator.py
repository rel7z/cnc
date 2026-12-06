#!/usr/bin/env python3
"""Unified CNC Orchestrator & Multi-Cloud VPS Fleet Client (DigitalOcean, Linode, AWS, UpCloud)."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

from gdrive_lake import load_cloud_config, save_cloud_config


class CNCError(RuntimeError):
    """Raised when CNC API or cloud orchestrator calls fail."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _validate_origin(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https" and host:
        return url.rstrip("/")
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return url.rstrip("/")
    raise CNCError(f"Unsafe CNC origin blocked (use HTTPS or localhost): {url}")


def _get_runtime_secret_path(database_path: Path) -> Path:
    db_p = Path(database_path).resolve()
    data_dir = db_p.parent if db_p.parent.name == "data" else db_p.parent
    return data_dir / ".cnc-runtime.json"


def resolve_cnc_settings(database_path: Path = None) -> dict:
    """Resolve CNC controller URL, API key, repo path, and DO token/state locations safely."""
    cfg = load_cloud_config(database_path) if database_path else {}
    cnc_url = cfg.get("cnc_url") or os.environ.get("INTERNET_MAP_CNC_URL", "").strip()
    cnc_key = os.environ.get("CNC_API_KEY", "").strip()
    cnc_repo = os.environ.get("CNC_REPO_DIR", "").strip()
    do_token = os.environ.get("DIGITALOCEAN_TOKEN", "").strip()

    if database_path:
        sec_path = _get_runtime_secret_path(database_path)
        if sec_path.is_file():
            try:
                sec = json.loads(sec_path.read_text(encoding="utf-8"))
                cnc_key = cnc_key or sec.get("cnc_api_key", "")
                do_token = do_token or sec.get("do_token", "")
                cnc_repo = cnc_repo or sec.get("cnc_repo", "")
            except Exception:
                pass

    manager_cfg = {}
    manager_diag = {}
    mgr_dir = Path.home() / "Library/Application Support/CNC Manager"
    if not mgr_dir.exists():
        mgr_dir = Path.home() / ".config/cnc-manager"

    if (mgr_dir / "config.json").is_file():
        try:
            manager_cfg = json.loads((mgr_dir / "config.json").read_text(encoding="utf-8"))
            if not cnc_repo and manager_cfg.get("repo"):
                cnc_repo = manager_cfg["repo"]
            if not cnc_url and manager_cfg.get("local_port"):
                cnc_url = f"http://127.0.0.1:{int(manager_cfg['local_port'])}"
        except Exception:
            pass

    if (mgr_dir / "last-diagnosis.json").is_file():
        try:
            manager_diag = json.loads((mgr_dir / "last-diagnosis.json").read_text(encoding="utf-8"))
        except Exception:
            pass

    if not cnc_repo:
        candidate = Path.home() / "Documents/GitHub/cnc"
        if candidate.is_dir():
            cnc_repo = str(candidate)

    if not cnc_url:
        cnc_url = "http://127.0.0.1:8080"

    return {
        "cnc_url": cnc_url.rstrip("/"),
        "cnc_api_key": cnc_key,
        "cnc_repo": cnc_repo,
        "do_token": do_token,
        "manager_cfg": {
            "provider": manager_cfg.get("provider", ""),
            "ssh_alias": manager_cfg.get("ssh_alias", ""),
            "local_port": manager_cfg.get("local_port", 0),
            "remote_port": manager_cfg.get("remote_port", 0),
            "drive_oauth_auto_restore": manager_cfg.get("drive_oauth_auto_restore", False),
            "ssh_config": manager_cfg.get("ssh_config", ""),
        },
        "manager_diagnosis": manager_diag,
    }


def save_cnc_runtime_config(database_path: Path, data: dict) -> dict:
    """Save non-secret URL in cloud-config.json and optional keys in 0600 gitignored .cnc-runtime.json."""
    database_path = Path(database_path).resolve()
    if "cnc_url" in data:
        save_cloud_config(database_path, {"cnc_url": data["cnc_url"]})

    sec_path = _get_runtime_secret_path(database_path)
    sec_path.parent.mkdir(parents=True, exist_ok=True)
    current = {}
    if sec_path.is_file():
        try:
            current = json.loads(sec_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    changed = False
    for key in ("cnc_api_key", "do_token", "cnc_repo"):
        if key in data and str(data[key]).strip():
            val = str(data[key]).strip()
            if any(c in val for c in "\r\n"):
                raise ValueError(f"Invalid characters in {key}")
            current[key] = val
            changed = True

    if changed:
        tmp = sec_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        tmp.chmod(0o600)
        os.replace(tmp, sec_path)

    return resolve_cnc_settings(database_path)


class CNCClient:
    """HTTP client supporting CNC direct loopback API (/api/*) and authenticated REST v1 (/api/rest/v1/*)."""

    def __init__(self, base_url: str, api_key: str = ""):
        self.base_url = _validate_origin(base_url)
        self.api_key = (api_key or "").strip()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def _endpoint(self, rel_path: str) -> str:
        clean = "/" + rel_path.lstrip("/")
        if self.api_key:
            # Map /api/workers -> /api/rest/v1/workers
            if clean.startswith("/api/"):
                clean = "/api/rest/v1/" + clean[5:]
            elif not clean.startswith("/api/rest/v1/"):
                clean = "/api/rest/v1" + clean
        else:
            if not clean.startswith("/api/"):
                clean = "/api" + clean
        return self.base_url + clean

    def request(self, method: str, rel_path: str, payload: dict = None, timeout: int = 8) -> dict | list:
        url = self._endpoint(rel_path)
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = None
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read(8 << 20)
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:300]
            raise CNCError(f"CNC {method} {rel_path} HTTP {e.code}: {detail}") from None
        except Exception as e:
            raise CNCError(f"CNC unreachable ({rel_path}): {e}") from None

    def get_status(self) -> dict:
        return self.request("GET", "/api/status")

    def get_stats(self) -> dict:
        return self.request("GET", "/api/stats")

    def get_workers(self) -> list:
        res = self.request("GET", "/api/workers")
        return res if isinstance(res, list) else res.get("items", [])

    def get_jobs(self) -> list:
        res = self.request("GET", "/api/jobs")
        return res if isinstance(res, list) else res.get("jobs", [])

    def get_tasks(self, limit: int = 30) -> list:
        res = self.request("GET", f"/api/tasks?limit={int(limit)}")
        return res if isinstance(res, list) else res.get("tasks", [])

    def get_gdrive_status(self) -> dict:
        auth = self.request("GET", "/api/config/gdrive/auth-status")
        try:
            cfg = self.request("GET", "/api/config/gdrive")
        except Exception:
            cfg = {}
        return {"auth": auth, "config": cfg.get("gdrive", cfg)}

    def sync_gdrive(self) -> dict:
        return self.request("POST", "/api/config/gdrive/sync", payload={})

    def dispatch_job(self, command: str, mode: str = "spread", input_file: str = "", timeout_sec: int = 300) -> dict:
        payload = {
            "command": command,
            "mode": mode,
            "timeout": timeout_sec,
        }
        if input_file:
            payload["input_file"] = input_file
        return self.request("POST", "/api/jobs", payload=payload, timeout=15)

    def get_linode_inventory(self) -> dict:
        settings = self.request("GET", "/api/linode/settings")
        if not settings.get("configured"):
            return {"configured": False, "instances": []}
        instances = self.request("GET", "/api/linode/instances")
        return {"configured": True, "instances": instances if isinstance(instances, list) else []}

    def provision_linode_workers(self, payload: dict) -> dict:
        return self.request("POST", "/api/linode/workers", payload=payload, timeout=120)

    def get_aws_inventory(self) -> dict:
        settings = self.request("GET", "/api/aws/settings")
        if not settings.get("configured"):
            return {"configured": False, "reason": settings.get("reason", ""), "instances": []}
        instances = self.request("GET", "/api/aws/instances")
        quota = {}
        try:
            quota = self.request("GET", "/api/aws/quota")
        except Exception:
            pass
        return {
            "configured": True,
            "instances": instances if isinstance(instances, list) else [],
            "quota": quota,
        }

    def provision_aws_workers(self, payload: dict) -> dict:
        return self.request("POST", "/api/aws/workers", payload=payload, timeout=120)


def _find_do_state_dir(settings: dict) -> Path | None:
    env_dir = os.environ.get("CNC_DO_STATE_DIR", "").strip()
    if env_dir and Path(env_dir).is_dir():
        return Path(env_dir)
    ssh_cfg = settings.get("manager_cfg", {}).get("ssh_config", "")
    if ssh_cfg and Path(ssh_cfg).parent.is_dir():
        return Path(ssh_cfg).parent
    repo = settings.get("cnc_repo", "")
    if repo:
        for cand in ("new-20261122", "recovery-20261120", ""):
            p = Path(repo) / ".digitalocean" / cand
            if (p / "state.json").is_file() or (p / "token").is_file():
                return p
    return None


def get_digitalocean_fleet(settings: dict, query_live_api: bool = True, do_api_base: str = "https://api.digitalocean.com/v2") -> dict:
    """Inspect DigitalOcean cluster inventory & live API account/droplet status (never returns raw DO token)."""
    do_dir = _find_do_state_dir(settings)
    cluster_name = ""
    nodes_list = []

    if do_dir and (do_dir / "state.json").is_file():
        try:
            st = json.loads((do_dir / "state.json").read_text(encoding="utf-8"))
            cluster_name = st.get("cluster", "")
            for role, info in (st.get("nodes") or {}).items():
                nodes_list.append({
                    "role": role,
                    "id": info.get("id"),
                    "name": info.get("name"),
                    "status": info.get("status", "unknown"),
                    "public_ip": info.get("public_ip", ""),
                    "private_ip": info.get("private_ip", ""),
                    "memory_mb": info.get("memory_mb", 0),
                    "vcpus": info.get("vcpus", 0),
                })
        except Exception:
            pass

    token = settings.get("do_token", "")
    if not token and do_dir:
        for tok_cand in (do_dir / "token", do_dir.parent / "token"):
            if tok_cand.is_file():
                token = tok_cand.read_text(encoding="utf-8").strip()
                if token:
                    break

    live_api_ok = False
    account_locked = False
    api_error = ""
    account_info = {}

    if token and query_live_api:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            req = urllib.request.Request(f"{do_api_base.rstrip('/')}/droplets?per_page=200", headers=headers)
            with opener.open(req, timeout=6) as resp:
                drop_data = json.load(resp)
            live_api_ok = True
            live_nodes = []
            for d in drop_data.get("droplets", []):
                v4 = d.get("networks", {}).get("v4", [])
                pub = next((n["ip_address"] for n in v4 if n.get("type") == "public"), "")
                priv = next((n["ip_address"] for n in v4 if n.get("type") == "private"), "")
                live_nodes.append({
                    "role": "controller" if "controller" in d.get("name", "") else "worker",
                    "id": d.get("id"),
                    "name": d.get("name"),
                    "status": d.get("status"),
                    "public_ip": pub,
                    "private_ip": priv,
                    "memory_mb": d.get("memory", 0),
                    "vcpus": d.get("vcpus", 0),
                    "region": (d.get("region") or {}).get("slug", ""),
                })
            if live_nodes:
                nodes_list = live_nodes
            try:
                acc_req = urllib.request.Request(f"{do_api_base.rstrip('/')}/account", headers=headers)
                with opener.open(acc_req, timeout=5) as acc_resp:
                    acc = (json.load(acc_resp)).get("account", {})
                account_info = {
                    "email": acc.get("email", ""),
                    "status": acc.get("status", ""),
                    "droplet_limit": acc.get("droplet_limit", 0),
                }
            except Exception:
                pass
        except urllib.error.HTTPError as e:
            body_txt = e.read().decode("utf-8", errors="replace")
            try:
                msg = json.loads(body_txt).get("message", body_txt)
            except Exception:
                msg = body_txt
            api_error = f"DigitalOcean HTTP {e.code}: {msg[:240]}"
            if "lock" in msg.lower():
                account_locked = True
        except Exception as e:
            api_error = f"DigitalOcean API unreachable: {e}"

    return {
        "configured": bool(token or nodes_list),
        "token_present": bool(token),
        "state_dir": str(do_dir) if do_dir else "",
        "cluster": cluster_name,
        "live_api_ok": live_api_ok,
        "account_locked": account_locked,
        "api_error": api_error,
        "account": account_info,
        "nodes": nodes_list,
    }


def get_upcloud_fleet(settings: dict) -> dict:
    """Inspect UpCloud state directory inside CNC repo if present."""
    repo = settings.get("cnc_repo", "")
    up_dir = Path(repo) / ".upcloud" if repo else None
    nodes = []
    configured = bool(up_dir and up_dir.is_dir())
    if configured and (up_dir / "state.json").is_file():
        try:
            st = json.loads((up_dir / "state.json").read_text(encoding="utf-8"))
            for k, v in (st.get("nodes") or st.get("servers") or {}).items():
                if isinstance(v, dict):
                    nodes.append({
                        "role": k,
                        "name": v.get("hostname", v.get("name", k)),
                        "public_ip": v.get("public_ip", ""),
                        "private_ip": v.get("private_ip", ""),
                        "status": v.get("state", v.get("status", "unknown")),
                    })
        except Exception:
            pass
    return {"configured": configured, "nodes": nodes}


def get_orchestrator_overview(database_path: Path, query_live: bool = True) -> dict:
    """Aggregate unified telemetry from CNC controller + DO + Linode + AWS + UpCloud."""
    settings = resolve_cnc_settings(database_path)
    cnc_url = settings["cnc_url"]
    cnc_key = settings["cnc_api_key"]

    cnc_reachable = False
    cnc_error = ""
    cnc_status = {}
    cnc_stats = {}
    cnc_workers = []
    cnc_jobs = []
    cnc_gdrive = {}
    linode_info = {"configured": False, "instances": []}
    aws_info = {"configured": False, "instances": []}

    if query_live and cnc_url:
        try:
            client = CNCClient(cnc_url, cnc_key)
            cnc_status = client.get_status()
            cnc_reachable = True
            try:
                cnc_stats = client.get_stats()
            except Exception:
                pass
            try:
                cnc_workers = client.get_workers()
            except Exception:
                pass
            try:
                cnc_jobs = client.get_jobs()[:10]
            except Exception:
                pass
            try:
                cnc_gdrive = client.get_gdrive_status()
            except Exception:
                pass
            try:
                linode_info = client.get_linode_inventory()
            except Exception:
                pass
            try:
                aws_info = client.get_aws_inventory()
            except Exception:
                pass
        except Exception as e:
            cnc_error = str(e)

    do_info = get_digitalocean_fleet(settings, query_live_api=query_live)
    upcloud_info = get_upcloud_fleet(settings)

    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "cnc": {
            "url": cnc_url,
            "api_key_configured": bool(cnc_key),
            "repo_path": settings["cnc_repo"],
            "reachable": cnc_reachable,
            "error": cnc_error,
            "status": cnc_status,
            "stats": cnc_stats,
            "workers": cnc_workers,
            "jobs": cnc_jobs,
            "gdrive": cnc_gdrive,
            "manager": settings["manager_cfg"],
            "manager_diagnosis": settings["manager_diagnosis"],
        },
        "providers": {
            "digitalocean": do_info,
            "linode": linode_info,
            "aws": aws_info,
            "upcloud": upcloud_info,
        },
    }


def execute_cnc_action(database_path: Path, action: str, payload: dict = None) -> dict:
    """Execute an orchestration action against CNC controller or provider scripts."""
    payload = payload or {}
    settings = resolve_cnc_settings(database_path)
    client = CNCClient(settings["cnc_url"], settings["cnc_api_key"])

    if action == "sync_drive":
        res = client.sync_gdrive()
        return {"success": True, "action": action, "result": res}

    if action == "dispatch_job":
        command = str(payload.get("command", "")).strip()
        if not command:
            raise ValueError("command is required to dispatch a CNC job")
        mode = str(payload.get("mode", "spread"))
        input_file = str(payload.get("input_file", "")).strip()
        res = client.dispatch_job(command=command, mode=mode, input_file=input_file)
        return {"success": True, "action": action, "result": res}

    if action == "provision_linode":
        if not payload.get("confirm"):
            raise ValueError("Explicit confirm=true is required before provisioning billed cloud VPS workers")
        res = client.provision_linode_workers(payload.get("spec") or {})
        return {"success": True, "action": action, "result": res}

    if action == "provision_aws":
        if not payload.get("confirm"):
            raise ValueError("Explicit confirm=true is required before provisioning billed cloud VPS workers")
        res = client.provision_aws_workers(payload.get("spec") or {})
        return {"success": True, "action": action, "result": res}

    if action == "deploy_do_swarm":
        deploy_script = Path(__file__).resolve().parent / "deploy_cluster.py"
        if not deploy_script.is_file():
            raise FileNotFoundError("deploy_cluster.py not found")
        sub_action = payload.get("sub_action", "status")
        if sub_action not in ("status", "start", "stop", "deploy"):
            raise ValueError("Invalid sub_action")
        proc = subprocess.run(
            [sys.executable, str(deploy_script), sub_action],
            capture_output=True, text=True, timeout=60,
        )
        return {
            "success": proc.returncode == 0,
            "action": action,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }

    raise ValueError(f"Unknown CNC orchestration action: {action}")
