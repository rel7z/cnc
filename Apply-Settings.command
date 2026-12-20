#!/bin/zsh
set -u
cd "${0:A:h}"
python3 infra/worker_drive.py configure --watch-file "$PWD/cnc-drive-settings.json" --apply
result=$?
read 'reply?Press Enter to close…'
exit "$result"
