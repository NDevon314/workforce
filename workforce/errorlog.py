"""Workforce's own error log: ~/.workforce/logs/errors.log, and the last errors kept in memory for the problem report
(problem_report.py). Nothing here ever raises: a full or locked disk only means the line is lost."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import threading
import time
import traceback
from collections import OrderedDict
from logging.handlers import RotatingFileHandler
from pathlib import Path

import httpx

from .secrets import redact

MAX_BYTES, KEEP = 1_000_000, 3
PACKAGE = Path(__file__).resolve().parent
REPEAT_S = 600          # the same error again: only counted, and the count written this often
MAX_KINDS = 200
MAX_TEXT = 8000         # of one entry in the file
STOPPING = (asyncio.CancelledError, KeyboardInterrupt, SystemExit, GeneratorExit)

_log = logging.getLogger("workforce.errors")
_log.propagate = False
_log.setLevel(logging.INFO)
_log.addHandler(logging.NullHandler())    # without a file, Python would print each entry on the console
_lock = threading.RLock()
_seen: OrderedDict = OrderedDict()
since = time.time()


def log_path() -> Path:
    return Path(os.path.expanduser("~")) / ".workforce" / "logs" / "errors.log"


class _File(RotatingFileHandler):
    def _open(self):
        os.makedirs(os.path.dirname(self.baseFilename), exist_ok=True)
        return super()._open()

    def doRollover(self):
        try:
            super().doRollover()
        except OSError:
            pass            # another program holds an old file: keep writing to this one

    def handleError(self, record):
        pass


def _close_file() -> None:
    for h in [h for h in _log.handlers if isinstance(h, _File)]:
        _log.removeHandler(h)
        h.close()


def start(cfg: dict) -> None:
    """Open the log and catch what nothing else catches. A demo (--mock) writes no file."""
    try:
        with _lock:
            path = None if cfg.get("mock_mode") else log_path()
            have = next((h for h in _log.handlers if isinstance(h, _File)), None)
            if not have or not path or have.baseFilename != os.path.abspath(path):
                _close_file()
                if path:
                    h = _File(path, maxBytes=MAX_BYTES, backupCount=KEEP, encoding="utf-8", delay=True,
                              errors="replace")
                    h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
                    _log.addHandler(h)
        _hook_uncaught()
    except Exception:       # the log is never a reason not to start
        pass


def stop() -> None:
    try:
        with _lock:
            _flush(time.time(), everything=True)
            _close_file()
    except Exception:       # never in the way of shutting down
        pass


def reset() -> None:
    """Forget everything (tests)."""
    global since
    with _lock:
        _close_file()
        _seen.clear()
        since = time.time()


# --------------------------------------------------------------------------- what gets written
def note(where: str, exc: BaseException) -> None:
    """An error that was handled, and the program goes on. `where` is a fixed phrase: it shows in the problem report."""
    try:
        if not isinstance(exc, STOPPING):
            _record(where, exc=exc)
    except Exception:       # logging never changes what the caller does next
        pass


def warn(where: str, text: str, safe: str = "", key: str | None = None) -> None:
    """A line that isn't an exception. `safe` is the part the problem report may show."""
    try:
        _record(where, text=text, safe=safe, key=key if key is not None else safe or re.sub(r"\d+", "#", text))
    except Exception:       # as above
        pass


def entries() -> list[dict]:
    """The different errors, latest first. Not cleaned: only problem_report.py shows them."""
    with _lock:
        _flush(time.time())
        # _seen already runs oldest to latest, which settles a tie: Windows' clock on Python 3.11 moves only every 16 ms.
        return sorted((dict(e) for e in reversed(_seen.values())), key=lambda e: e["last"], reverse=True)


def _plain_message(e: BaseException) -> str:
    """What the problem report may say besides the type: only words and numbers made here or by the system. Any
    error's own message can quote a task, a name or a prompt, so it stays in the log file."""
    if isinstance(e, OSError) and isinstance(e.errno, int):
        return os.strerror(e.errno)
    if isinstance(e, json.JSONDecodeError):
        return f"not valid JSON at line {e.lineno} column {e.colno}"
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code}"
    return ""


def _record(where: str, exc: BaseException | None = None, text: str = "", safe: str = "", key: str = "") -> None:
    now = time.time()
    kind, frames = "", []
    if exc is not None:
        kind = type(exc).__name__
        frames = [(f.f_code.co_filename, line, f.f_code.co_name) for f, line in traceback.walk_tb(exc.__traceback__)]
        frames = frames[-12:]
        key = str(frames[-1][:2]) if frames else ""
    with _lock:
        _flush(now)
        e = _seen.get((where, kind, key))
        if e:
            e["count"] += 1
            e["last"] = now
            _seen.move_to_end((where, kind, key))
            return
        message = safe
        if exc is not None:
            try:
                message = _plain_message(exc)[:1000]
                text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
            except Exception:       # an error that can't even be printed
                message, text = "", kind
        text = redact(text[:MAX_TEXT] if len(text) <= MAX_TEXT else "..." + text[-MAX_TEXT:])
        _seen[(where, kind, key)] = {"where": where, "type": kind, "message": message, "frames": frames, "count": 1,
                                     "first": now, "last": now, "written": 1, "written_ts": now,
                                     "head": redact(text.strip().rsplit("\n", 1)[-1][:300])}
        while len(_seen) > MAX_KINDS:
            _seen.popitem(last=False)
        _log.warning("%s: %s", where, text)


def _flush(now: float, everything: bool = False) -> None:
    for e in _seen.values():
        more = e["count"] - e["written"]
        if more and (everything or now - e["written_ts"] >= REPEAT_S):
            _log.warning("%s: %s (happened %d more times since %s)", e["where"], e["head"], more,
                         time.strftime("%H:%M", time.localtime(e["written_ts"])))
            e["written"], e["written_ts"] = e["count"], now


# --------------------------------------------------------------------------- what nothing else catches
def _hook_uncaught() -> None:
    if not getattr(sys.excepthook, "_workforce", False):
        before = sys.excepthook

        def main_thread(kind, value, tb):
            note("uncaught error", value)
            before(kind, value, tb)

        main_thread._workforce = True
        sys.excepthook = main_thread
    if not getattr(threading.excepthook, "_workforce", False):
        before_thread = threading.excepthook

        def other_thread(args):
            if args.exc_value is not None:
                note("uncaught error in a thread", args.exc_value)
            before_thread(args)

        other_thread._workforce = True
        threading.excepthook = other_thread


class _Server(logging.Handler):
    """uvicorn's warnings and errors."""

    def emit(self, record):
        try:
            exc = record.exc_info[1] if record.exc_info else None
            if exc is not None:
                if not getattr(exc, "_workforce_noted", False):     # the middleware below had it first
                    note("web server", exc)
                return
            warn("web server", record.getMessage())
        except Exception:       # a log handler never breaks the server
            pass


def watch_server() -> None:
    """Call with the server's event loop running: its background tasks and uvicorn's own log."""
    try:
        server = logging.getLogger("uvicorn")
        for h in [h for h in server.handlers if isinstance(h, _Server)]:
            server.removeHandler(h)
        server.addHandler(_Server(logging.WARNING))
        loop = asyncio.get_running_loop()
        before = loop.get_exception_handler()

        def failed(loop, context):
            exc = context.get("exception")
            if exc is not None:
                note("background task", exc)
            else:
                warn("background task", str(context.get("message") or ""))
            if before:
                before(loop, context)
            else:
                loop.default_exception_handler(context)

        loop.set_exception_handler(failed)
    except Exception:       # as above
        pass


def watch_freezes(loop, every_s: float = 1.0, limit_s: float = 5.0) -> threading.Event:
    """Everything in Workforce takes turns on one thread. When something keeps it for more than limit_s, everybody
    waits: note where it was, while it's still there. Set the event to stop watching."""
    ident, done, beat = threading.get_ident(), threading.Event(), [time.monotonic()]

    def tick():
        beat[0] = time.monotonic()

    def look():
        said, before = False, time.monotonic()
        while not done.wait(every_s):
            now = time.monotonic()
            before, slept = now, now - before > every_s + 3
            if slept:                       # the whole computer was asleep, or this thread didn't get a turn either
                beat[0] = now
            if now - beat[0] > limit_s + every_s:
                if not said:
                    said = True
                    frame = sys._current_frames().get(ident)
                    stack = traceback.extract_stack(frame)[-12:] if frame else []
                    ours = next((f for f in reversed(stack) if Path(f.filename).is_relative_to(PACKAGE)), None)
                    place = f"{Path(ours.filename).name}:{ours.lineno} in {ours.name}" if ours else ""
                    warn("freeze", f"Workforce stood still for over {limit_s:.0f} s\n{''.join(traceback.format_list(stack))}",
                         safe=f"stood still for over {limit_s:.0f} s" + (f", at {place}" if place else ""))
                continue
            said = False
            try:
                loop.call_soon_threadsafe(tick)
            except RuntimeError:        # closed
                return

    threading.Thread(target=look, name="freeze-watch", daemon=True).start()
    return done


class Middleware:
    """Records an error nothing in a route handled, then lets it go on exactly as before."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        try:
            await self.app(scope, receive, send)
        except Exception as e:
            if scope["type"] == "http":     # the route's pattern, never the address asked for: that holds ids and names
                path = getattr(scope.get("route"), "path", "")
                note(f"web request {scope.get('method', '')} {path}".rstrip(), e)
            else:
                note("live connection", e)
            try:
                e._workforce_noted = True
            except AttributeError:
                pass
            raise
