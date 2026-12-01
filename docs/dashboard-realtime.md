# Dashboard realtime stream

SSE bootstrap and task updates carry bounded task previews. Each stdout/stderr preview is limited to the last 4 KiB, errors to 1 KiB, and task payloads are omitted. This projection copies values without changing task storage or detail API responses. Full output remains available from the job task detail API while retained by the job-history policy.

The controller emits a heartbeat every 15 seconds. The dashboard streaming parser scans incoming chunks once and joins a complete frame once, avoiding repeated scans of large historical output. EventProvider clears scheduled reconnects on unmount.

Regression checks:

- `cd cnc-api && go test . -run 'TestDashboard|TestRealtimeSnapshot'`
- `cd cnc-ui && node --experimental-strip-types --test lib/dashboard-stream.test.mjs lib/dashboard-stream-wiring.test.mjs`

The large-frame regression feeds a 50 MiB snapshot in 64 KiB chunks. The emitted bootstrap excludes task log history. Tests also verify stored output is unchanged by realtime projections.
