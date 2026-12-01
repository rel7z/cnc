# DigitalOcean CNC deployment — 1 December 2026

Nine Singapore Droplets were created: one controller and eight workers. Each has 8 GB RAM and 4 vCPU. The plan total is US$432/month before taxes and additional usage.

Controller public address: `167.172.88.162`. CNC Manager selects the verified controller and exposes the private dashboard at `http://localhost:8120/dashboard`. Its macOS auto-reconnect service is installed. Google Drive is enabled and authorized using the existing private recovery profile.

All nine services and hardware configurations were checked through SSH. Running controller and worker executable hashes match the release manifest; the controller downloadable worker binary matches the installed worker release. All eight workers completed a harmless broadcast and a separate spread fixture. After task cleanup, each retained `/root/cnc-durable-proof-20261201.txt` matched its task input hash and each configuration used `spread_workspace_root: /root`.

Processor remains paused. No private processor tools were accessed, copied, or activated. Runtime credentials, provider state, machine-specific Manager configuration, and verification receipts remain in private local storage outside Git.

Repeatable provisioning and installation use `infra/digitalocean/provision.py`, `build-release.py`, `install-controller.py`, and `install-worker.py`. For this deployment the private state directory is `.digitalocean/new-20261201`; the release directory is `.digitalocean/release`. Google session recovery follows `infra/DRIVE_RECOVERY.md`.

## Worker 4 access repair — 2 December 2026

Worker 4 remained online and its SSH listener was healthy. Public port 22 was reachable from the controller but timed out from the owner's Mac; there was no DigitalOcean firewall attached. The exact upstream routing cause was not established.

The Mac SSH alias now uses the controller as a jump host to the worker private address. The existing Termius host uses worker 1 as its Host Chain gateway to `10.104.0.6:22`. Its ECDSA host fingerprint was checked over the previously trusted private SSH route before saving. The Termius terminal connected successfully. No cloud service or worker job was restarted.

Keep these access routes in the owner's private SSH/Termius configuration. They do not require changing the worker's public IP, login credentials, or application configuration.
