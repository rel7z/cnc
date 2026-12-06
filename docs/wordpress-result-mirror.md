# Verified WordPress result mirror

The Results UI reads scan metadata from PostgreSQL `internet_map_get`, primarily `get_results` joined to `get_tasks` and `get_domains`. Source datasets backed up to S3 are separate from these scan-result records.

On the controller, verified WordPress origin URLs are mirrored into one cumulative file:

`/opt/cnc/merged/wordpress.txt`

The source is `get_wordpress_origins` (unique origin primary key). The export is a sorted TXT list with one origin URL per line. It excludes unknown, probable, no-evidence, and unsuccessful scan observations. Deduplication is by exact canonical origin URL; HTTP and HTTPS origins remain distinct.

`internet-map-wordpress-export.timer` runs `internet-map-wordpress-export.service` every 30 seconds after the preceding export finishes. The service reads through the `internet-map` database role, publishes the file atomically, and records its SHA-256 and URL count in `/var/lib/internet-map/wordpress-export.json`. Existing unrelated files in `merged` are left intact. An externally replaced `wordpress.txt` is preserved before the next managed publication.

Activated and checked on 5 December 2026. The first publication held 12,157 URLs; the automatic next publication held 14,464 URLs. Checks confirmed zero duplicate lines, zero URLs absent from the verified catalog, matching file/state SHA-256, an enabled timer, and an unchanged controller PID/restart count. Both exporter preservation/idempotency tests passed on the server.

The mirror duplicates verified inventory into the requested directory; it does not remove results from PostgreSQL or start any downstream task.
