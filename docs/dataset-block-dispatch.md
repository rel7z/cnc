# Dataset block dispatch

New API-created runs default to `dataset_blocks`. No scan or deployment is started by preparing this code. Datasets must be ready. The existing membership cursor is frozen at run creation; IDs may have gaps. Original files remain intact.

Workers claim 50,000 actual members per block, retain at most two unfinished blocks, and refill at 30% remaining queued targets. A claim lost in transit returns the same unacknowledged block on retry. Ownership is recorded per block with a generation and 120-second lease. Heartbeats every ten seconds report the supported protocol, block ownership, queue depth, result backlog, completion rate, persisted rate, and target wait time. A restarted worker validates its local leases before fetching.

Targets and results use bbolt. A target stays durable until its result is written atomically to the pending upload bucket. Fetches continue independently from upload; results are sent in batches of at most 1,024 and 6 MiB. Result acknowledgements and retry targets are applied atomically. Admission stops at 100,000 pending results, less than 512 MiB free disk, or less than 320 MiB available memory; already active requests can finish. Bolt transactions batch concurrent result writes without disabling fsync.

## API

All endpoints use the existing worker bearer token under `/api/v2/agent/`:

- `blocks-claim`: `{known: [blockUUID]}` returns `{block: null | {id,run_id,dataset_id,generation,state,targets:[{id,host,attempt,due_at}]}}`. `id` in targets is dataset membership ID, not legacy task ID. The known list is sent only after the block is durably stored.
- `blocks-heartbeat`: `{leases:[{id,generation}],resources:{...}}` returns `{renewed:[{id,state}],tuning}`. Missing or stale ownership removes the corresponding local queue. A paused run renews ownership but starts no new requests after the heartbeat is observed.
- `blocks-submit`: `{block_id,generation,results:[{task_id,attempt,attempt_id,...existingResultFields}]}` returns `{persisted:[attemptUUID],discarded:[attemptUUID],retry:[{id,host,attempt,due_at}]}`. `task_id` is the member ID on this wire protocol. The controller validates range membership and projects accepted results into existing task/result tables in batched transactions, preserving UI/export compatibility. Fresh domains have no task row before results arrive. There are no per-domain heartbeat writes.
- `blocks-complete`: `{block_id,generation}` returns `{complete,stale}`. Completion is accepted only after every block member has a final result.

Retries retain the existing three-attempt exponential backoff policy. They are queued locally with server-issued due times. An expired block is reclaimed with a higher generation and only unfinished members. Old-generation results are explicitly discarded. Idempotent attempt receipts prevent duplicate result counters; collision checks reject changed payloads under an existing attempt UUID. Block scheduling is at-least-once; a network request can repeat after a crash, while accepted result counters remain idempotent.

## Compatibility and rollout

The Go CLI defaults to `-dispatch blocks`; `-dispatch tasks` retains the historical protocol. API callers can request `dispatch: "tasks"` for a legacy run. Historical runs retain their existing policy. A block-mode worker refuses startup if its legacy pending-result bucket is nonempty: drain it in tasks mode first. Use separate spool paths if operating both protocols deliberately.

Apply the additive schema before starting the new controller, then deploy the Go binary to the intended workers. Do not start a run until worker heartbeat resources report `dataset_blocks_v1`. Keep the previous binary for rollback. If reverting the controller, pause block runs first; do not convert cursor/progress to legacy tasks implicitly.

## Validation

Tests run on the controller in an isolated source directory with a disposable PostgreSQL schema. Backend cases cover gaps, concurrent claims, replay, result collision, stale generation, unfinished-only recovery, due times, pause/cancel, authenticated routes, default dispatch, completion, and existing exports. Go fixture tests cover independent fetch/upload, failed upload recovery, retries, restart ownership validation, and stale/pause/expiry fences. Production throughput is unverified until a separately initiated benchmark.

## Latest measured result

The 10,000-row synthetic comparison (1,024-target legacy claims, no website requests) measured 4,010.6 terminal results/s on the legacy path and 3,098.7/s on the block path. Claims fell from ten to one and per-domain heartbeat lease entries were removed, but this is **not a demonstrated throughput improvement**. The compatibility projection into existing task/result/receipt tables still dominates accepted-result persistence. These numbers are a single controller-only sample while other server work could be running; they are not network scan throughput. See `dataset-block-benchmark.json`.

Validation passed: 34 backend tests including eight block-specific cases; Go unit tests and `go vet`; Linux Go binary build; Next production build using webpack in the isolated staging directory. Race detection was not run because the controller lacks a C compiler/cgo toolchain. No production service was restarted and no website scan was started by this change.


## Real-server validation follow-up

See [the 5 December real-server evidence](real-server-block-test-2026-12-05/README.md). A controller and a separate worker completed real loopback TLS fixture runs through the private REST API and PostgreSQL. This exposed and fixed a stale bbolt snapshot reservation race; redundant final attempts now cannot poison unrelated results in a batch. The corrected block run and the legacy comparison each produced exactly 60,000 unique results. The block run also buffered results through a controller interruption and drained successfully. This validates operation and recovery; it does not establish faster public-internet throughput.
