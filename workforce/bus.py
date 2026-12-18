from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path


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
            except Exception:   # a listener never breaks the company
                pass
        if self.logfile and type_ != "log":
            try:
                from .secrets import redact
                with open(self.logfile, "a", encoding="utf-8") as f:
                    f.write(redact(json.dumps(event, default=str)) + "\n")
            except OSError:
                pass
