# Bulk CT dataset preparation: 10–50 million domains

Status: **code preparation only**. No bulk collection, deployment, local runtime,
or local testing is authorized at this stage. The new bulk tests are provided
for later execution on an isolated server-side test database; they have not
been run. Earlier crt.sh search-adapter tests do not validate this collector.

## Collection flow

Public RFC 6962 CT log snapshots → certificate/precertificate DNS names →
canonical domains → existing global catalog → one compressed domain file → S3.

The bulk source is `ctlog`, distinct from the existing `crtsh` search adapter.
Both use Certificate Transparency data. The bulk collector reads log pages
directly; it does not issue millions of crt.sh search requests. Candidate names
do not establish that a website is active or runs WordPress.

The production target is 10,000,000–50,000,000 **new unique canonical hosts**.
Names already in the database are skipped. Certificate count, SAN count, and
processed log entries are separate from the target. Existing domain identities
and datasets are retained. Collection creates no GET run and starts no scan.

## Prepared interfaces

`POST /api/v2/datasets/ctbulk` accepts:

```json
{"target_domains":10000000,"logs":null}
```

An omitted/null log list selects up to four operators from the official public
log catalog. An explicit list may contain up to 16 approved RFC 6962 log URLs.
`GET /api/v2/datasets/ctlogs` lists available sources. The Dataset dashboard
offers targets of 10, 20, 30 and 50 million names. The manager has a prepared
`acquire-ct --count 10000000` command, with optional repeated `--log-url` flags.
These commands are documented for later server execution, not local use now.

Resume a failed job through `POST /api/v2/datasets/<id>/import`. If all selected
snapshots were exhausted before the quota, include an additional `logs` array
of approved sources in that request. Existing committed domains and cursors
are retained. An undersized dataset is never marked ready.

## Data and recovery

- One bounded page is processed at a time; domain uniqueness resides in
  PostgreSQL rather than a 10–50 million-item in-memory set.
- Capture log tree sizes and keep a cursor for each snapshot. Advance by the
  actual number of returned entries, including server-shortened pages.
- Normalize wildcard and IDNA names, reject non-domain values, and discard
  certificate bodies after extraction. Unsupported/malformed entries are
  counted separately. This extracts inventory; it does not verify CT Merkle
  consistency or inclusion proofs.
- Append gzip members to one file. Fsync before committing the corresponding
  database progress. On resume, truncate any uncommitted file suffix using the
  stored byte offset. The dataset remains a single `.txt.gz`, not output shards.
- Upload a verified compressed checkpoint after each million new domains.
  Replace older collector-owned checkpoints only after the newer upload is
  recorded. Failed cleanup is recorded for later attention. At completion,
  publish the final content-addressed file and provenance, and reconcile its
  decompressed line count with committed membership.
- Source connections are separate from the GET connection pool. Provider
  throttling gets bounded retries and Retry-After handling. No ready state or
  successful collection is claimed until the configured quota is reached.

Actual volume, elapsed time, and uniqueness yield depend on the selected logs,
duplicate rate, source availability and operator limits. This code has not
collected 10–50 million domains yet. Production deployment also requires
restored controller access.

Protocol references: [RFC 6962 entries API](https://www.rfc-editor.org/rfc/rfc6962#section-4.6)
and the [official public log list](https://www.gstatic.com/ct/log_list/v3/all_logs_list.json).
