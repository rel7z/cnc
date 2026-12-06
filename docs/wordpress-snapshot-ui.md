# WordPress snapshot export from Results

Open `http://127.0.0.1:13501/#results`. The verified WordPress snapshot card provides a source run/dataset selector, a numeric **Target WordPress verified** field (default 500,000; range 1–10,000,000), and **Export snapshot**. Existing S3-restored datasets are supported.

The server queues one durable snapshot job. It reads verified evidence from the selected run and its dataset membership, normalizes/deduplicates final hostnames, and publishes exactly the requested number in one TXT.gz file. Status refreshes every three seconds. If fewer qualifying unique domains exist, the job reports the available count and leaves no partial download. It does not wait indefinitely for the target or change the scan run's state.

Ready jobs provide an authenticated download. SHA-256, record count, source IDs, timestamps, and backup receipts are retained in `get_snapshots`. The configured storage backend receives a backup; a failed backup is reported while preserving the verified local download. Interrupted jobs resume on controller startup. Data files live under the controller data directory's `snapshots/` subdirectory. This export is separate from the cumulative `/opt/cnc/merged/wordpress.txt` mirror.

API, using existing administrator authentication:

- `GET /api/v2/results/snapshot-sources`: ready datasets associated with runs.
- `GET /api/v2/results/snapshots`: latest 100 jobs.
- `POST /api/v2/results/snapshots`: `{run_id,dataset_id,target}`; returns job ID. Concurrent identical pending requests reuse the job.
- `GET /api/v2/results/snapshots/{id}/download`: ready snapshot file.

The snapshot module attaches its routes and additive job table to the existing application; it runs exports on a separate database connection with one export worker. Existing scan dispatch behavior is preserved in the live deployment. Prepared block-dispatch changes remain separate from this production patch.

Validation on 5 December 2026: four snapshot tests and 26 existing backend tests passed on the server. Coverage includes scope, exact count, duplicate canonical hosts, invalid target, insufficient inventory, interrupted-job recovery, authenticated downloads, and cloud-backup failure. The Next production build passed on the server. In the live UI, zero disabled export; changing the target to five queued job `c5d3df81-e2cd-4ce3-b7c7-cfe04a1505ad`, which reached ready with five unique domains and a verified AWS S3 receipt. Downloading through the actual UI proxy yielded the original 58-byte gzip with matching SHA-256 `94592ea2295f5e9449bc5d4a6bb0c587c6ac568bede8fdd22e0a9e6aeef5c2d3`. The run remained paused and the merged-file timer stayed active.

Deployment note: validation source directories must be real copies, not preserved symlinks to the deployed release. A preserved directory symlink was detected during staging; comparison to the saved production file showed only the intended two-line snapshot hook. The staging symlink was replaced with an independent dereferenced copy before activation. Existing server/page backups and the previous UI build are retained in `/opt/internet-map/maintenance/snapshot-ui-20261205/`.
