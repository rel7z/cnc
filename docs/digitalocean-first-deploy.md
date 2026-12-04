# First deployment through CNC Manager

Open `~/Desktop/CNC_Manager.py`, choose **3. First-time deployment**, and choose **digitalocean**. Enter the API token in the hidden prompt. The defaults create one controller and eight workers in Singapore, each with 8 GB RAM and 4 vCPU. Review the displayed monthly price and enter `DEPLOY`.

The same flow provisions or reconciles the account's recorded machines, builds CNC, installs the controller and workers, verifies service and executable hashes, runs harmless worker roundtrips, and checks that spread inputs remain in `/root` after completion. It selects the new controller in CNC Manager, installs macOS auto-reconnect, restores the saved Google Drive profile, and exports `~/Downloads/cnc-workers-auto.conf` containing only workers. It updates exact CNC aliases in `~/.ssh/config`, preserves unrelated hosts, and retains backups in the private deployment directory. The existing shared Mac SSH key is reused.

Prerequisites: the CNC repository, Python 3, Go, Git and OpenSSH on the Mac; an active DigitalOcean account with quota for the selected machines; and a token allowed to manage Droplets and account SSH keys. The first build requires Go dependencies already present in the local module cache. Node and dashboard dependencies are installed on the controller. The default nine-node plan currently costs US$432/month before tax and additional usage; the menu reads the price from the provider before confirmation.

Progress, credentials and the account-to-deployment mapping are private under `.digitalocean/`. Tokens are not passed in command arguments or committed to Git. Repeating the flow for the same account resumes the recorded deployment. Releases are cached per deployment so a changed working tree cannot silently replace the original artifacts on resume. Existing differing or stopped cores cause a clear error and require the drain/update workflow. No cloud resources are deleted by setup. No private processor tools are read, synced or activated; the processor starts paused.

If no renewable Google session is available, or Google revokes it, setup reports that Google consent is required. Infrastructure can be verified independently, but Drive readiness requires authorization. See `infra/DRIVE_RECOVERY.md`.

For scripted recovery after an interrupted run:

```sh
python3 infra/digitalocean/setup.py --state .digitalocean/YOUR_DEPLOYMENT --workers 8 --skip-build
```

Keep the deployment's `release/`, `state.json`, `token`, and saved login together. `--skip-build` selects a verified local release only for initial installation; resumed deployments use their pinned release cache.

Checks: `python3 -m unittest discover -s infra/digitalocean -p test_setup.py -v` and `python3 -m unittest infra/test_cnc_manager.py -q`.

When resuming a recorded account, the worker-count default is read from its saved inventory (for example, seven workers stays seven). Initial setup rejects a changed count before provisioning; use a deliberate scale/update workflow instead. The local SSH handoff archives stale exact CNC worker aliases, including worker 8 when the new deployment uses only seven.
