#!/bin/bash
# Hourly: finish an interrupted backup. Does nothing when there is none.
# All logic lives in backup.py; this only loads the (exported) settings.
set -euo pipefail
SCRIPT_DIR=$(dirname "$(readlink -f "$0")")
PROJECT_ROOT=$(dirname "$SCRIPT_DIR")
[[ -f "$PROJECT_ROOT/.env" ]] && source "$PROJECT_ROOT/.env"
exec python3 "$SCRIPT_DIR/backup.py" resume
