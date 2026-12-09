# Durable result pipeline

The worker scan loop, durable result admission, projection, and archival run independently. A result acknowledgement means the attempt receipt and compressed payload have committed to PostgreSQL with synchronous commit. It does not wait for WordPress inventory, plugin inventory, export, or aggregate counters. Worker bbolt queues retain unacknowledged results across service restarts.

`internet-map-ingest` provides loopback-only admission on port 3511. The control service forwards authenticated submit requests there while lease renewal and dashboard reads use separate database pools and executors. Four `internet-map-projector@N` services materialize partitioned results idempotently. `internet-map-result-archive` uploads closed compressed metadata archives, verifies their receipts, and only then reclaims eligible hot payloads. Receipt fencing, generations, retry state, strict WordPress evidence, and unique-host counting remain enforced. Ordinary WordPress jobs omit optional plugin analysis.

The shipped worker service uses initial/max concurrency 8192, prefetch 8192, adaptive mode disabled, a 4 GiB Go heap target, and a 6 GiB service memory limit on the 8 GiB worker profile. CNC REST installation persists those settings without replacing authentication credentials. These are configured ceilings, not a guarantee of 8192 active requests or full CPU usage: durable admission credit and bounded disk spooling still regulate work when results cannot be safely accepted. The API and UI accept a ceiling of 8192. Workers run independently of the CNC shell task-slot counter.

`infra/install-durable-pipeline.py --archive SOURCE_ARCHIVE --sha256 SOURCE_SHA256` validates the exact packaged Python/Go tests, builds the worker artifact, retains rollback links/binaries, extends available live leases using SKIP LOCKED, migrates the controller, and installs the supervised services. It does not reset runs, source cursors, or worker spool files. The existing CNC REST deployment action distributes the matching worker artifact and unit configuration.

Validation covers durable acknowledgement before projection, replay/collision fencing, rollback, stale leases, WordPress-only projection, quarantine, verified archival before cleanup, and heartbeat/dashboard isolation from blocked projection/submit pools. `infra/benchmark-durable-pipeline.py` exercises simulated results on an isolated PostgreSQL schema. One 60-second fixture accepted and projected 173250 records, approximately 2813/s, with no quarantine; this is a storage benchmark, not internet scan throughput. Production performance must be measured over equal windows with the same worker count and workload, separating accepted, projected, and unique WordPress results.

Persistent database-session failures raise to systemd rather than retrying a dead connection forever. Both projector and archive services use Restart=always and open a fresh connection on restart. The reconnect regression checks OperationalError and InterfaceError for both consumers; queued events and archive receipts remain in PostgreSQL.

## Database restart and live-but-stuck recovery

The 9 December 2026 incident was triggered by unattended OS library upgrades:
`needrestart` restarted `postgresql@16-main` five times at 06:28–06:30 WIB.
The old consumers caught connection errors and reused dead sessions forever,
so systemd saw an active process while projection and archival were stalled.
Commit 0221dc3 introduced fail-fast session recovery; this revision also covers
nested error handlers, timeouts, per-consumer health and stuck processes.

* Connection loss exits the consumer and systemd opens a fresh session. Database
  cancellation, lock timeout, serialization failure and deadlock never increment
  malformed-event counters or quarantine otherwise valid inbox events.
* Consumer SQL has a 30-second statement timeout and 5-second lock timeout.
  Projectors and archive use a 60-second progress watchdog; successful empty
  cycles count as healthy. Streaming archives and S3 transfers pulse on actual
  progress, not from an independent heartbeat thread. Failed loops do not pulse.
* Private atomic health files under `/var/lib/internet-map/service-health` expose
  individual stage state, last successful activity and stale status through
  `metrics.pipeline.consumers` and the dashboard. Missing/stale health is never
  inferred healthy from systemd `active`. Scheduling status also exposes disk
  backpressure and whether new blocks may be allocated, independently of health. Campaign health is informational; its
  long source downloads do not use the short projection watchdog.
* PostgreSQL tuning is serialized by a filesystem lock. Reloadable changes use
  reload; postmaster changes restart the actual cluster with an explicit reason.
  Security upgrades remain enabled; recovery must tolerate their DB restarts.
* Deployment validates PostgreSQL readiness, builds before cutover, retains old
  units/source links and restarts consumers to load their new implementation.
  Worker processes and durable inbox/checkpoints are preserved.

Validation: `test_service_reconnect.py`, `test_pipeline.py`, and
`test_s3_datasets.py` cover error classification, actual backend termination,
lock timeout, exact replay and archive integrity. Root may additionally run
`infra/validate-service-recovery.py` from a staged release: it creates a private,
socket-only disposable PostgreSQL cluster and a transient systemd unit, restarts
only that cluster, freezes only that test consumer, verifies automatic recovery,
and removes its own resources. It never restarts the production database.

Fault-test proof on the staged release: isolated PostgreSQL restart recovered in
1.81 seconds; SIGSTOP of its disposable consumer recovered in 8.96 seconds with
a 5-second test watchdog (production uses 60 seconds). All four production
projectors and archive subsequently reported independent healthy heartbeats.
At verification, all eight workers were online but new block allocation was
held by the existing 35 GiB soft disk floor, with approximately 34 GiB free.
This is disk backpressure, independently surfaced as `pipeline.scheduling`, not
a dead consumer. No disk thresholds or workload scope were changed.

Release cutover must include the top-level `s3_datasets.py` helper as well as
package directories and the UI. Legacy flat helper files are copied into the
release rollback directory before being replaced by a versioned symlink. Verify
live hashes, not only staged test results: the archive consumer imports that
helper from the deployment root. Production verification confirmed a new S3
archive was verified and the pending archive queue reached zero after cutover.

## Automatic cold storage and disk recovery

Result archiving, cold archiving and cleanup are separate supervised services.
The cold archive stores complete legacy/current `get_results` observations and
redundant source memberships as deterministic gzip JSONL. A verified S3 receipt
and full restore/hash check precede every cleanup manifest. Deletion matches
result task/attempt/generation and the complete archived row, so a newer result
or later enrichment is retained. Active leases, queues, checkpoints, domain
catalog, global campaign claims and corpus membership are never evicted.

Cleanup advances one committed, bounded phase at a time (1,000 rows initially,
5-second SQL timeout, halved batch on timeout). A later phase failure cannot
roll back an earlier phase. Hot results remain for 30 minutes. Immutable receipts
remain for an active run and for seven days after completion. Separate partial
indexes keep hot/inbox scans bounded; the legacy receipt task index prevents
repeated full scans during compaction.

Source membership can be archived only after corpus merge, full assignment of
all domains, and absence of run/corpus/unfinished CT references. Dataset row locks
serialize eviction with run creation. Original member IDs and domain IDs are in
the archive; metadata remains, with state `archived`. To explicitly restore:
`python -m get_control.storage_retention --restore-membership DATASET_UUID` using
the private service environment. Restore is idempotent and does not schedule a
run. Restored sources are pinned against automatic re-eviction. Verified archives
are listed/downloaded through the existing authenticated result-archive API.

Disk pressure is a persistent latch: pause new work below 35 GiB, resume only at
40 GiB; archive/cleanup keep working while paused. `pipeline.storage` reports
archive and cleanup counts, errors and maintenance; `pipeline.scheduling` reports
the pause and resume thresholds. Domain/WordPress discovery scope is unchanged.

The periodic disk maintenance service analyzes and vacuums eligible relations;
physical rewrites are attempted only after substantial logical cleanup, sufficient
estimated copy/WAL headroom above the hard floor, and an hourly retry guard. A
separate disk monitor cancels a rewrite before it crosses the reserve. Only one
relation is rewritten at a time, with a short lock wait and bounded runtime.
No unverified rows are deleted by maintenance. PostgreSQL-reusable space and
filesystem-free space are distinct; only actual filesystem free space releases
the scheduling latch. A failed/unsafe reclaim is visible, not an excuse to lower
the reserve or delete active inputs.

The durable installer builds and tests before cutover, builds the large indexes
concurrently while the old services are running, seeds physical-size baselines,
and installs all new services/timer. `--defer-storage-activation` permits a small
verified production canary before enabling continuous retention. Rollback copies
and source links are retained; S3 receipts/checkpoints survive a service rollback.

Initial recovery prioritizes up to eight separately committed cold-cleanup batches
per pass while the disk latch is held (two normally), without increasing the
1,000-row transaction bound. Timed-out phases back off for 30 seconds so they
cannot monopolize other phases. Compaction walks closed blocks with its own
checkpoint and uses exact inbox task IDs; a legacy receipt-blocked block cannot
starve later blocks. Raw observations retain all `get_results` fields plus
run/dataset/domain identity; the retained canonical domain catalog resolves host
identity without a repeated 100-million-domain join during archival.

Rewrite budgeting uses both analyzed live-row width and count: NULLing a verified
payload can free space even when the row itself must survive. The hard disk
monitor remains authoritative if the estimate is wrong. A transient lock conflict
retries after 60 seconds, while heavier failures retain the hourly attempt guard.

Cold cleanup reuses its gzip decompressor between committed batches. The durable
uncompressed byte offset is still authoritative after a transaction failure or
process restart; replacing/corrupting a local archive invalidates the reader.
This avoids repeatedly decompressing the entire prefix for every 1,000-row batch
without retaining uncompressed archives or increasing transaction size.

Compacted cold archives remain downloadable from the archive list; their row
counts and source-membership kind are displayed. Linux release builds hardlink
existing immutable Node dependencies within the release filesystem, with a copy
fallback, so repeated backend rollouts do not duplicate dependency storage.

Before release builds, the root installer also deduplicates already-existing
rollback dependency copies. It requires matching lockfiles, content hashes,
mode/owner/device, root-owned non-group-writable regular files, and no symlink
traversal. Atomic hardlink replacement preserves every original path and byte;
no rollback version is removed. This makes earlier repeated deployments reclaim
space too, rather than saving space only on future deployments.

Maintenance reports `waiting_lock` when ANALYZE overlaps autovacuum, rather than
leaving a stale analyzing state after an unhandled lock timeout. SIGTERM requests
cancellation of its own PostgreSQL statement before exiting; interrupted rewrites
remain retryable and do not leave an uncontrolled background statement. Isolated
regressions cover both a real overlapping table lock and supervisor cancellation
of a sleeping test backend.

Background cold I/O yields while foreground projection lag exceeds 30 seconds
or its health is stale, provided disk space is safe. Verified checkpoints remain
queued and processing resumes automatically when projection catches up. Disk
recovery retains priority while the disk pause latch is held. Once resumed,
maintenance does not repeatedly analyze/rewrite tables merely because free space
is between 35 and 40 GiB; normal archival/cleanup continue and maintenance waits
for the next real disk-pressure event.
