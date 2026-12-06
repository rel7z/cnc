# Domain dataset ingestion

The web API is the control plane. `dataset_job.py` is the ingestion worker;
SQLite stores both catalog records and the durable byte checkpoint. The
worker reads an uncompressed file in bounded batches and holds an advisory
lock shared by API starts and systemd starts.

Each transaction inserts its batch, updates the import counters, and advances
`dataset_jobs.offset`. A crash before commit replays the batch; a crash after
commit resumes at the next byte. `INSERT OR IGNORE` preserves existing sites.
`accepted` counts valid input lines, while `inserted` counts new catalog sites.
A partial legacy import is replayed once; dataset status uses the durable job's
counters rather than adding the legacy prefix again.

The input identity includes the resolved path, size, modification time, and
source label. Keep the source file immutable while a job is active. Changed
files create a new job. Full ingestion is the default; an explicit limit pauses
a job, and the next invocation resumes it.

Production installation:

```sh
cp infra/internet-map-dataset-resume.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable internet-map-dataset-resume
systemctl start internet-map-dataset-resume
```

The service resumes after a reboot and retries failed runs. The API's detached
worker survives an API restart, but systemd is the production supervisor.
Check `systemctl status internet-map-dataset-resume`, the committed
`dataset_jobs` row, and `data/dataset-ingest-status.json`. A status file alone
is not proof that a worker is running. Completion requires EOF, a committed
`completed` checkpoint at the input size, and reconciliation of record counts
against the actual source file.

Registration data establishes domain membership only. It does not create live
HTTP observations or WordPress evidence.
