# Standalone Internet Map deployment

`infra/digitalocean/provision-internet-map.py --state PRIVATE_DIRECTORY --apply` creates or reconciles the December 2026 single-server deployment: Ubuntu 24.04, Singapore, 8 GB / 4 vCPU. Store the DigitalOcean token in `PRIVATE_DIRECTORY/token` with mode 0600. The command checks the current size price against US$48/month, preserves existing servers, saves the new addresses, and writes a dedicated SSH config. Re-run after a timeout to reconcile by the stable server name before retrying creation.

The separate Desktop Internet Map manager accepts `standalone: true` in its private JSON profile. Deployment then packages only Internet Map source, skips CNC API integration, installs the controller/UI and registers a local Go worker. No CNC processor tools are included or activated. Secrets and runtime databases remain outside Git.

Common Crawl/crt.sh collection and live verification are separate from server installation. A 10 million result target means unique verified live WordPress hosts, not ten million imported domains. Report actual progress and provider failures; do not report the target as completed before it is measured.
