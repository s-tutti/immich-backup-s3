#!/bin/bash
# Full backup (Jan 1 / Jul 1). Resumes an interrupted full if there is one.
# All logic lives in backup.py; this only loads the (exported) settings.
set -euo pipefail
SCRIPT_DIR=$(dirname "$(readlink -f "$0")")
PROJECT_ROOT=$(dirname "$SCRIPT_DIR")
[[ -f "$PROJECT_ROOT/.env" ]] && source "$PROJECT_ROOT/.env"
exec python3 "$SCRIPT_DIR/backup.py" full
