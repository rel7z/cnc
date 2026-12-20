# CNC Workers — file distribution without a controller

This branch runs from your Mac or Linux workstation. Every VPS is a worker.
There is no controller VPS, dashboard service or scanner to provision.

Open **CNC Workers.command** on macOS, or use Python 3 and OpenSSH:

```sh
python3 infra/worker_fleet.py discover
python3 infra/worker_fleet.py list
python3 infra/worker_fleet.py status
python3 infra/worker_fleet.py send /path/to/wordpress.txt --split
python3 infra/worker_fleet.py send /path/to/config.txt
python3 infra/worker_fleet.py exec 'hostname; uptime'
python3 infra/worker_fleet.py resume TRANSFER_ID
python3 infra/worker_fleet.py termius
```

- **Copy** sends the entire file to every selected worker.
- **Split** sends equal, contiguous line ranges, one part per worker. Joining the
  parts in worker order reconstructs the exact original bytes.
- Each worker keeps its file at **`/root/<filename>`**. There is no task cleanup
  that removes it. Existing versions are retained under
  `/root/.cnc-distribution-backups/<transfer-id>/`.
- A staged upload must match its SHA-256 before atomic publication. Failure
  leaves the previous worker file intact. Resume rechecks successful workers
  and retries the others; an incomplete upload is sent again from the start.
- Inputs, job manifests and rollback copies remain local/private. Nothing is
  uploaded to Git. A single failed worker does not stop delivery to the others.

The discovery command imports named `*worker*` hosts from `~/.ssh/config` using
OpenSSH's resolved settings. Entries requiring a jump host are excluded. Use
public worker IPs or addresses reachable directly from your workstation.
Re-run discovery after changing SSH hosts. Select fewer workers with
`--workers worker-1,worker-2` on `send`, `resume`, `exec`, or `status`.

SSH uses your existing login configuration and verified host keys. For
password-only workers, provide `CNC_WORKER_PASSWORD` in the invoking process's
environment; the optional askpass helper passes it directly to OpenSSH. There
is no password in the source or exported host files. Importing known hosts does
not prove they are online; `status` reports actual connection failures.

## Termius: control the workers together

`python3 infra/worker_fleet.py termius` writes these files in
**Downloads/CNC Workers/**:

- `cnc-workers.csv`: label, public address, username, port, protocol, group.
- `cnc-workers.sshconfig`: SSH hosts and local identity-file references, with no
  private key bytes or passwords embedded.

Import the SSH config or CSV into Termius. If CSV column mapping is requested,
map Address to the host address and Group to **CNC Workers**. Choose the saved
SSH identity or password for that group. Open the workers in one Workspace,
then turn on **Broadcast** to send the same input to those sessions. Save that
Workspace as a template for next time.

Termius documents Workspace Broadcast here:
https://termius.com/blog/workspaces-focus-without-losing-context

## Local state and verification

The private profile and transfers are stored in:

- macOS: `~/Library/Application Support/CNC Workers/`
- Linux: `~/.config/cnc-workers/`

Use `--profile /path/to/workers.json` before the subcommand to choose another
profile. A worker needs SSH, Python 3 and a login able to write `/root`.

Run isolated tests without connecting to VPSs:

```sh
python3 -m unittest discover -s infra -p test_worker_fleet.py -v
```

Tests cover equal splitting, byte preservation, stable file retention, rollback,
corrupt uploads, symlink rejection, partial failure/resume and Termius exports.
Legacy CNC source remains available in this branch for reference; the worker
launcher does not start its controller or private processor programs.
