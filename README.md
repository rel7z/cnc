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
- `cnc-workers-securecrt.csv`: SecureCRT session_name/hostname/SSH2/port/username/folder/emulation fields; import through Tools → Import Settings from Text File.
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


## Ten workers and en-micro input

The workers-only launcher also provisions/resumes ten DigitalOcean Ubuntu 24.04
workers in Singapore, each 8 GB / 4 vCPU (`s-4vcpu-8gb`). The quoted price is
$48 per worker per month, or $480 for ten, before taxes. It uses the existing
local CNC Manager SSH key and creates no controller or scanning service.

```sh
python3 infra/worker_fleet_do.py
python3 infra/en_micro_source.py --send
```

Keep the DigitalOcean token in the private `digitalocean-token` file under the
local CNC Workers support directory. The saved en-micro key stays in CNC
Manager's private `en-micro-key` file; neither secret belongs in Git. Use
`--token-file`, `--key-file`, or `--key` for different private credential paths.

Provisioning saves its unique fleet tag before submitting creation. Re-running
with the same state reconciles the same servers, including a lost API response;
it does not silently create another fleet. A distinct deployment requires an
explicit new `--state` path. Existing unrelated Droplets are never removed.
SSH host keys are pinned on the initial connection to the new fleet. Local
`.ssh/config` receives an Include for the fleet, and Termius imports are updated.

The bulk importer requires an Owner en-micro key. It requests WordPress records
with HTTP 200 via the documented CSV endpoint. Response sizes depend on the
plan and provider defaults. The reader consumes only the remaining required
rows plus a small validation allowance, then closes the response, including
when an Owner plan permits a full-database stream. There is no documented CSV
next cursor, so additional requests continue backwards using the oldest
returned `last_seen` as the next exclusive `until` boundary.
A non-advancing boundary stops safely. This collects a subset: timestamps shared
by records at a boundary can omit records, so it does not promise an exhaustive
export. Overlapping results are deduplicated by canonical hostname in SQLite.
The importer uses en-micro's observations, without a new live scan of the sites.

The default is exactly 3,000,000 unique hosts in received order, producing ten
disjoint files of 300,000 URLs, all retained as `/root/wordpress.txt`. Add
`--order shuffle --root /path/to/new-source` to mix the complete collection
before splitting. Stored random sort keys keep that shuffle stable on restart.
Neither mode is a statistically uniform sample of the provider's full database.

Progress survives a restart in `sources/wordpress-3m-sequential/state.sqlite`.
Re-running resumes committed exports with the same output order. Interrupted
downloads are retried. If fewer than the target are available, no undersized
master file is published. Failed SSH delivery is resumed with
`worker_fleet.py resume TRANSFER_ID`.

Tests for provisioning recovery, API export recovery, global deduplication,
shuffle stability, bounded unlimited exports, equal splitting, retained input
and rollback:

```sh
PYTHONPATH=infra python3 -m unittest infra/test_worker_fleet.py infra/test_worker_fleet_do.py infra/test_en_micro_source.py
```

## Independent Google Drive uploaders

Run menu **11** once, or `python3 infra/worker_drive.py connect`, and complete
Google consent with the saved CNC Google account. During connection,
`http://localhost:8080/drive-connect` opens the same authorization flow. The
saved preferred account is used as a login hint, and a different account is
rejected before its session is saved. The existing registered
`http://localhost:8080/api/config/gdrive/callback` is retained; no new Google
Cloud redirect configuration is needed. If the old local CNC Manager owns that
port, connection setup stops its local managed tunnel only. Cloud jobs continue.
Install local rclone once with `brew install rclone` on macOS.

The saved Google OAuth profile remains private in CNC Manager's application
support directory. `CNC Workers/drive.json` enables automatic recovery. Every
subsequent worker provisioning automatically installs the uploader and sends
credentials over host-verified SSH, without another per-server login. Credentials
are stored in root-only `/etc/cnc-drive/rclone.conf` on each worker and never in
Git, command arguments or public cloud-init data. This is private file-based
credential storage; rclone's password obscuring is not encryption. Keep the Mac's
private Google profile when replacing servers. Revoked Google authorization
still requires consent again; an External app in Testing may expire renewable
sessions after seven days under Google's policy.

Each worker runs its own `cnc-drive.service`, enabled at boot with automatic
restart. Uploads keep running when the Mac is off. The default sources are:

- `/root/wordpress.txt`, retained after distribution.
- `*.txt` directly in `/root/outputs/`, a dedicated directory for results.

The destination is `CNC Workers/<fleet-id>/<worker-alias>/` within the saved
Drive folder, with output files under `outputs/`. Workers do not overwrite each
other's files. The shared parent is created once and pinned by Drive folder ID
to prevent simultaneous workers creating duplicate parent folders. Additional
explicit source directories/patterns can be set in
`/etc/cnc-drive/worker.json`; re-provisioning preserves this configuration.
Symlinks and subdirectories are excluded. Unlisted root files are not uploaded.

The uploader checks every minute, snapshots stable files, and uses `rclone
copyto --checksum`. It neither deletes local files nor propagates deletions to
Drive. It rechecks remote files even when local content is unchanged, so deleting
a Drive copy causes it to be uploaded again. Upload and authentication failures
are retried on subsequent cycles and recorded without token values in
`/var/lib/cnc-drive/status.json`. It can recover after reboot or process failure;
resource exhaustion can still interrupt an individual upload until a retry.

```sh
python3 infra/worker_drive.py setup    # restore onto existing workers
python3 infra/worker_drive.py status
ssh cnc-worker-01 'systemctl status cnc-drive.service'
```

Verify isolated uploader behavior and the distribution suite:

```sh
PYTHONPATH=infra python3 -m unittest infra/test_worker_drive.py infra/test_worker_fleet.py infra/test_worker_fleet_do.py infra/test_en_micro_source.py
```
