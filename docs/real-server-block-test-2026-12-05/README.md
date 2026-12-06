# Real-server block pipeline validation — 5 December 2026

The actual Go agent and aiohttp/PostgreSQL control plane were exercised on separate existing servers: `cnc-do-worker-1` and `cnc-do-controller`. The control plane used a new schema in `get_wp_validation`; the production catalog, worker tokens, running production services, and AWS datasets were not replaced.

## Workload and boundaries

Each successful phase processes 60,000 unique reserved `*.bench.invalid` names. The opt-in Go test executable pins their transport to its own explicit loopback TLS listener. It performs real TCP/TLS/HTTP, homepage parsing, WordPress classification, bbolt persistence, private-network REST uploads, and PostgreSQL commits. It does not mock the HTTP response or database. DNS and public-internet destinations are excluded; these results are not an internet scanning benchmark.

Worker concurrency is 128, with a systemd CPU quota of 200% (two CPU cores), a 768 MiB memory limit, and `GOMEMLIMIT=512MiB`. The TLS endpoint and scanner share that worker process and CPU budget. Runtime: Go 1.27.4 linux/amd64; controller Python 3.12.3. Existing unrelated services continued running.

The test harness is opt-in through `GET_REAL_SERVER_TEST=1`; ordinary unit tests skip it. Production fetch policy was not weakened: the loopback pinning exists only in `real_server_test.go`, which is excluded from the shipped binary.

## Failure discovered and fixed

The first live block run exposed duplicate execution that the original 250-target unit fixture missed. A crash-consistent worker spool snapshot contained 95 duplicate pending members. The controller rejected a mixed upload when a redundant first attempt referred to a member already in `done`, blocking unrelated results in that upload.

The cause was a mismatch between bbolt snapshot lifetime and the in-memory reservation map. A queue read transaction could retain a target from before a concurrent result transaction removed it. Once the completed fetch cleared its reservation, the stale snapshot could reserve the same target again.

The scheduler now reserves against the current queue under the bbolt writer barrier. The fixture regression workload was increased to 6,000 members and repeated. The controller also discards redundant newly identified attempts for already-final members, while retaining identity collision checks and processing unrelated valid results in the same batch. A dedicated backend test checks final counters remain exact.

The failed initial run and spool evidence were preserved separately. It was stopped deliberately after diagnosis; the corrected run used a new run ID and spool directory.

## Corrected block run

Run ID: `c78673b1-c2f9-4090-a673-86b7590f3804`.

- Worker: exactly 60,000 HTTP requests and 60,000 completed fetches in 163.081 seconds from its first HTTP request through final acknowledgement/drain, approximately 368/s under the stated fixture/CPU constraints.
- Controller: exactly 60,000 unique domains, 60,000 result rows, 60,000 terminal commits, and 60,000 verified fixture classifications. All 60,000 recorded connection peers are loopback. No temporary outcomes occurred.
- Both blocks completed: one 50,000-member block and one 10,000-member block. The worker obtained the next block before exhausting its first queue.
- Worker memory peak: 105.5 MiB, measured by systemd. No request duplication remained in this corrected run: fixture requests, fetches, and unique committed results all equal 60,000.

During the run the isolated controller was deliberately stopped. The intended 15-second interruption lasted longer because systemd collected the transient unit after stop; it was recreated from the same configuration. Commit buckets show approximately a 36-second gap from the stop request to resumed commits (one-second resolution). The later API probe provides a 47.4-second upper bound, not exact outage duration.

While the API was unavailable, worker log samples rose from 15,228 completed fetches at 11:11:26 WIB to 29,169 at 11:12:02 WIB, with 14,216 pending local results. The worker continued fetching without controller task supply. After restoration, all results drained and both blocks completed without lost or duplicate terminal counters.

## Evidence and limits

`blocks-worker-report.json` records the worker completion count, real request count, duration, and RPC timings. `blocks-controller-report.json` records final state, commit totals, block totals, outcomes, connection peers, and per-second commits. `failed-initial-report.json` preserves the original failed run state. `controller-outage.json` records interruption timing and its measurement limits.

A sequential legacy phase uses the same worker, dataset size, concurrency, and CPU/memory limits as a comparison. Neither phase establishes sustained throughput across seven workers or public-internet scan speed. The earlier controller-only synthetic result also remains a separate measurement; it is not replaced by the TLS fixture rate.

## Sequential comparison result

Both runs reached `completed`, with 60,000 unique domains, 60,000 final result rows, 60,000 verified fixture classifications, and exactly 60,000 actual fixture HTTP requests.

| Metric | Dataset blocks | Legacy tasks |
|---|---:|---:|
| Seconds from first HTTP through drain | 163.081 | 156.537 |
| Completed requests / second | 367.9 | 383.3 |
| Claim RPC calls, including empty/error calls | 12 | 216 |
| Submit RPC calls, including retries | 293 | 795 |
| Worker process memory peak | 105.5 MiB | 65.2 MiB |
| Controller interruption injected | Yes | No |

This single sequential sample does not prove a speed improvement: block throughput was approximately 4% lower, and only that phase included fault injection. The scanner and TLS endpoint consumed nearly the two-core CPU quota. It proves cross-server operation, coarse allocation/refill, outage buffering, correct final accounting, and elimination of the observed duplicate-execution defect under this workload. It does not establish 5,000/s, seven-worker capacity, DNS performance, or public-site response rates.

## Reproduction and cleanup

Controller tools: `infra/serve-block-validation.py` starts the real API with an isolated validation schema and writes credentials only into a private server directory. `infra/real-server-block-run.py` starts a run or exports its state. The opt-in Go test binary runs `TestRealServerWorker` on the worker using the private configuration. Production worker and scanner binaries are not replaced.

Final server checks: 35 backend tests passed; Go tests and `go vet` passed; the production Go binary was rebuilt in the staging directory with the fix. The prior isolated Next production build passed; the runtime fix did not alter the UI.

Transient test workers exited successfully. The isolated controller is stopped after report collection. Test schemas and private server-side spool/config files are retained as evidence; ordinary production services remain active, with no production scan runs created.
