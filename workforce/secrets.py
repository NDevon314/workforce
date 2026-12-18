"""User secrets (e.g. the Claude API key) stored outside the repo in ~/.workforce/secrets.env (mode 600)."""
from __future__ import annotations

import os
from pathlib import Path


def secrets_path() -> Path:
    return Path(os.path.expanduser("~")) / ".workforce" / "secrets.env"


def read_secrets() -> dict[str, str]:
    p = secrets_path()
    out: dict[str, str] = {}
    if not p.exists():
        return out
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def load_secrets_into_env() -> list[str]:
    """Put stored secrets into os.environ without overriding variables already set. Returns names loaded."""
    loaded = []
    for k, v in read_secrets().items():
        if k not in os.environ and v:
            os.environ[k] = v
            loaded.append(k)
    return loaded


def write_secret(name: str, value: str) -> Path:
    p = secrets_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    data = read_secrets()
    data[name] = value
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("# Workforce secrets. Keep private.\n")
        for k, v in data.items():
            f.write(f"{k}={v}\n")
    os.replace(tmp, p)
    os.chmod(p, 0o600)
    return p
