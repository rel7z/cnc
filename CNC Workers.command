#!/bin/zsh
set -u
cd "$(dirname "$0")"
while true; do
  echo '\nCNC Workers — direct SSH, no controller'
  echo '1) Discover workers from ~/.ssh/config'
  echo '2) List workers'
  echo '3) Check SSH connections'
  echo '4) Copy a file to every worker'
  echo '5) Split a TXT file equally across workers'
  echo '6) Execute a command on all workers'
  echo '7) Export worker hosts for Termius'
  echo '8) Resume a transfer'
  echo '9) Provision/resume 10 DigitalOcean workers (8 GB / 4 vCPU)'
  echo '10) Export 3 million WordPress URLs and spread 300k each'
  echo '11) Connect Google Drive once and install worker uploaders'
  echo '12) Check Google Drive on workers'
  echo '13) Preview watched folders and combine settings (no changes)'
  echo '14) Apply watched folders and combine settings to all workers'
  echo '0) Exit'
  read 'choice?Choice: ' || exit 0
  case "$choice" in
    1) python3 infra/worker_fleet.py discover ;;
    2) python3 infra/worker_fleet.py list ;;
    3) python3 infra/worker_fleet.py status ;;
    4|5) read 'input_path?File path: ' || continue; if [[ "$choice" == 5 ]]; then python3 infra/worker_fleet.py send "$input_path" --split; else python3 infra/worker_fleet.py send "$input_path"; fi ;;
    6) read 'worker_command?Command for ALL workers: ' || continue; python3 infra/worker_fleet.py exec "$worker_command" ;;
    7) python3 infra/worker_fleet.py termius ;;
    8) read 'transfer_id?Transfer ID: ' || continue; python3 infra/worker_fleet.py resume "$transfer_id" ;;
    9) python3 infra/worker_fleet_do.py ;;
    10) python3 infra/en_micro_source.py --send ;;
    11) python3 infra/worker_drive.py connect ;;
    12) python3 infra/worker_drive.py status ;;
    13|14) read 'watch_path?Watch JSON file path: ' || continue; if [[ "$choice" == 14 ]]; then python3 infra/worker_drive.py configure --watch-file "$watch_path" --apply; else python3 infra/worker_drive.py configure --watch-file "$watch_path"; fi ;;
    0) exit 0 ;;
  esac
 done
