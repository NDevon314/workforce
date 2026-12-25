#!/usr/bin/env bash
# Workforce installer for macOS / Linux. Run from anywhere: bash scripts/install.sh
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/common.sh

if ! PY="$(find_python)"; then
  echo "Workforce needs Python 3.11 or newer, and none was found." >&2
  echo "Install it from https://www.python.org/downloads/ (or: brew install python), then try again." >&2
  exit 1
fi

# --clear: a half-made one, or one whose Python has since been removed, is made again.
venv_ok || "$PY" -m venv --clear .venv
.venv/bin/python -m pip install --upgrade pip >/dev/null || true
if ! .venv/bin/python -m pip install -e '.[desktop]'; then
  echo "Native window support (pywebview) didn't install; continuing without it (the app opens in your browser)."
  .venv/bin/python -m pip install -e .
fi
[ -f config.yaml ] || cp config.example.yaml config.yaml
install_stamp > .venv/workforce-stamp

if [ -n "$MAC" ]; then START="double-click Start Workforce.command"; else START="bash scripts/run.sh"; fi
cat <<MSG

Workforce is installed.
  Start the app:        $START   (or: .venv/bin/python -m workforce --app)
  Try the demo:         bash scripts/run.sh --mock
  Local models only:    bash scripts/run.sh --local
Then open Setup (⚙ in the dashboard, or /setup) to add your Claude API key and GPU machines.
MSG

# Block commits/pushes that contain API keys
if [ -d .git ] && usable_git; then git config core.hooksPath .githooks && echo "Secret-scan git hooks enabled."; fi
