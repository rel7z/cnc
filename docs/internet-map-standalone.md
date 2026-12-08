# Standalone Internet Map deployment

`infra/digitalocean/provision-internet-map.py --state PRIVATE_DIRECTORY --apply` creates or reconciles the December 2026 single-server deployment: Ubuntu 24.04, Singapore, 8 GB / 4 vCPU. Store the DigitalOcean token in `PRIVATE_DIRECTORY/token` with mode 0600. The command checks the current size price against US$48/month, preserves existing servers, saves the new addresses, and writes a dedicated SSH config. Re-run after a timeout to reconcile by the stable server name before retrying creation.

The separate Desktop Internet Map manager accepts `standalone: true` in its private JSON profile. Deployment then packages only Internet Map source, skips CNC API integration, installs the controller/UI and registers a local Go worker. No CNC processor tools are included or activated. Secrets and runtime databases remain outside Git.

Common Crawl/crt.sh collection and live verification are separate from server installation. A 10 million result target means unique verified live WordPress hosts, not ten million imported domains. Report actual progress and provider failures; do not report the target as completed before it is measured.

## Reuse that server as the CNC controller

`infra/digitalocean/provision.py --controller-id DROPLET_ID --roles controller worker-1 worker-2 worker-3 worker-4 worker-5 worker-6 worker-7 worker-8 --apply` adopts the explicitly chosen existing controller and creates only missing workers. The private state keeps `adopt_controller_id`, so CNC Manager can reconcile subsequent runs without creating another controller. The selected controller must match the region and 8 GB size.

`infra/digitalocean/build-remote.py --ssh-config PRIVATE_STATE/ssh_config --output PRIVATE_RELEASE` builds the release on the controller using the existing Internet Map Go runtime; private processor tools are pruned before source traversal. Supply `CNC_DO_RELEASE_DIR=PRIVATE_RELEASE` when running `setup.py --skip-build`. Setup validates live binaries, all eight workers, durable `/root` inputs, dashboard authentication and Drive recovery.

Wire the Internet Map profile to the verified CNC Manager connection, then use the Map manager's worker deployment action. It deploys agents through the CNC REST API. For staged collection, use the Map repository's `infra/enable-wordpress-campaign.py --cnc --all-workers --min-workers 8 --collect-before-scan 50000000 --target 10000000` on the controller, optionally adopting an existing source dataset. Results publish to CNC Merged/wordpress.txt. Google must authorize Drive again if its saved refresh token has expired or been revoked.
