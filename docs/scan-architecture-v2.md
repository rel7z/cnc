# Internet Map scanning architecture v2

Status: design, not deployed. Existing scans and Google Drive exports must continue during migration.

## Ownership and storage

Internet Map owns ingestion, canonical domains, scheduling, evidence, retries, coverage,
and export. CNC is a worker execution transport, not a second discovery product.
CT, Common Crawl and supplied domain lists are ingestion adapters. They register domains
and provenance; they do not launch independent scans.

Use PostgreSQL as the durable authority for the next production architecture. Keep
immutable source files and large response artifacts outside transactional tables.
Keep the existing SQLite files as migration inputs and rollback sources. Do not run
a wholesale database migration alongside an unverified scanner rollout.

Logical tables:

- domains: unique normalized hostname, stable ID, first/last seen.
- domain_sources: domain ID, source ID, source record identity, observation time.
- scan_tasks: task ID, domain ID, scan type, policy version, due time, state,
  lease owner, lease generation, lease expiry, attempt count.
- scan_attempts: unique attempt ID, task ID, timings, typed DNS/HTTP outcome,
  response status, resolved public address, evidence and scanner version.
- wordpress_sites: current positive classification and its supporting attempt ID.
- export_outbox: durable updates for the single cumulative Drive export.

Unique task key: (domain ID, scan type, policy version, scheduled scan epoch).
This deduplicates ingestion without preventing deliberate later rescans.

## One continuous campaign, persistent workers

One logical campaign represents the complete WordPress scan. Each machine runs one
long-lived scan agent. Do not create shard files, per-batch shell jobs, or restart a
scanner process when a target batch completes. A campaign is not one enormous HTTP
request or one database transaction. The agents have independent lifecycles and recover
under systemd while remaining attached to the same campaign.

Each agent has concurrent loops: lease/prefetch, DNS resolution, HTTP probing,
classification, local result spool, result upload, and heartbeat. None waits for the
entire local buffer to finish. Slow targets remain in their own in-flight slots while
other slots immediately take the next target. Result uploads cannot block new work
unless the durable local spool reaches its disk budget.

The database is the durable task authority. Create eligible tasks incrementally from
canonical domain IDs, with an indexed producer cursor and ingestion outbox so newly
added domains behind the cursor are not skipped. Do not materialize 255 million task
rows before scanning starts. CT and Common Crawl contribute domains through this same
producer, rather than running alternate scan engines.

Agents request targets based on their current free buffer and observed consumption
rate. Start by keeping several seconds of work locally, refill before the buffer
falls below two seconds, and cap outstanding leases by worker memory and recovery
cost. These are tunable initial values, not proven optima. Network requests may carry
hundreds of targets, but these are transport envelopes, not shard jobs. Allow partial
results and per-target completion immediately.

Claim tasks in short PostgreSQL transactions using SKIP LOCKED. Use task-level leases
with a monotonically increasing lease generation. Completion and heartbeat require
matching owner and generation. Expired leases become available to other agents; late
results remain evidence but cannot acknowledge a new owner's task. An empty queue uses
notification/long polling and wakes when new domains arrive, not a fixed polling delay.

Each agent retains a persistent local result spool. Central persistence acknowledges
attempt IDs idempotently. Findings and export-outbox updates commit together. The
campaign continues independently of a worker loss or a Drive upload interruption.

## Resource utilization

Tune independent DNS, connect/TLS, HTTP-read, and result-upload budgets. Increase
concurrency while successful classifications per second improves and the worker has
CPU, memory, socket and network headroom. Reduce the specific saturated stage when
resolver errors, response latency, throttling, or spool backlog rises. Keep capacity
for the agent control loop and result persistence so maximum scanning load cannot
prevent lease renewal or lose completed work. Do not allocate a fixed tiny CPU quota
or interpret 100% CPU as proof of maximum useful throughput.

Benchmark sustained resolved hosts/s, successful HTTP responses/s and verified
findings/s at each setting, including detection agreement. A fast stream of DNS errors
or aggressive timeouts is not a performance improvement.

## Detection algorithm

1. Normalize and deduplicate hostnames; retain source provenance.
2. Resolve through a bounded DNS stage with positive/negative TTL caches and singleflight.
   Distinguish NXDOMAIN/NODATA, SERVFAIL, timeout, and local capacity failure. Never cache
   temporary failures as permanent negatives. Validate public addresses and pin connections.
3. Fetch the homepage with bounded response streaming and early marker detection.
   Start with the known scheme; use a budgeted alternate scheme or www alias where useful.
   Follow bounded public redirects with address validation on every hop.
4. Classify structured evidence: WordPress generator metadata, actual resource URLs,
   REST discovery headers/links. Store the evidence and response context, not only a bool.
5. Stop early for strong homepage evidence. Use a separate confirmation queue for ambiguous
   matches; a reference to another site's WordPress asset is not conclusive evidence that
   the target itself runs WordPress. Do not probe login/admin endpoints in this stage.
6. Return verified, probable, no_evidence, unreachable, blocked, or retry_due. No evidence
   is not proof that WordPress is absent. A 404/500 body can still carry valid evidence.

Fast pass and retry pass have separate budgets. Timeout and rate-limit retries use bounded
backoff and per-host/per-IP fairness, so slow targets do not stall the primary stream.
HTTP 429 honors Retry-After. DNS and HTTP concurrency limits are independent and adaptive.

## Export

Maintain one cumulative `wordpress-all.txt`, deduplicated by canonical origin, in the
existing Drive folder. Atomically replace the local snapshot and update the same Drive
file ID. Track the uploaded generation and checksum. Never delete the previous good
snapshot before a replacement is verified. Temporary Drive failures retain the outbox;
they do not change scan outcomes or trigger rescans. Do not recreate split exports.

## Metrics and performance gates

Report domain ingestion, DNS attempts/s, resolved hosts/s, HTTP attempts/s, successful
responses/s, completed classifications/s, verified WordPress/s, retries and upload lag
separately. Report rolling fleet rates, not the rate of the last completed shard.

50,000 hosts/s is a benchmark target, not an assumption derived from link capacity.
Test an identical representative corpus and policy at each concurrency level; record
CPU, memory, DNS errors, timeout rate, detection agreement, and output durability.
Higher attempted throughput with reduced successful coverage does not pass.

## Migration gates

1. Capture a production baseline and representative regression corpus.
2. Build and test typed DNS outcomes and retry semantics; preserve DNS scope guards.
3. Introduce durable task/attempt/outbox schemas and a bounded catalog producer.
4. Run a limited canary on one worker with a disjoint leased task subset.
5. Verify crash recovery, stale lease fencing, duplicate results, redirect handling,
   evidence agreement, and successful updates to the same Drive file.
6. Drain old jobs, transfer outstanding work with coverage reconciliation, then cut over
   worker by worker. Keep old state read-only for rollback.
7. Remove the old WordPress Generator service/control surface only after its remaining
   jobs and unpublished results are accounted for. Full completion requires reconciling
   all input domains, terminal attempts, outstanding retries, findings, and Drive receipts.
