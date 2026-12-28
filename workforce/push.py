"""Phone notifications that arrive even when Workforce isn't open on the phone (Web Push).

- Optional: it works only when the `pywebpush` package is installed (`pip install -e .[push]`). Without it nothing
  breaks: the dashboard still shows notifications itself while its tab or the installed app is open (static/notify.js).
- The VAPID key pair (it proves the pushes come from this Workforce) is made once and kept in ~/.workforce/, readable
  only by you. It is never written to the repo or to a log.
- Each phone or browser that turns on "Notify me" is saved in ~/.workforce/push_devices.json. A device signed in from
  another machine stops getting pushes when it signs out (or "Sign out all devices" is used).
- Pushes go out for a new question to the boss, a briefing (boss_brief.py), an unread answer in Messages (chat.py),
  and for alerts (budget reached, a stalled directive, and so on).
  Alerts are spaced out so a noisy afternoon doesn't buzz the phone every minute; budget alerts always go out.
- In the owner's quiet hours nothing is pushed. When they end, one notification says how many cards wait.
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from . import auth, errorlog
from .secrets import redact

DEFAULT_CONTACT = "mailto:noreply@example.com"   # VAPID "sub"; set push.contact in config.yaml to use your own
ALERT_GAP_S = 120          # at most one alert push per business in this many seconds (budget alerts always go)
QUESTION_TTL_S = 24 * 3600 # a phone that's offline still gets the question when it comes back within a day
ALERT_TTL_S = 3600
MAX_DEVICES = 20
TICK_S = 60                # how often to look whether quiet hours have ended
CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
# The same one-tap options the dashboard shows: "A) ...", "B: ...", "1. ..." lines (two or more).
OPTION = re.compile(r"^\s*(?:[-*•]\s*)?(?:\*\*)?(?:option\s+)?([A-H]|[1-9])(?:\*\*)?\s*[).:—–-]\s*(?:\*\*)?\s*(.{2,})$",
                    re.I)
DEVICE_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
INSTALL_HINT = "Install the push extra on the PC (pip install -e .[push]) and restart Workforce."


def available() -> bool:
    """Whether real push can be sent (the optional pywebpush package is installed)."""
    return importlib.util.find_spec("pywebpush") is not None


def push_dir() -> Path:
    return Path(os.path.expanduser("~")) / ".workforce"


def vapid_path() -> Path:
    return push_dir() / "push_vapid.pem"


def devices_path() -> Path:
    return push_dir() / "push_devices.json"


def _write_private(p: Path, data: bytes) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p.parent, 0o700)
    except OSError:
        pass
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


_key_lock = threading.Lock()


def vapid_public_key() -> str:
    """The public half of this Workforce's VAPID key (base64url, what the browser's pushManager.subscribe needs).
    Makes the key pair on first use, in ~/.workforce/push_vapid.pem."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    with _key_lock:
        p, key = vapid_path(), None
        if p.exists():
            try:
                key = serialization.load_pem_private_key(p.read_bytes(), password=None)
            except (ValueError, TypeError, OSError):
                key = None
            if not (isinstance(key, ec.EllipticCurvePrivateKey) and key.curve.name == "secp256r1"):
                key = None
        if key is None:
            key = ec.generate_private_key(ec.SECP256R1())
            _write_private(p, key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                serialization.NoEncryption()))
        raw = key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def quick_answers(text: str, own: bool = False) -> list[tuple[str, str]]:
    """(answer to send, button label) for each choice, as the dashboard's one-tap replies do. The choices come from
    decisions.py; a question with several decisions has none, because one tap would answer one and close them all.
    own: Workforce wrote the question's options."""
    from . import decisions
    opts = decisions.choices(text, own)
    if not opts and not decisions.is_multi(text, own):      # a plain numbered list: "1. Ship it"
        for line in str(text or "").splitlines():
            m = OPTION.match(line)
            if m and m.group(1).isdigit() and not any(k == m.group(1) for k, _ in opts):
                opts.append((m.group(1), m.group(2).replace("**", "").strip()))
    if len(opts) < 2:
        return []
    return [(f"{k}: {label}", f"{k} · {label[:34] + '…' if len(label) > 36 else label}") for k, label in opts]


def quiet_now(cfg: dict, now: float) -> bool:
    """Whether `now` is in the owner's quiet hours (this computer's local time; they may run over midnight)."""
    p = cfg.get("push") or {}
    if p.get("quiet") is not True:
        return False

    def minutes(value, fallback: int) -> int:
        if type(value) is int and 0 <= value < 24 * 60:      # YAML reads a bare 22:00 as 1320
            return value
        m = CLOCK.fullmatch(str(value))
        return int(m[1]) * 60 + int(m[2]) if m else fallback

    start, end = minutes(p.get("quiet_from"), 22 * 60), minutes(p.get("quiet_to"), 8 * 60)
    t = time.localtime(now)
    at = t.tm_hour * 60 + t.tm_min
    return start <= at < end if start <= end else at >= start or at < end


# ---------------------------------------------------------------- saved devices
class PushStore:
    """push_devices.json: one entry per phone or browser, keyed by a random id the device keeps."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cache: tuple[Path, float | None, dict] | None = None

    def _load(self) -> dict:
        p = devices_path()
        try:
            mtime = p.stat().st_mtime
        except OSError:
            return {}
        if self._cache and self._cache[0] == p and self._cache[1] == mtime:
            return self._cache[2]
        try:
            data = json.loads(p.read_text(encoding="utf-8")).get("devices") or {}
        except (OSError, ValueError, AttributeError):
            data = {}
        data = data if isinstance(data, dict) else {}
        self._cache = (p, mtime, data)
        return data

    def _save(self, devices: dict) -> None:
        p = devices_path()
        _write_private(p, json.dumps({"version": 1, "devices": devices}, indent=1).encode("utf-8"))
        try:
            self._cache = (p, p.stat().st_mtime, devices)
        except OSError:
            self._cache = None

    def devices(self) -> dict:
        with self._lock:
            return dict(self._load())

    def count(self) -> int:
        return len(self.devices())

    def add(self, device_id: str, subscription: dict, label: str = "", session: str = "local") -> None:
        with self._lock:
            devs = {k: v for k, v in self._load().items()
                    if k != device_id and v.get("subscription", {}).get("endpoint") != subscription["endpoint"]}
            devs[device_id] = {"subscription": subscription, "label": label[:80], "session": session,
                               "added": time.time(), "last_ok": None, "last_error": None}
            if len(devs) > MAX_DEVICES:   # drop the oldest
                for k in sorted(devs, key=lambda k: devs[k].get("added", 0))[:len(devs) - MAX_DEVICES]:
                    devs.pop(k)
            self._save(devs)

    def remove(self, device_id: str = "", endpoint: str = "") -> bool:
        with self._lock:
            devs = dict(self._load())
            gone = [k for k, v in devs.items()
                    if (device_id and k == device_id) or (endpoint and v.get("subscription", {}).get("endpoint") == endpoint)]
            for k in gone:
                devs.pop(k)
            if gone:
                self._save(devs)
            return bool(gone)

    def mark(self, device_id: str, ok: bool, error: str | None = None) -> None:
        with self._lock:
            devs = dict(self._load())
            if device_id not in devs:
                return
            rec = dict(devs[device_id])
            if ok:
                if rec.get("last_ok") and not rec.get("last_error") and time.time() - rec["last_ok"] < 3600:
                    return   # keep writes rare
                rec.update(last_ok=time.time(), last_error=None)
            else:
                rec["last_error"] = error
            devs[device_id] = rec
            self._save(devs)


def send_webpush(subscription: dict, data: str, key_file: str, claims: dict, ttl: int, urgency: str) -> None:
    """Send one push with pywebpush. Raises on failure (the response, if any, is on the exception)."""
    from pywebpush import webpush
    webpush(subscription_info=subscription, data=data, vapid_private_key=key_file, vapid_claims=dict(claims),
            ttl=ttl, headers={"Urgency": urgency}, timeout=10)


def _status_of(e: Exception) -> int | None:
    return getattr(getattr(e, "response", None), "status_code", None)


def _clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[:n - 1] + "…"


# ---------------------------------------------------------------- what gets pushed
def question_payload(org, q: dict) -> dict:
    from .decisions import by_workforce
    text = redact(str(q.get("text") or ""))
    company = org.company_name or "Workforce"
    # Approval gates: fixed buttons, never parsed from text an agent's arguments could shape.
    answers = [("A: Approve", "Approve"), ("B: Deny", "Deny")] if q.get("gated_tool") else quick_answers(text, by_workforce(q))[:2]
    plain = re.sub(r"(?m)^\s*#+\s*", "", text).replace("**", "")
    return {"title": _clip(f"{org.name_of(q.get('from_id'))} asks · {company}", 80),
            "body": _clip(plain, 240),
            "tag": f"wf-q-{org.company_id}-{q.get('id')}",
            "data": {"kind": "question", "company": org.company_id or None, "qid": q.get("id"),
                     "answers": [a for a, _ in answers]},
            "actions": [{"action": f"a{i}", "title": label} for i, (_, label) in enumerate(answers)]}


def alert_payload(org, text: str, budget: bool) -> dict:
    company = org.company_name or "Workforce"
    return {"title": f"{company}: {'budget' if budget else 'alert'}", "body": _clip(redact(text), 240),
            "tag": f"wf-alert-{org.company_id}", "data": {"kind": "alert", "company": org.company_id or None}}


def briefing_payload(org, text: str) -> dict:
    return {"title": f"{org.company_name or 'Workforce'}: briefing", "body": redact(text).replace("**", "")[:400],
            "tag": f"wf-brief-{org.company_id}", "data": {"kind": "briefing", "company": org.company_id or None}}


def message_payload(org, d: dict) -> dict:
    """Someone answered the boss in Messages, and the answer isn't on anyone's screen (chat.py)."""
    return {"title": _clip(f"{d.get('name')} · {org.company_name or 'Workforce'}", 80), "body": _clip(redact(str(d.get("text") or "")), 240),
            "tag": f"wf-m-{org.company_id}-{d.get('agent_id')}",
            "data": {"kind": "message", "company": org.company_id or None, "chat": d.get("agent_id")}}


class PushHub:
    """Listens to every business's events and pushes the ones the boss should hear about to saved devices."""

    def __init__(self, cfg: dict | None = None, store: PushStore | None = None, sender=None):
        self.cfg = cfg or {}
        self.store = store or PushStore()
        self.sender = sender or send_webpush
        self.inline = False        # tests: send right away instead of on a background thread
        self._pool: ThreadPoolExecutor | None = None
        self._seen: dict[str, float] = {}
        self._last_alert: dict[str, float] = {}
        self.clock = time.time
        self.orgs = lambda: []      # the businesses whose cards are counted when quiet hours end (server.py)
        self._was_quiet = False
        self._ticker: asyncio.Task | None = None

    def start(self) -> None:
        self._ticker = asyncio.get_running_loop().create_task(self._watch())

    def stop(self) -> None:
        if self._ticker:
            self._ticker.cancel()

    async def _watch(self) -> None:
        while True:
            try:
                self.tick()
            except Exception as e:      # noqa: BLE001 - the next look still happens
                errorlog.note("phone alerts", e)
            await asyncio.sleep(TICK_S)

    def tick(self) -> None:
        """Quiet hours just ended: say once how many cards wait, if any do."""
        if quiet_now(self.cfg, self.clock()):
            self._was_quiet = True
            return
        if not self._was_quiet:
            return
        self._was_quiet = False
        from .decisions import shown_questions
        n = sum(len(shown_questions(o)) for o in self.orgs())
        if n and self.ready():
            self.send({"title": "Workforce", "body": f"{n} card waits for you." if n == 1 else f"{n} cards wait for you.",
                       "tag": "wf-quiet", "data": {"kind": "question"}}, ttl=QUESTION_TTL_S, urgency="high")

    def contact(self) -> str:
        return str((self.cfg.get("push") or {}).get("contact") or DEFAULT_CONTACT)

    def attach(self, org) -> None:
        org.bus.listeners.append(lambda type_, data: self.on_event(org, type_, data))

    def ready(self) -> bool:
        return available() and self.store.count() > 0

    def on_event(self, org, type_: str, data: dict) -> None:
        if type_ == "question":
            if data.get("to_id") != "human" or data.get("status") != "open" or data.get("thread"):
                return      # with a thread: the boss has already seen it and asked about it
            if org.halted:
                return      # a paused business keeps its questions to itself (decisions.held)
            key = f"{org.company_id}/{data.get('id')}"
            if key in self._seen:
                return
            self._seen[key] = time.time()
            if len(self._seen) > 2000:
                for k in sorted(self._seen, key=self._seen.get)[:1000]:
                    self._seen.pop(k)
            if self.ready():
                self.send(question_payload(org, data), ttl=QUESTION_TTL_S, urgency="high")
        elif type_ == "chat_unread":
            if self.ready():
                self.send(message_payload(org, data), ttl=QUESTION_TTL_S, urgency="high")
        elif type_ == "feed" and data.get("kind") == "alert":
            text = str(data.get("text") or "")
            budget = "budget" in text.lower()
            now = time.time()
            if not budget and now - self._last_alert.get(org.company_id, 0) < ALERT_GAP_S:
                return
            if self.ready():
                self._last_alert[org.company_id] = now
                self.send(alert_payload(org, text, budget), ttl=ALERT_TTL_S, urgency="normal")

        elif type_ == "request_done" and not org.halted and self.ready():
            self.send({"title": f"{org.company_name or 'Workforce'}: {data['request']}",
                       "body": data["answer"], "tag": f"wf-report-{org.company_id}-{data['id']}",
                       "data": {"kind": "report", "company": org.company_id or None, "report": data["report"]}})
        elif type_ == "feed" and data.get("kind") == "briefing" and self.ready():
            self.send(briefing_payload(org, str(data.get("text") or "")), ttl=ALERT_TTL_S, urgency="normal")

    def send(self, payload: dict, only: str | None = None, ttl: int = ALERT_TTL_S, urgency: str = "normal") -> None:
        """Push something that happened. Not in quiet hours; the test button uses deliver() and always goes."""
        if quiet_now(self.cfg, self.clock()):
            self._was_quiet = True
            return
        if self.inline:
            self.deliver(payload, only, ttl, urgency)
            return
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="push")
        self._pool.submit(self.deliver, payload, only, ttl, urgency)

    def deliver(self, payload: dict, only: str | None = None, ttl: int = ALERT_TTL_S, urgency: str = "normal") -> int:
        """Send to every saved device (or just one). Returns how many took it. Errors never leave this function and
        never print the device's address or the key."""
        if not available():
            return 0
        try:
            vapid_public_key()        # makes the key pair if it's missing
        except Exception as e:
            errorlog.note("phone alerts", e)
            return 0
        data, key_file, sent = json.dumps(payload), str(vapid_path()), 0
        for did, dev in self.store.devices().items():
            if only and did != only:
                continue
            session = dev.get("session") or "local"
            if session != "local" and not auth.STORE.session_alive(session):
                self.store.remove(device_id=did)       # that phone signed out
                continue
            try:
                self.sender(dev["subscription"], data, key_file, {"sub": self.contact()}, ttl, urgency)
            except Exception as e:
                # The type only: the message can hold the device's address.
                errorlog.warn("phone alerts", f"sending failed: {type(e).__name__}", safe=f"sending failed: {type(e).__name__}")
                status = _status_of(e)
                if status in (404, 410):
                    self.store.remove(device_id=did)   # the browser dropped this subscription
                else:
                    self.store.mark(did, ok=False, error=f"HTTP {status}" if status else type(e).__name__)
                continue
            sent += 1
            self.store.mark(did, ok=True)
        return sent


# ---------------------------------------------------------------- routes
class SubscribeIn(BaseModel):
    device_id: str
    subscription: dict
    label: str = ""


class DeviceIn(BaseModel):
    device_id: str = ""
    endpoint: str = ""


def _check_subscription(body: SubscribeIn) -> dict:
    if not DEVICE_ID.match(body.device_id or ""):
        raise HTTPException(400, "Bad device id.")
    sub = body.subscription or {}
    endpoint, keys = sub.get("endpoint"), sub.get("keys") or {}
    if not (isinstance(endpoint, str) and endpoint.startswith("https://") and len(endpoint) < 2048):
        raise HTTPException(400, "That isn't a push subscription (it needs an https endpoint).")
    if not all(isinstance(keys.get(k), str) and 0 < len(keys[k]) < 256 for k in ("p256dh", "auth")):
        raise HTTPException(400, "That push subscription is missing its keys.")
    return {"endpoint": endpoint, "keys": {"p256dh": keys["p256dh"], "auth": keys["auth"]}}


def push_router(hub: PushHub, same_site) -> APIRouter:
    r = APIRouter()
    guard = [Depends(same_site)]

    @r.get("/api/push/status")
    async def push_status(device_id: str = ""):
        ok = available()
        out = {"available": ok, "devices": hub.store.count(),
               "this_device": bool(device_id) and device_id in hub.store.devices()}
        if ok:
            out["public_key"] = await asyncio.to_thread(vapid_public_key)
        else:
            out["reason"] = "Notifications arrive only while Workforce is open in a tab or the app. " + INSTALL_HINT
        return out

    @r.post("/api/push/subscribe", dependencies=guard)
    async def push_subscribe(body: SubscribeIn, request: Request):
        if not available():
            return {"ok": False, "available": False, "reason": INSTALL_HINT}
        sub = _check_subscription(body)
        if auth.is_local(request.scope):
            session = "local"
        else:
            token = auth.session_token(request.scope)
            if not token:
                raise HTTPException(401, "Sign in first.")
            session = auth._hash_token(token)
        hub.store.add(body.device_id, sub, label=body.label, session=session)
        return {"ok": True, "devices": hub.store.count()}

    @r.post("/api/push/unsubscribe", dependencies=guard)
    async def push_unsubscribe(body: DeviceIn):
        return {"ok": True, "removed": hub.store.remove(device_id=body.device_id, endpoint=body.endpoint)}

    @r.post("/api/push/test", dependencies=guard)
    async def push_test(body: DeviceIn):
        if not available():
            return {"ok": False, "available": False, "reason": INSTALL_HINT}
        payload = {"title": "Workforce", "body": "Test notification: phone alerts work.", "tag": "wf-test",
                   "data": {"kind": "test"}}
        n = await asyncio.to_thread(hub.deliver, payload, body.device_id or None)
        return {"ok": n > 0, "sent": n}

    return r
