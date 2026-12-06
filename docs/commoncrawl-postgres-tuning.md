# Common Crawl production database profile

The dedicated 4-vCPU / 8-GiB controller was ingesting the new 20-million-domain
sample while accepting results from eight permanent Go workers. Observed
PostgreSQL defaults were 128 MiB shared buffers, 1 GiB maximum WAL and a
five-minute checkpoint interval. Before tuning, 31 requested checkpoints and
5.86 million backend-written buffers were recorded. This is evidence of write
pressure, not a throughput benchmark.

`infra/tune-get-postgres.py` installs one reversible configuration fragment on a
cluster hosting only `postgres`, `internet_map_get` and `get_wp_validation`.
It checks configuration errors and effective reload settings. The receipt in
`/var/lib/internet-map/postgres-wal-profile.json` preserves the previous fragment.
It refuses a cluster containing other application databases.

```sh
# Inspect without changing settings.
python3 /opt/internet-map/infra/tune-get-postgres.py
# Reload WAL settings, without restarting PostgreSQL.
python3 /opt/internet-map/infra/tune-get-postgres.py --apply
# Optional dedicated-host memory profile, requiring >=6 GiB physical RAM.
python3 /opt/internet-map/infra/tune-get-postgres.py --apply --memory-profile
```

WAL settings: maximum 8 GiB, minimum 1 GiB, checkpoint timeout 15 minutes,
completion target 0.9, LZ4 full-page-image compression. The optional memory
profile uses 1 GiB shared buffers, 4 GiB effective-cache-size estimate, and
8 MiB work_mem per operation. The memory profile needs a controlled PostgreSQL
restart to activate shared buffers. This script deliberately does not restart
services. A rollback removes/restores only its own configuration fragment;
rolling back shared buffers also requires a restart.

On the current controller the memory profile is active and no setting is
pending restart. `fsync=on` and `synchronous_commit=on` were verified. The
production run and task IDs were preserved, importer resumed its committed
record offset, and all eight worker heartbeats returned. Worker processes were
not restarted for the PostgreSQL change.

A longer checkpoint interval can increase crash recovery time and retain more
WAL. Current free disk exceeded 140 GiB; the script requires at least 32 GiB
headroom before applying. See PostgreSQL's [WAL configuration documentation](https://www.postgresql.org/docs/16/wal-configuration.html).

The post-change quick benchmark is preliminary. The 5,000 unique persisted
terminal-results/second target remains unverified until both required
five-minute confirmation windows pass. The 500,000 unique verified WordPress
host target is measured from canonical distinct hosts, not candidate rows or
HTTP/HTTPS origin count.

Lease heartbeat correction: heartbeat now acknowledges all valid matching
leases without writing them again. It extends only unexpired leases with less
than 60 seconds remaining, to a 120-second lifetime. Due leases locked by a
result upload are skipped for renewal and can be retried on the next heartbeat;
acknowledgement uses a nonlocking read. This preserves generation/owner fencing
and avoids renewal writes and uploader lock waits every two seconds. All 20
PostgreSQL integration tests passed, including fresh-expiry stability, imminent
renewal, stale-generation rejection, expired-lease rejection, and acknowledgement
while a separate connection holds the result task lock.

Adaptive worker recovery (v9): a historical error baseline could keep a worker
at concurrency 32 after corpus or shared-host conditions changed. The new
controller permits relearning only at the concurrency floor, with no hard
resource pressure, after at least six heartbeat windows and 256 first-pass
observations. Temporary failures must be at most 60% in that low-load sample.
Any subsequent error increase restores backoff; memory/spool protection and
CPU constraints still apply. Production GET timeout and WordPress evidence
rules are unchanged. Standard Go tests passed on the controller. Race testing
could not run because the server has no C compiler; no race-test pass is claimed.

A database service restart interrupted the remaining domain import at 19.4
million committed rows. The source service resumed from that offset and now has
bounded on-failure restarts (10-second delay, three starts per five minutes).
The API launcher uses the same policy for new acquisition jobs.

CNC deploy observer correction: an occupied worker can leave its native task
queued beyond the HTTP observer's original 150-second deadline. Deployment
state now persists the existing install task ID and, separately, its post-install
verification task ID. The runner polls those IDs across process restarts; it
does not resubmit an install merely because capacity is unavailable. A pending
native task remains pending, a native failed/cancelled task is terminal, and
transient poll failures preserve pending state. Native tasks, including those
waiting for verification, count toward each deployment's parallelism limit.
Pending jobs rotate by last update so one busy deployment does not prevent
other deployments from being checked. The two already queued tasks were
adopted after validating assigned worker, archive checksum and embedded agent
checksum, without resubmitting installation.

Validation: 22 PostgreSQL integration tests, four adapter lifecycle tests, and
three Desktop manager tests passed. Tests exercise resuming saved native IDs,
verification-ID reuse after restart, transient failures, terminal task failures,
and preserving rollout parallelism while native tasks wait for capacity.

Dashboard queue counters now coalesce concurrent reads into one shared query
and cache the completed advisory snapshot for five seconds. The HTTP-result
and terminal-result counters remain live reads. This avoids overlapping scans
of the large pending-task index when dashboard refreshes arrive faster than
PostgreSQL can count the queue. Cancelling an HTTP client does not cancel the
shared count for other clients; failed queries can be retried. Application
cleanup cancels the shared task. All 25 tests passed, including the three new
snapshot-cache lifecycle tests; those three were also rerun on the final source
before the control service restart.

The Common Crawl corpus completed at 20,000,000 committed unique domains. Its
attached quick benchmark was invalidated by a CNC worker PID change during a
measurement stage. No throughput success is claimed for that run. Because the
source service restarted when the optional observer failed, ingestion now
records the observer's exit code without converting a successful acquisition
into a failed source job. The completed source/observer unit was intentionally
stopped to end that retry loop; the separate production scan remains running,
with the previously measured 1,024-concurrency ceiling restored on all workers.

Result-batch planning: a read-only EXPLAIN reproduction using 1,024 staged
metadata rows (742 bytes average payload) estimated 5,928 incoming rows before
ANALYZE and 1,024 after it. Result ingestion now analyzes its session-local
staging table after COPY; autovacuum cannot maintain that temporary table's
statistics. The production connection-pool default is now twice the CPU count,
bounded to 4..32, instead of a fixed 32. This gives eight connections on this
four-CPU controller. `GET_DB_POOL_MAX=4..64` can explicitly override that limit.
All 26 backend/export/cache integration tests passed before deployment. This
is a workload-control change, not proof of a particular throughput gain; live
post-change rates and upload spools must be observed.
