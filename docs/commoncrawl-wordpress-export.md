# Audited WordPress dataset

The Common Crawl source is stored as domains only. The production target is
500,000 unique verified WordPress hosts. `infra/export-verified-wordpress.py`
creates a single domains-only `.txt.gz` snapshot after that many live results
are available. It does not schedule scans or change any run or worker.

The snapshot reads one repeatable, read-only PostgreSQL transaction and filters
by both run and dataset membership. Only completed tasks with an HTTP response,
WordPress CMS name, verified verdict, and strong generator or paired asset
evidence qualify. Final hostnames are normalized and deduplicated, including
HTTP/HTTPS and IDNA aliases. Probable or unrelated observations are excluded.
The exact target count is required before publishing the local gzip file;
an insufficient count preserves any previous snapshot and uploads nothing.

```sh
/opt/internet-map/venv/bin/python /opt/internet-map/infra/export-verified-wordpress.py \
  --run edcd59b5-3891-4f22-b9e4-abbad6e91f0f \
  --dataset 112ea574-5a2e-4853-95b7-58b6e4819c73 \
  --target 500000 \
  --directory /var/lib/internet-map/datasets/verified-commoncrawl
```

Run the command on the controller as root so it can load the private S3 and
PostgreSQL configuration. It drops to the Internet Map service account before
reading results or writing files. Before uploading, it independently decompresses
the artifact and verifies its line count and SHA-256. S3 upload receipts and an
audit record identify the source, production run, time range, selection rule and
uncompressed checksum. No HTML, response bodies or credentials are exported.

The exporter was tested against disposable PostgreSQL data with duplicate
origins, probable classifications, another CMS, weak evidence, and a separate
run. This validates export behavior; it does not prove that production has
reached 500,000 domains. Completion requires a successful production export,
independent artifact verification and verified S3 receipts.
