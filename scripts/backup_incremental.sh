#!/bin/bash
# Weekly backup of every file that is not on S3 yet, plus a fresh DB dump.
# All logic lives in backup.py; this only loads the (exported) settings.
set -euo pipefail
SCRIPT_DIR=$(dirname "$(readlink -f "$0")")
PROJECT_ROOT=$(dirname "$SCRIPT_DIR")
[[ -f "$PROJECT_ROOT/.env" ]] && source "$PROJECT_ROOT/.env"
exec python3 "$SCRIPT_DIR/backup.py" incremental
