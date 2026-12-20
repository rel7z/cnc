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

Worker deployments configure root password login and verify it using a fresh
SSH connection with public-key authentication explicitly disabled. The password
is requested only if no saved private preference exists, then reused from
`CNC Workers/worker-password.json` outside Git. Provisioning retains an internal
bootstrap/recovery key; Termius users do not need to select that key. Existing
worker tasks are preserved; SSH settings are reloaded without restarting jobs.

CSV exports contain the saved root password and use private file permissions
(0600). Keep these generated CSVs private. `workers.json` stores only the private
password-file path, not its value. Set `CNC_WORKER_PASSWORD` to override authentication
for a manual invocation. Connection tests never count a public-key fallback as
a successful password login.

## Termius: control the workers together

`python3 infra/worker_fleet.py termius` writes these files in
**Downloads/CNC Workers/**:

- `cnc-workers.csv`: label, public address, username, port, protocol, group.
- `cnc-workers-securecrt.csv`: SecureCRT session_name/hostname/SSH2/port/username/folder/emulation fields; import through Tools → Import Settings from Text File.
- `cnc-workers.sshconfig`: SSH hosts and local identity-file references, with no
  private key bytes or passwords embedded.

Import the CSV in Termius through **Hosts → New Host ▾ → Import → CSV →
Skip download**, choose `cnc-workers.csv`, then **Continue**. Its exact template
columns are `Groups,Label,Tags,Hostname/IP,Protocol,Port,Username,Password`, with
protocol `ssh`. When password login is configured, the group is **CNC Workers Password** and
Username/Password are populated from the private preference. No SSH key selection
is required. Key-only profiles keep Password blank. The default export also
updates `~/Desktop/termius_import.csv`. Open the workers in one Workspace,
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


## Standalone Desktop application

All standalone source and editable JSON files can be packaged without the
legacy repository:

```sh
python3 infra/package_workers.py "$HOME/Desktop/CNC Workers"
```

Edit `deploy.json` and `cnc-drive-settings.json`, then open `Deploy.command`.
Open `Apply-Settings.command` to apply only the Drive/watch settings.
`python3 infra/worker_app.py preview` validates without cloud calls. Packaging
uses an explicit source allowlist and preserves already-edited package JSON.
Private credentials remain in application support, outside the project.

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

Run menu **8** once, or `python3 infra/worker_drive.py connect`, and complete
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

## Configurable watched folders and combined output

These features are prepared in source. Existing deployments do not change until
an explicit apply/deploy. Start with
[`infra/worker-drive-watch.example.json`](infra/worker-drive-watch.example.json).
It is a settings file with no OAuth secrets. Change `sources` to choose multiple
absolute Linux directories, basename `include`/`exclude` patterns, optional
Drive `prefix` subfolders and exact filename `rename` mappings. For example:

```json
{
  "sources": [
    {"directory": "/root/hasil", "include": ["*.txt"], "prefix": "hasil"},
    {"directory": "/root/output", "include": ["x.txt"], "rename": {"x.txt": "apalah.txt"}}
  ],
  "combine": {
    "enabled": true,
    "publisher": "cnc-worker-01",
    "folder": "Combined",
    "include": ["*.txt"],
    "deduplicate": false
  }
}
```

Directories must already exist or be created by your program. Only direct files
are watched; subdirectories and symlinks are excluded. A prefix changes the
Drive subfolder, not the watched Linux directory. Rename applies only to the
uploaded filename and leaves the local filename intact. Two distinct local
files mapping to the same Drive name in one worker are rejected before uploads.

```sh
# Validate/preview only: no SSH, saved defaults or live changes.
python3 infra/worker_drive.py configure --watch-file infra/worker-drive-watch.example.json

# Explicit activation later: update uploader code/config on all workers,
# retain rollback copies, restart uploader services, save future deploy defaults.
python3 infra/worker_drive.py configure --watch-file /path/to/your-watch.json --apply
```

The same commands are available as menu 3 (preview) and 2 (apply) in
**CNC Workers.command**. A saved watch template becomes the default for new
workers. Ordinary re-provisioning preserves existing per-worker watch settings;
only explicit configure/apply replaces them. For a quick change on one existing
worker, edit only `sources` in `/etc/cnc-drive/worker.json`. The uploader rereads
this file each cycle (about one minute plus any upload time).

When enabled, each worker keeps uploading its isolated original files. Exactly
one configured worker also combines their Drive copies; it remains a normal
worker and runs without the Mac. It downloads a fresh set from every registered
worker folder, groups files by final basename (after rename), then publishes one
file per name under `Combined/`. All `x.txt` files become `Combined/x.txt`, even
if their uploaded source subfolders differ. Newlines are normalized to LF and a
missing final newline is added. Repeated lines are preserved unless
`deduplicate: true` is selected; deduplication uses disk-backed SQLite.

The merge is rebuilt each cycle, so retries do not append the same input again.
A failed worker-folder download or invalid input stops publishing and leaves
previous combined files intact. Every local merge is built before publishing;
multiple cloud output files are not one atomic transaction, so a failed upload
can leave mixed old/new output files until the next successful cycle. Original
worker files are never deleted. A deleted combined Drive copy is recreated on
the next successful cycle. A line over 8 MiB is rejected. If the publisher VPS
is unavailable, original uploads continue and combined updates wait for its
recovery or an explicitly configured replacement publisher.

Tests include real rclone transfers against temporary local-backend fixtures,
with no Google or worker connections:

```sh
PYTHONPATH=infra python3 -m unittest infra/test_worker_drive_combine.py infra/test_worker_drive.py infra/test_worker_fleet.py infra/test_worker_fleet_do.py infra/test_en_micro_source.py
```

## Dedicated traffic UI

Open **Traffic.command** or the Traffic option in CNC Workers. It displays a
single Mac-local dashboard with aggregate RX/TX, a rolling 10-minute graph,
per-worker rates, transfer totals, search/sort and byte/bit units. The UI binds
only to loopback, defaults to port 8765 and selects another port if occupied.
It never exposes SSH passwords or SNMP credentials through its API.

Workers run one managed `snmpd` service with encrypted, authenticated SNMPv3
read-only access on UDP 161. A one-second-cache extend sampler reads the default
route's Linux interface counters directly; loopback/bridge counters are not
summed again. The Mac polls every two seconds over SNMP, not persistent SSH.
SNMP v1/v2 communities and write access are not configured. Private credentials
live in application support; installers transfer them through verified SSH.
`monitoring` defaults to true on provisioning and can be explicitly disabled in
`deploy.json`. Provider firewalls must permit the monitoring path to UDP 161.

`worker_traffic.py install` installs the Mac login/auto-restart service.
`worker_traffic.py start` opens/reuses the UI. `worker_traffic.py stop` stops only
the Mac monitor; worker SNMP agents remain enabled. Samples are considered stale
after eight seconds or a reported error. Offline rates are unavailable rather
than false zeroes; aggregate rates include fresh workers only. Reboots/counter
resets rebase the rates, and repeated cached samples do not reset live rates.
Transfer totals begin with the monitor's initial baseline; history is bounded
in-memory and resets when the monitor process restarts. Display timestamps use
Asia/Jakarta. The monitor reports interface traffic, not per-process attribution.
