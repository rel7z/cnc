# Receipt lifecycle migration

## Compatibility release (2026-12-10)

This is the first stage, not the completed compact-writer migration.

Implemented:

- Compact ledger partitioned by run, one `(attempt_id, run_id)` primary index.
  SHA-256 uses `cnc-receipt-v1\0` followed by UTF-8 compact JSON of the exact
  legacy `(task_id, owner, generation, outcome, payload_sha256)` tuple.
- Shared compatibility reads on generic and block admission. Exact compact
  replays bypass writes, including generic replay after task GC. V2 collisions
  are global; V3 lookup is run-scoped. New observations still use legacy writers.
- Sorted transaction-scoped attempt locks in the future compact insert adapter.
  Its caller must commit receipt, journal, checkpoint and counters together.
- Central receipt expiry only after a finished/stopped run has aged seven days.
- Closed-block lifecycle proof, built with durable cursors in chunks of at most
  1,000 events/members. Unprojected, quarantined, unarchived or hot data prevents
  sealing. Verified S3 archive receipts and the source checkpoint hash survive
  inbox deletion. Existing receipt FKs still protect legacy tasks.
- Task GC reads a bounded source membership range plus that proof; it can finish
  after inbox GC. It never deletes an unarchived result to make a task eligible.
- GC counters survive transient failures. Successful relation rewrites reset the
  size/count baseline, preventing hourly rewrites based on obsolete row counts.
- Installer uses a disposable socket-only PostgreSQL cluster for regressions,
  drains activating/deactivating maintenance, restarts ingestion for reader
  cutover, and preserves unchanged worker binaries and UI services.

Validation: isolated PostgreSQL suite; random 100,000-row UUID ledger measured
165.72 bytes/attempt including its index (target <=180). This is a layout
measurement, not a full-run capacity guarantee.

## Required before compact-only cutover

Do not set `get_receipt_control.writer='compact'` with this release. It is a
migration marker reserved for the next writer release; current writers remain
legacy. Do not prune/drop old receipt tables or raise the reader floor yet.

Still required:

1. Atomic shared compact writer for every admission path, including safe replay
   under disk pressure and full v2/v3 collision fencing under concurrent writes.
2. Bounded full-metadata S3 backfill, restored-content verification, exact
   count/identity comparison, then removal of old online metadata. Establish and
   enforce the minimum-reader floor in both deployment and rollback.
3. Fifteen-minute hot journal partitions, separate quarantine/replay handling,
   and one-hour admission counters replacing receipt timestamp queries.
4. Measured index bloat remediation and a full 50-million-target forecast using
   observed attempts/terminal ratio, 20% variable headroom and >=40 GiB reserve.
5. Full failure matrix and at least 24 hours of production lifecycle canary.
   Short tests or healthy services do not satisfy that acceptance criterion.

No private processor programs are part of this migration. No worker jobs,
inputs, corpus membership, domain deduplication or `wordpress.txt` are reset.
