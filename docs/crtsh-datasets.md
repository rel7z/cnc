# Certificate Transparency dataset expansion

The `crt.sh` source expands a **ready dataset already in the catalog**. It uses
its existing canonical hosts as certificate-search seeds. A new child dataset
records its parent and seed cursor; all names reuse `get_domains`, and the
parent's sealed membership and source backup remain intact.

```text
existing dataset → bounded seed page → crt.sh / shared cache
                → canonical in-scope DNS names → shared domain catalog
                → one normalized TXT.gz → existing GET run workflow
```

## API and dashboard

The Dataset page has a **Certificate Transparency / crt.sh** section. Choose a
parent, select 1–100 seeds (default 20), and expand. Import progress shows
completed seeds, new domains, and known names skipped. “Use next batch” restores
the persisted parent and next cursor after a page reload.

```http
POST /api/v2/datasets/crtsh
Authorization: Bearer <existing controller administrator key>
Content-Type: application/json

{
  "source_dataset": "112ea574-5a2e-4853-95b7-58b6e4819c73",
  "seed_limit": 20,
  "after": 0,
  "new_only": true
}
```

The response includes the child dataset ID, seed count, `next_seed_cursor`, and
`has_more_seeds`. Reuse the returned cursor as `after` to expand the next page.
Seed membership IDs are opaque cursors; they are not row counts. By default,
already cataloged names never become new child scan targets. With
`new_only=false`, existing domain identities can also be linked for provenance.

After import reaches `ready`, select the child in **Engine** to create a GET
run. Creating or expanding a dataset does not automatically scan websites.
Certificate names alone do not establish reachability, ownership, or WordPress.

## Integrity and failure recovery

- Parse JSON `name_value` and `common_name`, including multiline SAN names.
  Strip a leading wildcard; normalize case, trailing dots and IDNA; reject IPs,
  URLs, emails, malformed names and private suffixes. Keep only the seed or its
  DNS descendants, with an explicit dot boundary.
- Cache normalized names and response SHA-256 per seed for 24 hours. Certificate
  bodies and HTML are not retained. Domain lists and small provenance metadata
  are stored; the dataset payload is one compressed TXT file.
- Serialize outbound crt.sh requests with a PostgreSQL advisory lock and a
  local one-request-per-second policy. A provider `Retry-After` is respected up
  to five minutes for throttling/service errors. This is our collector policy,
  not a claim about a published crt.sh SLA.
- Bound each response to 8 MiB and 100,000 unique names per seed. Oversized or
  malformed responses fail explicitly instead of silently importing a prefix.
- Commit each seed's domain memberships, counters, provenance and progress
  atomically. On a failed import, `POST /api/v2/datasets/<child-id>/import`
  resumes after the last committed seed, using cached responses when available.
- The CT collector uses a dedicated database connection, outside the GET
  connection pool. Network waits and provider cooldowns do not occupy GET pool
  connections. Existing import-slot bounds still apply to source jobs.

`get_ct_cache` and `get_source_rate` are additive tables. The source-type check
is migrated to accept `crtsh`; no existing domain, dataset, run or result is
removed. New-only insertion uses `INSERT ... ON CONFLICT DO NOTHING RETURNING`
in one transaction, preserving global identity under concurrent imports.

For internet-wide continuous expansion, feed bulk/live CT logs into the same
normalization and catalog insertion boundary. The crt.sh search adapter is
intended for selected seed batches rather than millions of search requests.

## Validation and rollout

Tests cover parsing/scoping, IDNA and duplicates, malformed/oversized responses,
cache reuse, new-only and known membership, source cursor and checkpoint resume,
old-schema migration, provider cooldown and lock release, API authentication,
and continued API access with a one-connection GET pool while CT fetch is blocked.
The test database is a disposable PostgreSQL 16 container, separate from live
controller data. The existing backend suite and production Next.js build are
also checked. A single live `example.com` query returned 85 certificate records
and seven unique in-scope names; no bulk source acquisition was started.

The Desktop manager package includes the adapter and tests; its controller
installer runs the CT tests before enabling a release. Production deployment
requires access to the existing controller. DigitalOcean account lock recovery
is still required; this feature has not been deployed to that locked fleet.

The JSON-array response format is supported by the
[crt.sh publisher's schema change](https://github.com/crtsh/certwatch_db/commit/f4f46ea37c23543c4cdf1a3c8867d68967641807).
