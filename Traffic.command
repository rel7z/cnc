#!/bin/zsh
set -u
cd "${0:A:h}"
python3 infra/worker_traffic.py start
result=$?
if [[ "$result" != 0 ]]; then read 'reply?Press Enter to close…'; fi
exit "$result"
