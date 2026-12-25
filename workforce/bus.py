from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

from . import errorlog


# The history on disk. Not "events.jsonl": older versions wrote that without limit, and it is left as it is.
LOG_NAME = "events-recent.jsonl"
LOG_MAX_BYTES = 50_000_000     # then it becomes events-recent.1.jsonl, replacing the one before it

# Current state that is re-sent to open dashboards. Nothing reads it back, and it would dwarf the history.
LIVE_ONLY = frozenset({"metrics", "compute", "settings", "config", "companies", "reload"})


class EventBus:
    """Fan-out of state changes to dashboard websockets, plus an append-only event log on disk."""

    def __init__(self, logfile: Path | None = None) -> None:
        self._subs: set[asyncio.Queue] = set()
        self.logfile = logfile
        self.listeners: list = []      # plain callbacks fn(type, data), e.g. phone notifications (push.py)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=10000)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def emit(self, type_: str, data: dict) -> None:
        event = {"type": type_, "ts": time.time(), "data": data}
        for q in list(self._subs):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass  # slow client; it resyncs from a snapshot on reconnect
        for fn in list(self.listeners):
            try:
                fn(type_, data)
            except Exception as e:   # a listener never breaks the company
                errorlog.note("event listener", e)
        if self.logfile and type_ != "log" and type_ not in LIVE_ONLY:
            try:
                from .secrets import redact
                self._rotate()
                with open(self.logfile, "a", encoding="utf-8") as f:
                    f.write(redact(json.dumps(event, default=str)) + "\n")
            except OSError:
                pass

    def _rotate(self) -> None:
        log = Path(self.logfile)
        try:
            if log.stat().st_size >= LOG_MAX_BYTES:
                os.replace(log, log.with_name(f"{log.stem}.1{log.suffix}"))
        except OSError:    # no log yet, or something holds it open: keep appending, try again next time
            pass
