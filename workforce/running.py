"""running.json in the workspaces folder: there while Workforce runs, removed when it's closed on purpose.

A crash, a kill or a power cut leaves it behind, so a program that watches Workforce can tell "it crashed" (its port
doesn't answer and running.json exists) from "the user closed it". Nothing here may stop Workforce starting or closing."""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path


def _read(file: Path) -> dict:
    try:
        d = json.loads(file.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


async def _answers(port) -> bool:
    try:
        async with asyncio.timeout(1):
            _, w = await asyncio.open_connection("127.0.0.1", port)
        w.close()
        return True
    except (OSError, OverflowError, TypeError):   # OSError includes the timeout
        return False


async def keep(file: Path, port: int, server) -> None:
    """Write it once the server has its port (a second Workforce that can't get one never does), unless it belongs to
    another Workforce that is still running on another port. Remove it as soon as the server is told to stop."""
    while not server.started:
        await asyncio.sleep(0.1)
    old = _read(file).get("port")
    if old and old != port and await _answers(old):
        return
    try:
        tmp = file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "port": port, "started": time.time()}), encoding="utf-8")
        os.replace(tmp, file)
    except OSError as e:
        print(f"Couldn't write {file}: {e}")
        return
    while not server.should_exit:   # don't wait for the lifespan: a slow request or a second Ctrl+C can hold it up
        await asyncio.sleep(0.5)
    remove(file)


def remove(file: Path) -> None:
    if _read(file).get("pid") == os.getpid():
        try:
            file.unlink(missing_ok=True)
        except OSError as e:
            print(f"Couldn't remove {file}: {e}")
