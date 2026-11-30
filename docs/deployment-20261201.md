# DigitalOcean CNC deployment — 1 December 2026

Nine Singapore Droplets were created: one controller and eight workers. Each has 8 GB RAM and 4 vCPU. The plan total is US$432/month before taxes and additional usage.

Controller public address: `167.172.88.162`. CNC Manager selects the verified controller and exposes the private dashboard at `http://localhost:8120/dashboard`. Its macOS auto-reconnect service is installed. Google Drive is enabled and authorized using the existing private recovery profile.

All nine services and hardware configurations were checked through SSH. Running controller and worker executable hashes match the release manifest; the controller downloadable worker binary matches the installed worker release. All eight workers completed a harmless broadcast and a separate spread fixture. After task cleanup, each retained `/root/cnc-durable-proof-20261201.txt` matched its task input hash and each configuration used `spread_workspace_root: /root`.

Processor remains paused. No private processor tools were accessed, copied, or activated. Runtime credentials, provider state, machine-specific Manager configuration, and verification receipts remain in private local storage outside Git.

Repeatable provisioning and installation use `infra/digitalocean/provision.py`, `build-release.py`, `install-controller.py`, and `install-worker.py`. For this deployment the private state directory is `.digitalocean/new-20261201`; the release directory is `.digitalocean/release`. Google session recovery follows `infra/DRIVE_RECOVERY.md`.
