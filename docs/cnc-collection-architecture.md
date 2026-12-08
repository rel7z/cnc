# One CNC fleet: acquire → dedup → WordPress → S3

Controller209.97.168.147 owns PostgreSQL, source manifests/cursors, global domain claims, the50m candidate corpus and strict WordPress projection. The same eight CNC workers run two permanent roles: collection-worker and GET agent. CNC targeted REST installs/verifies both; direct worker SSH is not used.

Collection workers fetch different official Common Crawl WARC-index parquet partitions. They extract distinct sorted hostnames locally, then upload bounded portions to authenticated agent endpoints. These are transport/checkpoint portions, never independent scan runs. Controller keeps its already-running official vertices stream as an additional source, preserving its cursor. crt.sh requests also execute on the fleet; controller retains the shared cache/provider backoff and serializes those requests globally.

The50m unique-candidate gate, one whole-corpus WordPress GET run,8-worker quorum and global canonical-host dedup are preserved. Collection role yields new source acquisition once a corpus is ready/running; GET agents keep their existing independent services and resource priority. In-flight source work may finish with its committed checkpoint. WordPress verification uses public homepage GET only. Verified results go to the strict all-time database, `/opt/cnc/merged/wordpress.txt`, then the verified gzip S3 backup timer.

## Durable source protocol

`get_collection_jobs` owns source/seed, worker, generation,120s lease, retry state and CT response. Each worker has at most one collection lease, renewed every20s. A new owner increments generation; expired/revoked owners cannot upload. Every CC upload commits source cursor, candidate normalization, global claims and corpus membership in the same DB transaction. Lost acknowledgements replay the same cursor without inserting another dataset. Completed CT response is read through the existing24h source cache; provider errors retain retry/backoff. Partitions use deterministic DISTINCT+ORDER BY host cursor format and are never mixed with existing raw-row cursors.

Only `https://data.commoncrawl.org/cc-index/table/cc-main/warc/crawl=.../subset=warc/*.parquet` sources are accepted. Redirects, arbitrary URLs and private source fetching are rejected. Per-worker cache: one partition,4GiB max,6GiB free-space gate; DuckDB384MiB and2GiB spill cap. Source role has lower CPU weight than GET,1GiB memory ceiling; no response bodies or credentials enter domain datasets.

## Deployment / operations

- `infra/deploy-collection-workers.py`: controller-only durable CNC REST rollout; records job IDs and package checksum under `/var/lib/internet-map-deploy/collection/rollout.json`. It uses existing worker env credentials, never embeds them in archives.
- `infra/internet-map-collection-worker.service`: source role on all eight workers.
- `get_collection_config.enabled`: rollout gate, initially false.
- `collection.enqueue(db)`: register untouched official parquet partitions. Registered sources are excluded from controller Reader allocation.
- `campaign.discover(db)`: official public CC manifests; the active dataset/source cursors are never reset.
- `/api/v2/agent/collection-{claim,heartbeat,submit}`: authenticated worker protocol. Revocation is shared with GET worker identity.
- `/api/v2/metrics`: collector workers/kinds and mode are included; dashboard shows actual leased source owners.
- CNC-enabled all-worker campaign helper automatically deploys/enables acquisition.

Validation: isolated server PostgreSQL tests cover separate source ownership, atomic rollback/cursors, cross-worker dedup, upload replay, expired-generation fencing, disabled/ready gate, controller exclusion, source allowlist, deterministic parquet restart and HTTP worker authentication/revocation. Existing campaign, schema revision and GET API tests are also required before rollout. Production verification must show all eight leases and advancing remote source cursors; service enable alone is not proof of collection.
