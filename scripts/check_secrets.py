#!/usr/bin/env python3
"""Block API keys and other credentials from being committed or pushed.

Usage:
  python scripts/check_secrets.py            # scan staged changes (pre-commit hook)
  python scripts/check_secrets.py --all      # scan every tracked file
  python scripts/check_secrets.py --history  # scan every commit in history
  python scripts/check_secrets.py --range A..B  # scan commits about to be pushed (pre-push hook)

Detects well-known key formats AND the exact values of keys on this machine (env vars and ~/.workforce/secrets.env),
so even an unusual key format is caught. To allow a deliberate fake value on a line, add the comment: secret-scan: allow
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from workforce.secrets import SECRET_PATTERNS, secret_values  # noqa: E402

FORBIDDEN_FILES = re.compile(r"(^|/)(\.env(\..*)?|secrets\.env|config\.yaml|.*\.pem|.*\.key|id_rsa.*|credentials.*\.json)$")
ALLOW_MARK = "secret-scan: allow"
PLACEHOLDER = re.compile(r"(?i)(x{6,}|\.\.\.|<[^>]+>|your[_-]?key|example|placeholder|changeme|dummy|test-key)")


def _allowed_fingerprints() -> set[str]:
    """SHA-256 fingerprints of known-fake values (e.g. in tests), one per line in .secretscan-allow."""
    f = ROOT / ".secretscan-allow"
    if not f.exists():
        return set()
    return {l.split("#")[0].strip() for l in f.read_text().splitlines() if l.split("#")[0].strip()}


ALLOWED = _allowed_fingerprints()


def _fp(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          check=False).stdout


def scan_text(text: str, where: str, real_values: list[str]) -> list[str]:
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        if ALLOW_MARK in line:
            continue
        for v in real_values:
            if v and v in line:
                hits.append(f"{where}:{n}: contains a REAL secret value from this machine")
        for name, rx in SECRET_PATTERNS:
            m = rx.search(line)
            if m:
                token = m.group(m.lastindex or 0)
                if name == "Assigned secret" and PLACEHOLDER.search(token):
                    continue
                if _fp(token) in ALLOWED:
                    continue
                hits.append(f"{where}:{n}: looks like a {name}")
    return hits


def main() -> int:
    args = sys.argv[1:]
    real = secret_values()
    problems: list[str] = []
    if "--all" in args:
        for f in git("ls-files").splitlines():
            if FORBIDDEN_FILES.search(f) and not f.endswith(".example"):
                problems.append(f"{f}: this kind of file must never be committed")
            p = ROOT / f
            if p.is_file() and p.stat().st_size < 2_000_000:
                problems += scan_text(p.read_text(errors="ignore"), f, real)
    elif "--history" in args or "--range" in args:
        rng = args[args.index("--range") + 1] if "--range" in args else "--all"
        commits = git("rev-list", rng).split()
        for c in commits:
            for f in git("diff-tree", "--no-commit-id", "--name-only", "-r", "--root", c).splitlines():
                if FORBIDDEN_FILES.search(f) and not f.endswith(".example"):
                    problems.append(f"{c[:8]} {f}: this kind of file must never be committed")
            patch = git("show", "--format=", "--unified=0", c)
            added = "\n".join(l[1:] for l in patch.splitlines() if l.startswith("+") and not l.startswith("+++"))
            problems += scan_text(added, f"commit {c[:8]}", real)
    else:
        staged = git("diff", "--cached", "--name-only", "--diff-filter=ACMR").splitlines()
        for f in staged:
            if FORBIDDEN_FILES.search(f) and not f.endswith(".example"):
                problems.append(f"{f}: this kind of file must never be committed")
        patch = git("diff", "--cached", "--unified=0")
        cur = "?"
        for line in patch.splitlines():
            if line.startswith("+++ b/"):
                cur = line[6:]
            elif line.startswith("+") and not line.startswith("+++"):
                problems += scan_text(line[1:], cur, real)
    if problems:
        print("SECRET SCAN FAILED: refusing to continue.\n", file=sys.stderr)
        for p in sorted(set(problems)):
            print("  " + p, file=sys.stderr)
        print("\nRemove the secret (keep keys in ~/.workforce/secrets.env or environment variables).\n"
              f"If it's a deliberate fake, add the comment '{ALLOW_MARK}' on that line.", file=sys.stderr)
        return 1
    print("secret scan: clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
