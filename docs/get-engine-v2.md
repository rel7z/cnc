# Internet Map GET v2

Implemented entrypoints: `get_control.server` (PostgreSQL-backed control plane),
`get_engine` (persistent Go agent), and the new Next.js home page. This is a generic
homepage GET system with streaming WordPress evidence detection in the Go fetch loop. Admin crawling remains outside this engine.
The previous UI source is retained at `web/archive/legacy-page.tsx`; `/legacy` is
read-only. Existing SQLite files and Drive WordPress exports are not deleted.

## Start an isolated installation

Do not replace a running legacy deployment until a canary has reconciled outstanding
jobs and results. The v2 schema uses `get_` tables and does not modify legacy tables.

Set random hexadecimal `GET_POSTGRES_PASSWORD` and a private `INTERNET_MAP_V2_KEY`
(at least 32 characters) in the service environment. Set AWS credentials through the
normal AWS environment or the existing Remotion variable names. No credential is
compiled into the frontend or agent. Actual keys must not be committed.

```sh
docker compose -f infra/get-v2.compose.yml up -d --build
```

The controller defaults to localhost:3510; PostgreSQL has no published host port.
For agents on other servers, bind `GET_CONTROLLER_BIND` to the primary's private IP,
restrict access to the worker network, or terminate HTTPS in front of the controller.
Never expose a plaintext authenticated control endpoint on a public address.

Run the existing Next.js app with `INTERNET_MAP_V2_KEY` and
`INTERNET_MAP_V2_URL=http://127.0.0.1:3510`. Install/build/start from `web` using
`npm ci`, `npm run build`, and `npm run start`. Access the loopback UI using the
existing SSH tunnel. A missing controller is displayed as offline, not as success.

Register a worker in Workforce. Copy its one-time token into a mode-0600 environment
file on that worker. Build an agent for the actual worker architecture:

```sh
cd get_engine
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -o ../bin/get-agent .
```

Create the dedicated `internet-map` system account, install the binary in
`/opt/internet-map/bin/get-agent`, install `infra/internet-map-get-agent.service`,
and put configuration in `/etc/internet-map/get-agent.env`. Start it with systemd.
Each server needs a unique registered worker token. The agent refuses a second process
opening the same spool. Resource flags are available with `get-agent -help`.

## Workflow and semantics

1. Upload TXT/CSV in Dataset. Preview CSV, select the URL/domain column, then Save & import.
2. Alternatively load Common Crawl collections and import the selected official URL index.
   Blank partition limit means the complete collection; a specified limit is explicit
   and remains part of source provenance. This reads hostname columns, not WARC/WAT.
   Reference: https://commoncrawl.org/url-index and the official collection manifest.
3. Source files/manifests and normalized gzip domain lists are saved under the configured
   S3 dataset prefix. Local staging remains available for resume. A dataset becomes ready
   only after import and storage finish. `GET_DATASET_STORAGE=local` is for isolated tests
   or an explicitly local installation; production defaults to S3.
4. Select ready datasets and Start in Engine GET. Imports never start website requests.
5. One task is produced for each run/dataset/domain. Repeated rows inside a dataset merge;
   the same domain in two selected datasets is fetched twice. A new run is an explicit rescan.
6. Pause prevents new leases; in-flight work finishes. Stop prevents new work and becomes
   stopped after in-flight leases drain. Resume is only for a paused run.
7. Results retain selected headers, status, final URL, redirects, IP, timings and byte counts.
   Bodies are discarded after a 64-KiB read budget. Error responses remain HTTP results.

Domains are IDNA-normalized and stripped of paths, queries and fragments. `www` stays
separate. IP literals and nonstandard ports are rejected. HTTPS is attempted first;
transport/TLS failure permits a recorded HTTP fallback. No fallback for NXDOMAIN.
Redirects and every resolved address are checked, and TLS verification is enabled.

## Continuous execution and recovery

There are no shard jobs or per-batch scanner processes. Agents prefetch target envelopes,
probe targets independently, spool result batches durably in bbolt, and send batches
of up to 256 results. Heartbeats renew buffered, executing and unacknowledged target
leases. Task generations fence expired owners. Replayed attempt IDs cannot mutate an
existing receipt. An HTTP acknowledgement is issued after the database transaction.

The producer uses high-water backpressure and rotates dataset cursors. There is a
120-second lease and automatic recovery of expired work. Temporary DNS/transport/timeouts
and rate limits receive at most three attempts, separate from terminal NXDOMAIN results.
Detailed receipt history is retained for seven days; final per-run metadata is retained.

Agent resource tuning starts at concurrency 256 with a configured ceiling up to 8192.
The OS file-descriptor budget can lower that ceiling. DNS has a separate 256-query gate,
positive/negative caches, and per-host singleflight; temporary failures are not cached.
The agent reads upstream resolver settings rather than automatically using the saturated
systemd stub. `GET_DNS_SERVERS` explicitly selects dedicated resolvers.

## Validation and rollout

Run PostgreSQL integration tests with `GET_TEST_DSN` pointed at a disposable database.
Tests create and remove isolated schemas. Do not point test credentials at production.
Run `go test -race ./...` from `get_engine`, and `npm run build` from `web`.

Use `get-agent -check example.com` for one public homepage fetch. Use
`get-agent -benchmark canonical-hosts.txt -concurrency 256` for a once-through corpus.
The report separates HTTP responses from completed attempts and includes outcomes and p95.
Never label an in-memory fixture benchmark as public-internet throughput. No 50k/s claim
is made without a representative measured run.

Canary one agent first, then a second independently registered agent. Verify disjoint
leases, persisted results, stop/restart recovery, replay, S3 restoration, and UI status.
Only then drain legacy jobs and disable the WordPress Generator. Preserve old state
read-only and keep rollback artifacts. Scaling requires adding agents, not changing the
GET algorithm. WordPress evidence is analyzed during the bounded homepage stream and stored in the same durable result. Other CMS analyzers and body retention remain separate future work.

## Production installation — 2026-12-01

The independent controller is installed at `/opt/internet-map` on
`cnc-do-controller`. `internet-map-get-control` listens on loopback and the private
worker-network address, port 3510. `internet-map-get-ui` listens on loopback port
3501. The PostgreSQL database is `internet_map_get`, owned by a dedicated
`internet-map` role with local peer authentication. Secrets are in root-only files
under `/etc/internet-map`; the UI environment contains no AWS credentials.

`infra/prepare-get-controller.py` prepares this systemd installation after the
source tree and Python dependencies are staged. It copies a Node runtime into the
independent application directory and never controls CNC services. The dashboard
production build must be created before starting its service.

All eight existing worker servers have a separate `internet-map-get-agent` service,
unique credential, and durable spool in `/var/lib/internet-map-get`. The initial
shared-server configuration uses concurrency 32, adaptive ceiling 256, prefetch
128, low CPU scheduling weight and a 512-MiB memory ceiling. These are deployment
limits, not benchmark results or hardware capacity claims. CNC services were not
restarted by the rollout.

For first installation of additional existing SSH aliases:

```sh
python3 infra/deploy-get-agents.py --binary /tmp/internet-map-get-agent \
  --workers cnc-do-worker-1 cnc-do-worker-2 --parallel 2
```

The installer validates the binary checksum and compares CNC PID/restart baselines.
The installer restarts only `internet-map-get-agent` after publishing its binary; it compares CNC PID/restart baselines before and after deployment.

The local dashboard is available through an SSH tunnel:

```sh
ssh -o ExitOnForwardFailure=yes -N \
  -L 127.0.0.1:13501:127.0.0.1:3501 cnc-do-controller
```

The deployment validation report is `docs/production-deployment-2026-12-01.json`.
It covers TXT/CSV import, S3 source and normalized-object read-back with SHA-256,
independent results for overlapping datasets, fleet heartbeats, direct homepage
fetches on every worker, and browser verification of Dataset/Workforce/Results.
The 20-task run is a functional smoke test, not a sustained throughput benchmark.
A representative corpus and sustained one-worker/eight-worker comparison remain
required before setting production throughput expectations.

## Go WordPress replacement

The Python scanner implementations (`scanner.py`, `cluster_worker.py`, `deploy_cluster.py` and `continuous_scan`) and their
standalone benchmark runtime have been removed. Legacy scanner and cluster mutation endpoints return
HTTP 410, including the former cutover forwarding path. Historical datasets, databases and benchmark reports are preserved.

`wordpress-homepage-v1` runs inside every Go homepage fetch. It tokenizes at most
64 KiB of HTML, including tags split across reads, and records versioned evidence.
A WordPress generator or both same-origin wp-content and wp-includes resources
yields verified evidence. One resource family or REST discovery yields probable.
Cross-host redirects downgrade positive evidence to probable for the original target.
Foreign assets, external base URLs, scripts and comments do not provide local evidence.
A bounded or early-stopped scan reports `complete=false`; no_evidence never proves
WordPress is absent. Network failures retain unknown classification.

The result's CMS metadata follows the existing lease-generation fencing, bbolt spool,
batch persistence and replay semantics. PostgreSQL migration adds `get_results.cms`
without rewriting legacy metadata. Results supports `cms=verified|probable|no_evidence|unknown`,
shows the evidence in Details, and exports verdict/evidence in CSV. Worker heartbeat
version is `go-wordpress-v1`. No login/admin endpoint is requested.

The synchronized cluster benchmark uses the exact deployed Go binary on eight workers:

```sh
python3 infra/benchmark-go-cluster.py --corpus /tmp/hosts.json \
  --output /tmp/go-wordpress-cluster.json --concurrency 32
```

The corpus is partitioned once, streamed over stdin, and released at a common barrier.
No shard jobs or Python scanner processes are introduced into the production pipeline.
Standalone timing excludes central persistence; the production validation report
separately verifies import → lease → Go classification → durable result → API/export.

## Continuous production tuning (2026-12-02)

The live `go-wordpress-perf-v5` agents reserve at most 10% of a claim for retries
while fresh domains are available. Unused capacity can process retries when the
fresh queue is empty. First-pass temporary errors calibrate adaptive concurrency;
retry failures remain visible in overall metrics but cannot repeatedly throttle
fresh-domain scanning. The producer maintains a fresh-task backlog using the
transactional `first_claimed` counter, independently of pending retries.

`infra/run-production-benchmark.py --mode matrix --run RUN_ID` tunes the same
continuous production run through concurrency ceilings 128/256/512/1024/2048.
It does not stop scanning between stages or when measurement ends. Reports count
unique terminal commits separately from HTTP responses and temporary attempts.
The 5,000/s target requires two five-minute confirmation windows, quality gates,
and a stable durable spool. Synthetic database throughput is not internet throughput.

Verified origins are published to `/opt/cnc/merged/wordpress.txt` atomically by
`internet-map-wordpress-export.timer`, one second after each export finishes.
Export time adds to that interval. Existing unrelated content is renamed to
`wordpress.previous-TIMESTAMP-ID.txt` before replacement. The canonical list is
sorted and deduplicated from PostgreSQL; probable detections are excluded.

On shared hosts, CPU above 85% holds concurrency rather than reducing it on each
brief spike. Three consecutive five-second CPU samples above 95% reduce the limit.
Memory/spool pressure and sustained first-pass quality degradation continue to
reduce it immediately; Nice=10, CPUWeight=25 and the 512 MiB memory cap remain.

## Controller deployment API

Artifacts and deployment jobs are managed by the GET controller API. All requests
use the existing administrator Bearer token. The UI's `/api/v2` proxy supports
these resources; the controller binds loopback and its private IP on port 3510.

- `POST /api/v2/artifacts/upload`: raw Linux amd64 ELF, maximum 32 MiB. Returns `sha256` and `size_bytes`.
- `GET /api/v2/artifacts`: registered artifacts.
- `GET /api/v2/deployments/hosts`: configured worker IDs and private IPs.
- `POST /api/v2/deployments`: JSON `{"sha256":"ARTIFACT_SHA256","worker_ids":["get-cnc-do-worker-1"],"parallelism":2}`. Returns HTTP 202 and a job ID.
- `GET /api/v2/deployments/ID`: durable job and per-worker status, checksums, service state, and CNC PID/restart baselines.
- `GET /api/v2/deployments`: recent jobs. Retry a failed job by submitting a new job for its failed workers.

`internet-map-deploy.service` performs the transfer on the controller over
10.104.0.x. The one-time `infra/bootstrap-get-deploy.py --ssh-config PATH` installs
an independent restricted key and a fixed deployment receiver. That key can only
run receiver `status`/`install`, cannot open a shell/PTY or forward ports, and is
restricted to the controller's private source IP. Host keys are pinned from the
already authenticated bootstrap connections. No CNC SSH keys or tools are used.

Only the GET binary/service is replaced/restarted. The runner validates a frozen,
root-owned artifact snapshot, limits concurrent deployments to two workers,
records each outcome, resumes interrupted jobs, and checks the CNC baseline.
Duplicate active deployments for the same worker are rejected. Identical already
active artifacts are verified without a restart. Deployment does not require the
laptop after the API request has been accepted.

## Sustained memory regression

The 100,000-origin failed-connection fixture reproduces retained HTTP transport
bookkeeping without making network requests. On the controller's Go runtime,
a single transport retained 53.06 MiB; bounded transport generations retained
0.85 MiB. Each domain keeps its client through redirects and HTTP fallback;
retired generations close idle connections and allow active domains to finish.
The DNS cache retains at most 4,096 entries. GOMEMLIMIT is 224 MiB, leaving room
below the service's 384 MiB MemoryHigh and 512 MiB MemoryMax. These synthetic
memory results do not count toward the production 5,000/s throughput target.

## CNC REST deployment transport

The manager uses CNC's established worker connection for deployment, not one SSH
session per worker. The CNC API extension is `POST /api/jobs/targeted` with
`worker_ids`, `command`, optional `input_file` or `worker_inputs`, and
`timeout_seconds`. Inputs are snapshotted whole; binaries are never split into
text records. `GET /api/jobs/targeted-capabilities` advertises support.

`get_control.cnc_deploy` registers GET workers against CNC's live inventory and
configures the deployment runner's `cnc-rest` transport. Only the controller
bootstrap uses SSH. Installation jobs run the GET service installer, then exit;
the GET service continues independently. A subsequent REST job verifies the
retained `/root` input checksum after task cleanup. Commands and API job metadata
do not contain worker credentials; those stay in private deployment inputs.
