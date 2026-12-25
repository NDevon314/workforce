#!/usr/bin/env bash
# Launch Workforce in its own window. Extra arguments pass through (e.g. --mock, --local, --fresh).
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/common.sh
if ! venv_ok; then
  echo "Workforce isn't installed yet. Running the installer first..."
  bash scripts/install.sh
fi
exec .venv/bin/python -m workforce --app "$@"
