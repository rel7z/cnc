#!/bin/zsh
set -u
cd "${0:A:h}"
python3 infra/worker_app.py deploy "$@"
result=$?
if [[ "$result" != 0 ]]; then
  echo '\nDeployment did not finish. Existing files and rollback copies are retained.'
fi
read 'reply?Press Enter to close…'
exit "$result"
