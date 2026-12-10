# Receipt lifecycle and recovery (reader v2)

This release implements the compact writer. It replaces the first compatibility
release; it does not assert that the production lifecycle canary has passed.

## Admission and replay

All generic, block, synchronous and deferred admission paths share one immutable
receipt decision. Receipt, journal, checkpoint and counters commit together.
No fresh observation receives a durable ACK before that transaction commits.
V2 attempt UUID collisions remain global; V3 is scoped by run. Synchronous V3
results use a deterministic per-run result UUID without changing receipt IDs.
Exact replays under storage pressure return the committed decision; a mixed
fresh/replay request is held atomically. Replay does not recreate GC'd results.

Compact receipts retain `(run_id, attempt_id, identity_hash, flags)` with one
primary index per run. The SHA-256 fingerprint preserves the exact original
identity tuple and namespace. Finished/stopped run receipts remain online for
seven days; active runs and quarantine remain protected.

## Cutover and rollback floor

The combined Manager now has a separately checkpointed `compact_storage` phase,
after controller and worker verification. It runs
`infra/activate-compact-storage.py`, which verifies fresh controller, ingest,
archive, cleanup and four projector readers, plus the stable reader guard.
It then enables the compact writer, 15-minute journal and capacity policy, and
starts supervised legacy receipt backfill. A failed readiness check preserves
legacy metadata and fails that deployment phase; retry resumes safely.

For a manually staged rollout, use the installed Python as the service user:

```sh
python -m get_control.receipt_migration                 # status only
python -m get_control.receipt_migration --activate      # gated mutation
python -m get_control.receipt_migration --backfill      # bounded, resumable
python -m get_control.receipt_migration --measure-run RUN_UUID
```

Load the existing private service environment; do not paste credentials into
commands or Git. `minimum_reader` never decreases. The root-owned
`/opt/internet-map/bin/reader-guard.py` and systemd ExecStartPre drop-ins live
outside release symlinks. After cutover, a pre-v2 release cannot be restarted as
rollback. Roll forward to a compatible release instead.

Old full receipt metadata is exported in batches of at most 1,024 records,
compressed, uploaded, restored and compared with both the captured and current
metadata. The compact identities/flags and prune count must also match in the
same commit. S3 failure or corruption leaves the original rows intact. Committed
archive manifests remain online; pending membership resumes after interruption.
No successful archive means no pruning.

## Storage lifecycle and capacity

- Hot journal: 15-minute RANGE partitions, precreated four hours ahead. Existing
  legacy journal is read through the same view without a table rewrite/attach.
- Detail remains online at least 30 minutes. Only aged, fully projected,
  archive-verified buckets with block lifecycle proof can be dropped. Quarantine
  is a separate table; replay atomically moves it to the current hot bucket.
- Normal writes/projection/archive marking are bulk physical-table operations,
  avoiding one compatibility trigger per event. All readers use the shared view.
- Admission throughput counters are grouped per run/worker/second and expire
  after one hour. They do not require scanning an ever-growing receipt heap.
- Capacity admission uses observed attempts/terminal ratio, ledger and inventory
  cost, bounded resident detail, 20% variable headroom and a 40 GiB free reserve.
  Existing runs are not reset. Without a sample, only a <=1,000-host canary is
  admitted. The continuous scheduler creates and measures one 1,000-host canary
  automatically before retrying a large corpus. `waiting_capacity` must not
  trigger watchdog restarts or reset existing work.
- `get_control.index_maintenance.audit/maintain` targets only the known
  unassigned-claim partial index. Rebuild requires measured >4x bloat, sufficient
  temporary space, ownership and a 24-hour cooldown; uses REINDEX CONCURRENTLY.
  It never runs a blind table rewrite during startup.

## Progress and recovery

Independent spawned CC/CT source processes retain their own DB/network progress.
One stuck source cannot block its peer. Children exit when their parent exits.
Campaign settings and existing source checkpoints are reused at service restart.
Initial legacy claim counting is keyset-bounded and fenced against new claims.

The monitor distinguishes pause, empty source, unavailable worker, provider
cooldown/lock, CPU/memory/disk/capacity backpressure, running, recovery and blocked.
Heartbeat alone is not completed work. Ready work without progress for 60 seconds
gets three checks ten seconds apart, so the first recovery is at 90 seconds.
Recovery is component-specific, no more than once per ten minutes or three times
per hour, with decisions persisted before action. Pauses never auto-resume.
CPU above 90% holds new worker requests; two cool heartbeat windows at <=85%
resume dispatch while uploads/heartbeats/spool drain remain alive.

## Validation scope

Local PostgreSQL fixtures cover transaction rollback, exact replay under disk
pressure, v2/v3 collisions, quarantine, corrupt/failed S3 restore, partition age,
capacity refusal and real ready-worker backlog. Go race tests cover worker
execution and CPU hysteresis; the UI builds with TypeScript validation.

`infra/soak-pipeline.py` is opt-in and refuses a production DSN. It exercises
admission/projection/archive/retention, worker outbox replay, DB reconnections,
atomic TXT publication, and regeneration after output deletion, with FakeS3.
Its report pins source hashes and actual elapsed duration. Synthetic transport
profiles at 64/256/1024/8192 concurrency are not Internet throughput claims.

The `Isolated Linux reliability` workflow runs actual installers and systemd on
a disposable Ubuntu VM: deploy lock, immutable resume, unchanged UI/artifact,
activation rollback, reader floor, paused run/input preservation, PostgreSQL
restart and a SIGSTOP-stuck projector. No cloud account or private program is
used. A 24-hour production canary remains a separate rollout requirement.
