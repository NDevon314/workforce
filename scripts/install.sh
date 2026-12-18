#!/usr/bin/env bash
# Workforce installer for macOS / Linux. Run from anywhere: bash scripts/install.sh
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "Python 3.11+ is required. Install it from https://www.python.org/downloads/ and re-run." >&2; exit 1
fi
"$PY" - <<'PYEOF' || { echo "Python 3.11 or newer is required (found $($PY --version 2>&1))." >&2; exit 1; }
import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)
PYEOF

[ -d .venv ] || "$PY" -m venv .venv
# shellcheck disable=SC1091
source .venv/bin/activate
python -m pip install --upgrade pip >/dev/null
if ! python -m pip install -e '.[desktop]'; then
  echo "Native window support (pywebview) didn't install; continuing without it (the app opens in your browser)."
  python -m pip install -e .
fi
[ -f config.yaml ] || cp config.example.yaml config.yaml

cat <<MSG

Workforce is installed.
  Start the app:        bash scripts/run.sh            (or: .venv/bin/python -m workforce --app)
  Try the demo:         bash scripts/run.sh --mock
  Local models only:    bash scripts/run.sh --local
Then open Setup (⚙ in the dashboard, or /setup) to add your Claude API key and GPU machines.
MSG

# Block commits/pushes that contain API keys
if [ -d .git ]; then git config core.hooksPath .githooks && echo "Secret-scan git hooks enabled."; fi
