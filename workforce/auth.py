"""Sign-in for using Workforce from other devices (your phone at home, or anywhere through Tailscale).

- Requests made on this computer to http://127.0.0.1 or http://localhost need no sign-in, as before.
- Every other request must sign in with the password set on the Settings page. Requests that arrive through a
  proxy on this computer (for example `tailscale serve`) count as remote, because they carry forwarding headers.
- The password is stored only as a salted PBKDF2-SHA256 hash in ~/.workforce/auth.json (readable only by you),
  next to hashed session tokens. Changing the password or "Sign out all devices" ends every session.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlparse

ITERATIONS = 310_000
MIN_PASSWORD = 8
SESSION_DAYS = 30
COOKIE = "wf_session"
FAIL_LIMIT = 5             # failed sign-ins per address...
FAIL_WINDOW_S = 300        # ...within this many seconds, then wait
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
PROXY_HEADERS = (b"x-forwarded-for", b"x-forwarded-host", b"x-forwarded-proto", b"forwarded", b"x-real-ip",
                 b"tailscale-user-login")
# Reachable without signing in: the sign-in page itself and static files (no secrets in them).
PUBLIC_PREFIXES = ("/static/",)
PUBLIC_PATHS = {"/login", "/api/auth/login", "/api/auth/status", "/manifest.webmanifest", "/sw.js", "/favicon.ico"}
# Webhooks (webhooks.py): outside services call these without signing in, so the route checks its own secret token.
# Only the exact shape POST /hooks/<routine id> gets through; nothing else under /hooks, and no other method.
HOOK_PATH = re.compile(r"/hooks/[A-Za-z0-9_-]{1,64}")


def is_hook_call(scope) -> bool:
    return (scope.get("type") == "http" and scope.get("method") == "POST"
            and HOOK_PATH.fullmatch(scope.get("path") or "") is not None)


def auth_path() -> Path:
    return Path(os.path.expanduser("~")) / ".workforce" / "auth.json"


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def hash_password(password: str, salt: bytes | None = None, iterations: int = ITERATIONS) -> dict:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return {"algo": "pbkdf2_sha256", "iterations": iterations, "salt": salt.hex(), "hash": digest.hex(),
            "set_at": time.time()}


class AuthStore:
    """auth.json: password hash, hashed sessions and the saved remote-access choice. Re-read when the file changes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict = {}
        self._mtime: float | None = None
        self._path: Path | None = None
        self.fails: dict[str, list[float]] = {}

    # ---------------------------------------------------------------- file
    def _load(self) -> dict:
        p = auth_path()
        try:
            mtime = p.stat().st_mtime
        except OSError:
            self._data, self._mtime, self._path = {}, None, p
            return self._data
        if p != self._path or mtime != self._mtime:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
            self._data = data if isinstance(data, dict) else {}
            self._mtime, self._path = mtime, p
        return self._data

    def _save(self, data: dict) -> None:
        p = auth_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(p.parent, 0o700)
        except OSError:
            pass
        tmp = p.with_name(p.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, p)
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
        self._data, self._path = data, p
        try:
            self._mtime = p.stat().st_mtime
        except OSError:
            self._mtime = None

    # ---------------------------------------------------------------- password
    def has_password(self) -> bool:
        with self._lock:
            return bool(self._load().get("password", {}).get("hash"))

    def set_password(self, password: str) -> None:
        if len(password or "") < MIN_PASSWORD:
            raise ValueError(f"Use at least {MIN_PASSWORD} characters.")
        with self._lock:
            data = dict(self._load())
            data["password"] = hash_password(password)
            data["sessions"] = {}          # a new password signs out every device
            self._save(data)

    def verify_password(self, password: str) -> bool:
        with self._lock:
            rec = self._load().get("password") or {}
        if not rec.get("hash"):
            return False
        try:
            got = hash_password(password or "", bytes.fromhex(rec["salt"]), int(rec.get("iterations", ITERATIONS)))
        except (ValueError, KeyError):
            return False
        return hmac.compare_digest(got["hash"], rec["hash"])

    # ---------------------------------------------------------------- sessions
    def new_session(self, device: str = "", ip: str = "") -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            data = dict(self._load())
            sessions = {k: v for k, v in (data.get("sessions") or {}).items()
                        if now - v.get("created", 0) < SESSION_DAYS * 86400}
            sessions[_hash_token(token)] = {"created": now, "last": now, "device": device[:120], "ip": ip}
            data["sessions"] = sessions
            self._save(data)
        return token

    def check_session(self, token: str | None) -> bool:
        if not token:
            return False
        key = _hash_token(token)
        with self._lock:
            data = self._load()
            rec = (data.get("sessions") or {}).get(key)
            if not rec:
                return False
            now = time.time()
            if now - rec.get("created", 0) > SESSION_DAYS * 86400:
                return False
            if now - rec.get("last", 0) > 3600:      # note use at most hourly, to keep writes rare
                data = dict(data)
                data["sessions"] = dict(data["sessions"])
                data["sessions"][key] = {**rec, "last": now}
                self._save(data)
        return True

    def session_alive(self, key: str) -> bool:
        """Whether a session, given by its stored hash, still exists (not signed out, not expired)."""
        with self._lock:
            rec = (self._load().get("sessions") or {}).get(key)
        return bool(rec) and time.time() - rec.get("created", 0) <= SESSION_DAYS * 86400

    def end_session(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            data = dict(self._load())
            sessions = dict(data.get("sessions") or {})
            if sessions.pop(_hash_token(token), None) is not None:
                data["sessions"] = sessions
                self._save(data)

    def revoke_all(self) -> int:
        with self._lock:
            data = dict(self._load())
            n = len(data.get("sessions") or {})
            data["sessions"] = {}
            self._save(data)
        return n

    def session_count(self) -> int:
        now = time.time()
        with self._lock:
            return sum(1 for v in (self._load().get("sessions") or {}).values()
                       if now - v.get("created", 0) < SESSION_DAYS * 86400)

    # ---------------------------------------------------------------- remote access choice
    def saved_remote(self) -> bool | None:
        with self._lock:
            v = self._load().get("remote_access")
        return None if v is None else bool(v)

    def set_remote(self, on: bool) -> None:
        with self._lock:
            data = dict(self._load())
            data["remote_access"] = bool(on)
            self._save(data)

    # ---------------------------------------------------------------- failed sign-ins
    def too_many_fails(self, ip: str) -> bool:
        now = time.time()
        recent = [t for t in self.fails.get(ip, []) if now - t < FAIL_WINDOW_S]
        self.fails[ip] = recent
        return len(recent) >= FAIL_LIMIT

    def note_fail(self, ip: str) -> None:
        self.fails.setdefault(ip, []).append(time.time())

    def clear_fails(self, ip: str) -> None:
        self.fails.pop(ip, None)


STORE = AuthStore()


# ---------------------------------------------------------------- who is asking
def _headers(scope) -> dict[bytes, bytes]:
    return {k.lower(): v for k, v in scope.get("headers") or []}


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host in ("localhost", "testclient"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def is_local(scope) -> bool:
    """A request from this computer's own browser: loopback address, a localhost Host header, and no proxy headers."""
    client = (scope.get("client") or ("", 0))[0]
    if not _is_loopback(client):
        return False
    h = _headers(scope)
    if any(name in h for name in PROXY_HEADERS):
        return False                       # came in through a proxy, e.g. `tailscale serve`
    host = h.get(b"host", b"").decode("latin-1").strip().lower()
    hostname = host.rsplit(":", 1)[0] if not host.startswith("[") else host.split("]")[0] + "]"
    if hostname in LOCAL_HOSTS:
        return True
    return client == "testclient" and hostname == "testserver"


def client_ip(scope) -> str:
    """The caller's address. A forwarded-for header is trusted only from a proxy on this computer."""
    direct = (scope.get("client") or ("?", 0))[0]
    if _is_loopback(direct):
        fwd = _headers(scope).get(b"x-forwarded-for", b"").decode("latin-1").split(",")[0].strip()
        if fwd:
            return fwd
    return direct


def is_https(scope) -> bool:
    return scope.get("scheme") in ("https", "wss") or _headers(scope).get(b"x-forwarded-proto", b"") == b"https"


def session_token(scope) -> str | None:
    raw = _headers(scope).get(b"cookie", b"").decode("latin-1")
    for part in raw.split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE:
            return v or None
    return None


def is_signed_in(scope) -> bool:
    return STORE.check_session(session_token(scope))


def allowed(scope) -> bool:
    return is_local(scope) or is_signed_in(scope)


def from_other_site(scope) -> bool:
    """Is another website open in the browser asking for a change, or for the live connection? This computer needs no
    sign-in, so without this check any page could do it. Programs send no Origin and pass; so do webhooks (own token)."""
    if is_hook_call(scope) or (scope["type"] == "http" and scope.get("method") in ("GET", "HEAD", "OPTIONS")):
        return False
    headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
    origin = headers.get("origin")
    if not origin:
        return False
    try:
        o, here = urlparse(origin), urlparse("//" + headers.get("host", ""))
        if o.netloc and o.netloc == here.netloc:
            return False
        mine = ("127.0.0.1", "localhost", "::1")        # two names for this computer, but another port is another site
        return not (o.hostname in mine and here.hostname in mine and (o.port or 80) == (here.port or 80))
    except ValueError:
        return True


# ---------------------------------------------------------------- the gate in front of every route
class AuthMiddleware:
    """Lets this computer through, and requires a signed-in session from anywhere else. Refuses other websites."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        if from_other_site(scope):
            if scope["type"] == "websocket":
                await receive()
                return await send({"type": "websocket.close", "code": 1008, "reason": "Another website"})
            await send({"type": "http.response.start", "status": 403, "headers": [(b"content-type", b"application/json")]})
            return await send({"type": "http.response.body",
                               "body": b'{"detail": "Refused: this request came from another website."}'})
        path = scope.get("path", "/")
        if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES) or is_hook_call(scope) or allowed(scope):
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            msg = await receive()
            if msg.get("type") == "websocket.connect":
                await send({"type": "websocket.close", "code": 1008, "reason": "Sign in first"})
            return
        if path.startswith("/api/"):
            body = json.dumps({"detail": "Sign in first." if STORE.has_password()
                               else "Set a password on the PC running Workforce (Settings page) first."}).encode()
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]})
            await send({"type": "http.response.body", "body": body})
            return
        target = path + (("?" + scope["query_string"].decode("latin-1")) if scope.get("query_string") else "")
        await send({"type": "http.response.start", "status": 303,
                    "headers": [(b"location", ("/login?next=" + quote(target, safe="")).encode()),
                                (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": b""})


def safe_next(target: str | None) -> str:
    """Only send people back to a page on this site after signing in."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/"
    return target
