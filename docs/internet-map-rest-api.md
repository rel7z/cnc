# Targeted REST jobs for Internet Map deployment

`GET /api/jobs/targeted-capabilities` advertises version 1 support.

`POST /api/jobs/targeted` accepts `name`, `command`, a nonempty `worker_ids`
list, and optional `input_file` or `worker_inputs` mapping each selected worker
to its input path. `timeout_seconds` defaults to 300 and accepts 1..3600.
Unknown/offline workers and duplicate IDs are rejected before dispatch. At most
64 workers and 90 MiB per regular input file are accepted. Existing job routes
and broadcast behavior remain unchanged.

Each file is copied intact to an immutable job snapshot. The task uses existing
worker download and retained-input handling; no worker binary upgrade or input
splitting is needed. Worker-specific inputs never cross assignments. Job and
task state are read through the existing `/api/jobs/ID` and `/api/jobs/ID/tasks`.
The input download route is scoped to snapshots of targeted tasks.

The Internet Map manager uses these jobs only for installation and verification.
The homepage scanner then runs as a permanent GET service. The manager never
reads, packages or runs `processor/tools`. Commands contain archive checksums,
not worker credentials. A separate verification task checks the retained input
under `/root` after the installation task has completed.

Validation: `go test -race -run '^TestRESTTargeted' -count=1 .` in `cnc-api`.
