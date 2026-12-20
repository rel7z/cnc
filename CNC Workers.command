#!/bin/zsh
set -u
cd "${0:A:h}"
exec python3 infra/worker_app.py menu
