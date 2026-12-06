# Selected-plugin searches

Prepared source only. This feature has not been deployed or run against public targets as part of implementation.

## User workflow

Open Plugins. The first section shows WordPress — All-time, its unique domain count and backfill progress. Search the official catalog, select one or more plugins with checkboxes (up to 1,000), or select matching entries. Selections survive search and pagination. Start scan snapshots the current dataset and performs fresh GETs. A domain matches any selected plugin.

Choose a search to see progress, per-plugin counts, evidence, and detected / not detected / inconclusive results. Download matching domains as deduplicated TXT, optionally filtered by plugin. Downloads during an active scan contain results available while exporting; finish the run for a complete export.

## Data flow and compatibility

The fixed system dataset `9b920962-1457-4c85-8a1f-f6568d04b114` uses existing domain/membership tables with `source_type=legacy` and `source_config.system=wordpress_all_time`. URLs are normalized using the importer, with the leading www alias removed to follow WordPress analyzer host equivalence. Protocol, path and repeated observations do not create duplicate targets. Other subdomains remain distinct.

Initial backfill walks historical results and cumulative `get_wordpress_origins` in bounded 5,000-row pages. Each checkpoint commits with membership changes. Invalid stored URLs are skipped. Completion unlocks plugin searches. New authoritative verified observations enqueue candidate hosts in the same transaction as result acceptance. A background consumer drains these candidates; already-known members are excluded from the enqueue path. Errors are visible and retried; shutdown finishes the current bounded DB operation.

Membership insertion takes a dataset row lock that conflicts with run creation's share lock. This prevents in-flight membership inserts with earlier sequence IDs from appearing inside a supposedly frozen run snapshot. Newly committed memberships after creation belong to the next run.

`POST /api/v2/runs` accepts optional `plugin_slugs` (1–1,000 catalog slugs, deduplicated), restricted to the all-time dataset, without range or follow-import settings. Selected slugs, `plugin_match=any`, and `snapshot_domains` are stored in run policy. Both task and dataset-block dispatch use the same acceptance path and require no worker protocol change.

Run-scoped insert-only search projections and aggregate counters use the existing authoritative receipt, lease-owner and generation fences. Retryable attempts do not count until terminal. Historical inventory never supplies new-run matches. Replay and stale uploads cannot double count. The general GET transport and WordPress analyzer are unchanged.

Homepage limits remain 64 KiB and 32 observed plugins. A positive asset match is evidence even on a partial page. A negative requires an HTTP response, complete plugin analysis, matching target host and an untruncated body. All other outcomes are inconclusive. Catalog versions and asset version hints do not establish installed versions or vulnerability.

## API additions

All endpoints use existing admin authentication and the Next `/api/v2` proxy.

- `GET /plugins/dataset`: system dataset ID, unique count, backfill phase/checkpoint count, error.
- `GET /plugins/choices?search=`: up to 1,000 matching current popular catalog entries and `has_more`.
- `GET /plugins/searches`: 100 latest plugin searches.
- `GET /plugins/searches/{id}`: frozen configuration, status, progress and per-plugin counts.
- `GET /plugins/searches/{id}/results?state=detected&slug=&after=0`: 50-row keyset pagination with `next` domain ID.
- `GET /plugins/searches/{id}/download?slug=`: bounded-page streaming TXT of unique detected domains.

Existing GET runs, plugin catalog refresh and cumulative inventory remain compatible. Schema additions are idempotent and included in startup initialization and installation schema. No application credentials are exposed to the browser.

## Validation

Run `test_plugin_search.py` and the existing GET/block/plugin/snapshot integration suites against the separate `get_wp_validation` database with disposable schemas. Tests cover restartable backfill, live dedup, snapshot concurrency, selections, any-match behavior, run isolation, auth, pagination filters/downloads, stale uploads/replay, retries, partial/non-HTML/cross-host/missing-worker evidence, and actual block result ingestion. Build Next with TypeScript on isolated server staging. Existing Go fixture coverage verifies one GET supplies WordPress/plugin evidence; no Go behavior changes are required here.
