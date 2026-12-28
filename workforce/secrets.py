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
    for line in p.read_text(encoding="utf-8").splitlines():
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
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("# Workforce secrets. Keep private.\n")
        for k, v in data.items():
            f.write(f"{k}={v}\n")
    os.replace(tmp, p)
    os.chmod(p, 0o600)
    forget_cache()
    return p


# ---------------------------------------------------------------- leak prevention
import re as _re

# Environment variable names that hold credentials.
SECRET_NAME = _re.compile(r"(API_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_?KEY|AUTH(?!OR))", _re.I)
# Variables that name *where* a secret lives (a path or folder), not the secret itself.
NOT_SECRET_NAME = _re.compile(r"(_FILE|_PATH|_DIR)$", _re.I)
_extra_names: set[str] = {"ANTHROPIC_API_KEY", "BRAVE_API_KEY"}

# Well-known credential formats (used by the scanner and as a last-resort redaction).
# Each starts with its fixed letters and only then looks back for a word boundary: Python jumps straight to those letters,
# while a pattern starting with \b tries every place. All of a business's saved state goes through these every few seconds.
SECRET_PATTERNS = [
    ("Anthropic API key", _re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("OpenAI-style key", _re.compile(r"sk-(?<!\wsk-)(?:proj-)?[A-Za-z0-9_\-]{32,}")),
    ("GitHub token", _re.compile(r"gh[pousr]_(?<!\wgh[pousr]_)[A-Za-z0-9]{30,}")),
    ("GitHub token", _re.compile(r"github_pat_(?<!\wgithub_pat_)[A-Za-z0-9_]{40,}")),
    ("AWS access key", _re.compile(r"A[KS]IA(?<!\wA[KS]IA)[A-Z0-9]{16}\b")),
    ("Google API key", _re.compile(r"AIza(?<!\wAIza)[0-9A-Za-z_\-]{35}\b")),
    ("Hugging Face token", _re.compile(r"hf_(?<!\whf_)[A-Za-z0-9]{30,}\b")),
    ("Slack token", _re.compile(r"xox[baprs]-(?<!\wxox[baprs]-)[A-Za-z0-9\-]{10,}")),
    ("Private key block", _re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Assigned secret", _re.compile(
        r"(?i)\b[A-Z0-9_]*(?:api[_-]?key|secret|token|password)[A-Z0-9_]*\s*[:=]\s*['\"]?([A-Za-z0-9_\-/+]{24,})")),
]


def register_secret_names(*names: str) -> None:
    _extra_names.update(n for n in names if n)


def looks_like_secret(value: str | None) -> bool:
    """A key/token/password value, not an ordinary word or name: no spaces, and long or mixed characters."""
    if not value or len(value) < 8 or any(c.isspace() for c in value):
        return False
    classes = sum(bool(_re.search(rx, value)) for rx in ("[a-z]", "[A-Z]", "[0-9]", "[^A-Za-z0-9]"))
    return len(value) >= 20 or (classes >= 2 and not value.isalpha())


def secret_env_names(env: dict | None = None) -> set[str]:
    env = os.environ if env is None else env
    names = {k for k, v in env.items()
             if SECRET_NAME.search(k) and not NOT_SECRET_NAME.search(k) and looks_like_secret(v)}
    return names | (_extra_names & set(env)) | (set(read_secrets()) & set(env))


_cache: dict = {"t": 0.0, "vals": []}


def secret_values() -> list[str]:
    """Actual secret values on this machine (env + secrets file), longest first. Cached for 5s."""
    import time
    now = time.monotonic()
    if now - _cache["t"] < 5:
        return _cache["vals"]
    vals = {os.environ[k] for k in secret_env_names() if len(os.environ.get(k, "")) >= 8}
    vals |= {v for v in read_secrets().values() if len(v) >= 8}
    _cache["t"], _cache["vals"] = now, sorted(vals, key=len, reverse=True)
    return _cache["vals"]


def forget_cache() -> None:
    _cache["t"] = 0.0


def redact(text: str) -> str:
    """Replace any real secret value or well-known key format with [REDACTED]."""
    if not text:
        return text
    for v in secret_values():
        if v in text:
            text = text.replace(v, "[REDACTED]")
    for name, rx in SECRET_PATTERNS[:-1]:  # skip the broad assignment pattern for runtime text
        text = rx.sub("[REDACTED]", text)
    return text


def keep_start(text: str, n: int) -> str:
    """The first n characters, without the word at the end: half a key isn't recognized as one."""
    if len(text) <= n:
        return text
    tail = text[max(0, n - 5000):n]
    return text[:n - len(tail)] + tail[:max(tail.rfind(c) for c in " \n\r\t") + 1]


def scrubbed_env(keep: set[str] | None = None) -> dict:
    """A copy of os.environ with credential variables removed (for agent-run commands)."""
    env = dict(os.environ)
    for k in secret_env_names(env) - (keep or set()):
        env.pop(k, None)
    return env
