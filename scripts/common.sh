# Shared by install.sh, run.sh and Workforce.command (macOS / Linux). Source it from the project folder.

MAC=""
[ "$(uname -s)" = "Darwin" ] && MAC=1
# Where Homebrew and python.org put programs, in case this was started without them on PATH.
PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:/Library/Frameworks/Python.framework/Versions/Current/bin"

new_enough() { "$1" -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; }

# Prints a Python 3.11 or newer: $PYTHON if that's one, else the usual names.
find_python() {
  local name path
  for name in ${PYTHON:+"$PYTHON"} python3.13 python3.12 python3 python3.14 python3.11 python; do
    path="$(command -v "$name")" || continue
    # A Mac's own python3 is too old, or only opens an "install developer tools" window.
    [ -n "$MAC" ] && [ "$path" = /usr/bin/python3 ] && continue
    if new_enough "$path"; then echo "$path"; return 0; fi
  done
  return 1
}

# git, unless it's only the Mac's stand-in that opens an "install developer tools" window.
usable_git() {
  local path
  path="$(command -v git)" || return 1
  [ -z "$MAC" ] || [ "$path" != /usr/bin/git ] || xcode-select -p >/dev/null 2>&1
}

venv_ok() { [ -x .venv/bin/python ] && new_enough .venv/bin/python; }

# Changes with a new version, new requirements, or a moved folder.
install_stamp() { { pwd; cat pyproject.toml workforce/__init__.py; } | cksum; }

needs_install() { ! venv_ok || [ "$(cat .venv/workforce-stamp 2>/dev/null)" != "$(install_stamp)" ]; }
