#!/usr/bin/env python3
"""Dataset manager for external feeds, specifically Hugging Face registered-domains."""
import argparse
import gzip
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from main import DEFAULT_DATABASE, connect

DATASET_REGISTRY = {
    "humbleworth/registered-domains": {
        "id": "humbleworth/registered-domains",
        "name": "Registered Domains Dataset (255M)",
        "source": "humbleworth:registered-domains",
        "author": "humbleworth",
        "description": "255,097,510 valid registered domains across 1,274 TLDs derived from Domains Project.",
        "hf_url": "https://huggingface.co/datasets/humbleworth/registered-domains",
        "download_url": "https://huggingface.co/datasets/humbleworth/registered-domains/resolve/main/domains.txt",
        "readme_url": "https://huggingface.co/datasets/humbleworth/registered-domains/raw/main/README.md",
        "analysis_url": "https://huggingface.co/datasets/humbleworth/registered-domains/raw/main/analysis_results.txt",
        "total_domains": 255097510,
        "expected_bytes": 4310624710,
        "default_filename": "registered-domains.txt",
        "gz_filename": "registered-domains.txt.gz",
        "category": "huggingface",
    }
}


def normalize_domain_fast(line: str):
    """Ultra-fast domain normalization for clean domain lists."""
    s = line.strip().lower()
    if not s or any(c.isspace() for c in s) or "." not in s:
        return None, None
    host = s.rstrip(".")
    if not host or ":" in host or "/" in host or "\\" in host:
        return None, None
    try:
        # idna encode/decode check
        host = host.encode("idna").decode("ascii")
    except Exception:
        return None, None
    return host, f"https://{host}/"


def get_dataset_info(dataset_id: str = "humbleworth/registered-domains") -> dict:
    info = DATASET_REGISTRY.get(dataset_id)
    if not info:
        raise ValueError(f"Unknown dataset ID: {dataset_id}")
    return dict(info)


def download_dataset(
    dataset_id: str = "humbleworth/registered-domains",
    target_dir: Path = None,
    compress: bool = False,
    progress_file: Path = None,
) -> Path:
    info = get_dataset_info(dataset_id)
    target_dir = Path(target_dir or "datasets")
    target_dir.mkdir(parents=True, exist_ok=True)

    dest_file = target_dir / (info["gz_filename"] if compress else info["default_filename"])
    meta_file = target_dir / "humbleworth-registered-domains.meta.json"

    # Save metadata
    meta = {
        **info,
        "local_path": str(dest_file),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    meta_file.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    # Download with curl subprocess if available for maximum speed and resume support
    url = info["download_url"]
    print(f"[*] Starting download of {info['name']} from {url} ...")
    print(f"[*] Destination: {dest_file} (expected: ~{info['expected_bytes'] / (1024**3):.2f} GB)")

    status_data = {
        "dataset_id": dataset_id,
        "status": "downloading",
        "destination": str(dest_file),
        "expected_bytes": info["expected_bytes"],
        "bytes_downloaded": 0,
        "percent": 0.0,
        "speed_mbps": 0.0,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if progress_file:
        progress_file.parent.mkdir(parents=True, exist_ok=True)
        progress_file.write_text(json.dumps(status_data, indent=2))

    t0 = time.time()
    if shutil.which("curl"):
        cmd = [
            "curl",
            "-L",
            "--retry", "5",
            "--retry-delay", "3",
            "-C", "-",
            "-o", str(dest_file),
            url,
        ]
        proc = subprocess.Popen(cmd)
        while proc.poll() is None:
            time.sleep(2)
            if dest_file.exists():
                cur_bytes = dest_file.stat().st_size
                elapsed = max(0.1, time.time() - t0)
                speed = cur_bytes / elapsed / (1024 * 1024)
                pct = min(100.0, (cur_bytes / info["expected_bytes"]) * 100) if info["expected_bytes"] else 0.0
                status_data.update({
                    "bytes_downloaded": cur_bytes,
                    "percent": round(pct, 2),
                    "speed_mbps": round(speed, 2),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                })
                if progress_file:
                    progress_file.write_text(json.dumps(status_data, indent=2))
        if proc.returncode != 0:
            raise RuntimeError(f"Curl download failed with exit code {proc.returncode}")
    else:
        req = Request(url, headers={"User-Agent": "InternetMap-DatasetManager/1.0"})
        with urlopen(req, timeout=60) as resp, open(dest_file, "wb") as f_out:
            cur_bytes = 0
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                f_out.write(chunk)
                cur_bytes += len(chunk)
                if progress_file and (time.time() - t0) % 2 < 0.2:
                    elapsed = max(0.1, time.time() - t0)
                    speed = cur_bytes / elapsed / (1024 * 1024)
                    pct = min(100.0, (cur_bytes / info["expected_bytes"]) * 100) if info["expected_bytes"] else 0.0
                    status_data.update({
                        "bytes_downloaded": cur_bytes,
                        "percent": round(pct, 2),
                        "speed_mbps": round(speed, 2),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    })
                    progress_file.write_text(json.dumps(status_data, indent=2))

    final_size = dest_file.stat().st_size if dest_file.exists() else 0
    status_data.update({
        "status": "ready",
        "bytes_downloaded": final_size,
        "percent": 100.0,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    })
    if progress_file:
        progress_file.write_text(json.dumps(status_data, indent=2))
    print(f"[+] Download complete: {dest_file} ({final_size / (1024**3):.2f} GB)")
    return dest_file


def ingest_dataset_stream(
    dataset_file: Path,
    database_path: Path,
    source_label: str = None,
    limit: int = None,
    batch_size: int = 50000,
    with_observations: bool = False,
    progress_file: Path = None,
) -> dict:
    dataset_file = Path(dataset_file)
    database_path = Path(database_path)
    if not dataset_file.exists():
        raise FileNotFoundError(f"Dataset file not found: {dataset_file}")

    info = DATASET_REGISTRY.get("humbleworth/registered-domains", {})
    source_name = source_label or info.get("source", "humbleworth:registered-domains")

    print(f"[*] Ingesting {dataset_file} into {database_path} (source: {source_name}) ...")
    db = sqlite3.connect(database_path, timeout=60.0)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA cache_size=-128000")
    db.execute("PRAGMA temp_store=MEMORY")

    now_iso = datetime.now(timezone.utc).isoformat()
    with db:
        cur = db.execute(
            "INSERT INTO imports(source, imported_at, accepted, rejected) VALUES (?, ?, 0, 0)",
            (source_name, now_iso),
        )
        import_id = cur.lastrowid

    opening = gzip.open if dataset_file.name.endswith(".gz") else open
    accepted = 0
    rejected = 0
    total_lines = 0
    t0 = time.time()
    last_log = t0

    sites_batch = []
    obs_batch = []

    def flush_batch():
        nonlocal accepted, rejected
        if sites_batch:
            with db:
                db.executemany("INSERT OR IGNORE INTO sites(url, host) VALUES (?, ?)", sites_batch)
                if with_observations and obs_batch:
                    db.executemany(
                        "INSERT OR IGNORE INTO observations(import_id, url, evidence) VALUES (?, ?, ?)",
                        obs_batch,
                    )
                db.execute(
                    "UPDATE imports SET accepted = ?, rejected = ? WHERE id = ?",
                    (accepted, rejected, import_id),
                )
            sites_batch.clear()
            obs_batch.clear()

    status_data = {
        "status": "ingesting",
        "import_id": import_id,
        "source": source_name,
        "file": str(dataset_file),
        "lines_processed": 0,
        "accepted": 0,
        "rejected": 0,
        "speed_rec_s": 0,
        "started_at": now_iso,
        "updated_at": now_iso,
    }

    try:
        with opening(dataset_file, "rt", encoding="utf-8", errors="replace") as f_in:
            for line in f_in:
                total_lines += 1
                host, url = normalize_domain_fast(line)
                if not host or not url:
                    rejected += 1
                else:
                    accepted += 1
                    sites_batch.append((url, host))
                    if with_observations:
                        obs_batch.append((import_id, url, "[]"))

                if len(sites_batch) >= batch_size:
                    flush_batch()
                    now_t = time.time()
                    if now_t - last_log >= 2.0:
                        speed = int(accepted / max(0.1, now_t - t0))
                        print(f"[*] Ingested {accepted:,} domains ({speed:,} rec/s, rejected: {rejected:,}) ...", flush=True)
                        last_log = now_t
                        if progress_file:
                            status_data.update({
                                "lines_processed": total_lines,
                                "accepted": accepted,
                                "rejected": rejected,
                                "speed_rec_s": speed,
                                "updated_at": datetime.now(timezone.utc).isoformat(),
                            })
                            progress_file.write_text(json.dumps(status_data, indent=2))

                if limit and accepted >= limit:
                    print(f"[*] Ingestion reached limit threshold ({limit:,} records).")
                    break

        flush_batch()
    finally:
        total_time = max(0.1, time.time() - t0)
        speed = int(accepted / total_time)
        status_data.update({
            "status": "completed",
            "lines_processed": total_lines,
            "accepted": accepted,
            "rejected": rejected,
            "speed_rec_s": speed,
            "total_time_seconds": round(total_time, 2),
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        if progress_file:
            progress_file.write_text(json.dumps(status_data, indent=2))
        db.close()

    print(f"[+] Ingestion complete for import #{import_id}: {accepted:,} accepted, {rejected:,} rejected in {total_time:.1f}s ({speed:,} rec/s).")
    return status_data


def get_dataset_system_status(datasets_dir: Path, database_path: Path) -> dict:
    """Returns local disk status, download state, and database imports for registered datasets."""
    datasets_dir = Path(datasets_dir)
    database_path = Path(database_path)

    items = []
    for d_id, meta in DATASET_REGISTRY.items():
        raw_file = datasets_dir / meta["default_filename"]
        gz_file = datasets_dir / meta["gz_filename"]

        file_present = raw_file.exists() or gz_file.exists()
        active_file = raw_file if raw_file.exists() else (gz_file if gz_file.exists() else None)
        file_bytes = active_file.stat().st_size if active_file else 0

        imported_count = 0
        import_ids = []
        if database_path.exists():
            try:
                db = sqlite3.connect(database_path, timeout=5.0)
                cur = db.execute("SELECT id, accepted FROM imports WHERE source = ?", (meta["source"],))
                for row in cur.fetchall():
                    import_ids.append(row[0])
                    imported_count += row[1]
                # A durable job supersedes earlier prefix-only imports of this file.
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='dataset_jobs'").fetchone():
                    job = db.execute("SELECT j.accepted FROM dataset_jobs j JOIN imports i ON i.id=j.import_id WHERE i.source=? ORDER BY j.import_id DESC LIMIT 1", (meta["source"],)).fetchone()
                    if job is not None:
                        imported_count = job[0]
                db.close()
            except Exception:
                pass

        items.append({
            "id": d_id,
            "name": meta["name"],
            "source": meta["source"],
            "description": meta["description"],
            "author": meta["author"],
            "hf_url": meta["hf_url"],
            "total_domains": meta["total_domains"],
            "expected_bytes": meta["expected_bytes"],
            "file_present": file_present,
            "file_path": str(active_file) if active_file else None,
            "file_bytes": file_bytes,
            "file_size_mb": round(file_bytes / (1024 * 1024), 2) if file_bytes else 0,
            "is_imported": imported_count > 0,
            "imported_count": imported_count,
            "import_ids": import_ids,
        })

    return {
        "datasets": items,
        "datasets_dir": str(datasets_dir),
        "database_path": str(database_path),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    p_info = sub.add_parser("info")
    p_info.add_argument("id", nargs="?", default="humbleworth/registered-domains")

    p_dl = sub.add_parser("download")
    p_dl.add_argument("id", nargs="?", default="humbleworth/registered-domains")
    p_dl.add_argument("--dir", type=Path, default=Path("datasets"))
    p_dl.add_argument("--compress", action="store_true")
    p_dl.add_argument("--progress-file", type=Path, default=None)

    p_ing = sub.add_parser("ingest")
    p_ing.add_argument("file", type=Path)
    p_ing.add_argument("--database", type=Path, default=DEFAULT_DATABASE)
    p_ing.add_argument("--source", default="humbleworth:registered-domains")
    p_ing.add_argument("--limit", type=int, default=None)
    p_ing.add_argument("--batch-size", type=int, default=50000)
    p_ing.add_argument("--with-observations", action="store_true")
    p_ing.add_argument("--progress-file", type=Path, default=None)

    p_stat = sub.add_parser("status")
    p_stat.add_argument("--dir", type=Path, default=Path("datasets"))
    p_stat.add_argument("--database", type=Path, default=DEFAULT_DATABASE)

    args = parser.parse_args()

    if args.action == "info":
        print(json.dumps(get_dataset_info(args.id), indent=2))
    elif args.action == "download":
        download_dataset(args.id, args.dir, compress=args.compress, progress_file=args.progress_file)
    elif args.action == "ingest":
        res = ingest_dataset_stream(
            args.file,
            args.database,
            source_label=args.source,
            limit=args.limit,
            batch_size=args.batch_size,
            with_observations=args.with_observations,
            progress_file=args.progress_file,
        )
        print(json.dumps(res, indent=2))
    elif args.action == "status":
        print(json.dumps(get_dataset_system_status(args.dir, args.database), indent=2))


if __name__ == "__main__":
    main()
