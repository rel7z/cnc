# One fleet: CNC + Internet Map

Use **Internet Map Manager → Deploy/update CNC + Internet Map**, or:

```sh
python3 infra/internet_map_manager.py deploy --fleet-state /absolute/path/to/fleet-state
```

The private fleet directory contains `token` (DigitalOcean token, mode 0600),
`state.json` inventory and the pinned bootstrap release. The Manager can discover
an existing CNC deployment profile; `--fleet-state` resolves ambiguity. A fresh
fleet can start with only its private token file. Default region: sgp1; one
controller plus eight workers, all 8 GB / 4 vCPU. The account must be active,
quota sufficient, and the selected plan must stay within the existing $48/node
monthly baseline. No existing server is deleted or silently replaced.

The combined mode is the default, including older standalone profiles. Explicit
standalone remains available with `--standalone`. `--controller-only` is reserved
for standalone operation; a combined deployment verifies all eight workers.

## Ordering and recovery

1. Authenticate DigitalOcean, validate account/quota/plan and inventory IDs.
   A 401, locked server or missing saved server stops before deployment changes.
2. Bootstrap CNC using its existing resumable installer, or adopt a healthy CNC
   fleet. Preserve existing jobs, processor state and credentials. A stopped or
   differing partially installed core is refused by the bootstrap safety guard.
3. Select the verified controller in both Manager profiles and enable existing
   automatic Drive recovery. Reconcile only CNC workers whose running binary
   differs from the controller artifact or whose spread workspace is not /root;
   the existing drain/update workflow retains rollback artifacts.
4. Install Internet Map, then its durable admission/projector/retention services.
   Existing Map controllers use the component-aware updater. Initial installs
   keep scheduled backups disabled; regression databases are disposable clusters.
5. Register and deploy eight Map agents through the private CNC REST connection.
   Wait for all eight fresh heartbeats. Verify harmless spread input delivery and
   retained /root copies using the existing CNC proof workflow.
6. Restore the saved private Drive profile and check both enabled and authorized.
   Report `ready` only when both apps, all workers and Drive pass; otherwise
   report `requires_google_consent` without repeating successful installations.

`unified-deployment.json` is a private per-release checkpoint. Failed phases
resume; completed phases are revalidated. Old journals are retained when the
release changes. Remote controller installations use a stable systemd unit per
release, so a lost terminal reconnects to the same operation. Successful CNC
bootstrap is not rolled back when a later Map stage fails.

## API compatibility

`POST /api/v2/deployments` accepts optional UUID `request_id`. Repeating the ID
with the same artifact, worker set and parallelism returns the original job;
changing those parameters returns 400. Requests without this field keep their
previous behavior. Manager persists this ID before submitting a worker rollout,
so retry after a lost response cannot queue a second job.

Secrets remain in private local/server files and never enter release archives,
Git or the unified journal. No private processor tool is packaged or activated.
Data recovery still requires a valid existing backup; provisioning cannot recover
an inaccessible database without one.

## Reliability update: reader v2

Existing CNC is now classified as absent, degraded or healthy before bootstrap.
An unreachable endpoint or offline worker never proves absence. Degraded
installations get service starts only; unresolved degradation fails without
reinstalling the controller. Both local and remote deploy locks fence concurrent
operators. Server installations reuse success only when the current installed
release receipt matches, and recheck it after systemd completion.

The component updater never extracts over an active Python release. It retains
unchanged Go artifacts and the UI PID, handles transitional systemd states, and
restores links, units and changed binaries on failure. Persistent reader guards
continue to enforce the database floor even after restoring old unit files.

After fresh worker verification, `compact_storage` separately verifies all live
readers and activates compact storage/capacity admission. A failed cutover is
checkpointed and retried without repeating CNC bootstrap or resetting runs.
See [receipt lifecycle](receipt-lifecycle-migration.md) for the canary prerequisite
and the compatible-rollback boundary. Worker retained input verification now
checks the actual `/root` file bytes again on resumed deployments.

CI is isolated to disposable Ubuntu runners and local synthetic fixtures. This
source release does not deploy to the locked provider account or restore an
expired Google session by itself. Actual provider access and Google consent
remain requirements before a production deployment can be reported ready.

## Continuous dispatcher

The installed discovery service selects `managed_dispatch=true`. CC/CT source
processes only commit prepared inputs and checkpoints; the separate
`internet-map-campaign-scheduler` service releases work every half second. It
makes no provider/download requests. Source transactions no longer hold the
campaign control row while importing domains: the counter update happens at
the end, allowing already prepared inputs to dispatch while a source is slow.

Runtime dispatch needs one available worker, not the full provisioned pool.
Partial corpora are sealed and released without waiting for a 50-million-host
threshold. A slow earlier corpus does not prevent a later prepared pack from
running. Lease sizes distribute available input over the current workers, with
at most 5,000 hosts per continuous block. Older API clients keep their original
staging behavior until the installed service selects the new mode.

If capacity admission needs a measurement, the scheduler creates exactly one
1,000-host sample from existing input, waits for its committed projection, then
measures and retries the held release automatically. Creating this sample is
outside the larger dispatch transaction so a capacity refusal cannot roll it
back. Explicitly paused/stopped work is never silently restarted.

Discovery telemetry is bounded and nonblocking. The UI displays dispatcher and
source progress alongside result storage/export. A CPU or disk hold remains a
visible resource condition; it does not discard input, results or worker spool.

The service resumes saved targets/checkpoints but adopts its current worker-pool
selector, so a dead saved single-worker alias cannot fence a replacement fleet.
A committed release is recognized even after systemd forgets its transient
installer unit; an inactive core service is started without reinstalling or
restarting an unchanged dashboard.
