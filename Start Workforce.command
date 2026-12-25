#!/usr/bin/env bash
# Double-click this on a Mac. It updates (if you got Workforce with git), installs when needed, and opens Workforce.
{   # read the whole file before running it: the update below may replace it
cd "$(dirname "$0")" || exit 1
. scripts/common.sh
# Keep the window open on a failure, so the reason can be read.
trap 'code=$?; if [ $code -ne 0 ] && [ $code -ne 130 ] && [ -t 0 ]; then echo; read -r -p "Workforce could not open. The reason is above. Press Enter to close." _; fi' EXIT

if [ -e .git ] && usable_git; then
  echo "Checking for updates..."
  GIT_TERMINAL_PROMPT=0 GCM_INTERACTIVE=Never GIT_SSH_COMMAND="ssh -oBatchMode=yes -oConnectTimeout=10" \
    git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=20 pull --ff-only -q \
    || echo "Couldn't update. Opening the version you have."
fi

if ! venv_ok && ! find_python >/dev/null; then
  echo "Workforce needs Python, a free program, version 3.11 or newer. This computer doesn't have it yet."
  if command -v brew >/dev/null 2>&1; then
    answer=""
    read -r -p "Install it now with Homebrew? Type y and press Enter: " answer || true
    case "$answer" in [Yy]*) brew install python@3.13 && hash -r ;; esac
  elif [ -n "$MAC" ]; then
    echo "Opening python.org. Download and run the macOS installer, then double-click Start Workforce again."
    open "https://www.python.org/downloads/"
    exit 1
  fi
  if ! find_python >/dev/null; then
    echo "Install Python from https://www.python.org/downloads/ and then start Workforce again."
    exit 1
  fi
fi

if needs_install; then
  echo "Installing Workforce. This may take a few minutes..."
  if ! bash scripts/install.sh; then
    venv_ok && .venv/bin/python -c 'import workforce, fastapi, uvicorn' >/dev/null 2>&1 || exit 1
    echo "Couldn't finish installing. Opening it with what's already there."
  fi
fi

echo "Keep this window open while you use Workforce: closing it stops Workforce."
bash scripts/run.sh "$@"
exit
}
