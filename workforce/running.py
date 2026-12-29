"""running.json in the workspaces folder: there while Workforce runs, removed when it's closed on purpose.

A crash, a kill or a power cut leaves it behind, so a program that watches Workforce can tell "it crashed" (its port
doesn't answer and running.json exists) from "the user closed it". Nothing here may stop Workforce starting or closing,
except another Workforce already open on the same folder (only_copy).

opened.json beside it says which system and computer has the folder open, for one that two systems share (left_open).
It is the one other thing that stops a start."""
from __future__ import annotations

import asyncio
import errno
import json
import os
import platform
import time
import webbrowser
from pathlib import Path

import httpx


RECORD = "opened.json"
ANYWAY = "--open-anyway"


class NotClosed(SystemExit):
    """Another system or computer may still hold changes to the files. why: the words, without how to go on."""

    def __init__(self, why: str):
        super().__init__(f"{why} To continue anyway, start Workforce with {ANYWAY}.")
        self.why = why


def system() -> str:
    """Windows, Linux or macOS. Asked here only, so a test can be another system."""
    name = platform.system()
    return "macOS" if name == "Darwin" else name or os.name


def computer() -> str:
    return platform.node()


def left_open(base: Path) -> str:
    """Why not to open: the folder was opened elsewhere and never closed. After a crash or power cut on this same system
    and computer, nothing: that start is as it always was."""
    d = _read(base / RECORD)
    if d.get("open") is not True:
        return ""
    was, host = str(d.get("system") or ""), str(d.get("computer") or "")
    if was and was != system():
        return (f"Workforce wasn't closed in {was}. Start {was}, close Workforce, and shut down. Or continue anyway: "
                f"changes {was} hadn't saved may be lost.")
    if host.lower() != computer().lower():
        return (f"Workforce wasn't closed on your computer {host}. Close it there first. Or continue anyway: changes that "
                "computer hadn't saved may be lost.")
    return ""


def _store_record(base: Path, record: dict) -> None:
    tmp = base / "opened.tmp"
    tmp.write_text(json.dumps(record), encoding="utf-8")
    os.replace(tmp, base / RECORD)


def mark(base: Path, is_open: bool) -> int:
    """Carry an unacknowledged recovery across clean restarts. Only a new start can create one."""
    previous = _read(base / RECORD)
    recovery = previous.get("recovery_ms", 0)
    if type(recovery) is not int or not 0 < recovery < 10**14:
        recovery = 0
    if is_open and previous.get("open") is True:
        recovery = time.time_ns() // 1_000_000
    try:
        _store_record(base, {"system": system(), "computer": computer(), "open": is_open,
                             "ts": time.time(), "recovery_ms": recovery})
    except OSError as e:
        print(f"Couldn't write {base / RECORD}: {e}")
    return recovery


def dismiss_recovery(base: Path, stamp: int) -> None:
    record = _read(base / RECORD)
    if record.get("recovery_ms") == stamp:
        _store_record(base, {**record, "recovery_ms": 0})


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


def _lock(file: Path) -> int | None:
    """Hold this file until release() or the end of this process, however it ends: the system lets go of it, so a crash
    or a reused process id can't leave it held. Returns None while another process holds it, -1 if it can't be locked."""
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(file, os.O_RDWR | os.O_CREAT)   # not inherited by the programs Workforce starts
    except OSError:
        return -1
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, 1 << 20, os.SEEK_SET)   # past the text, which others may read
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            os.lseek(fd, 0, os.SEEK_SET)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        os.close(fd)
        return None if e.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) else -1
    try:
        os.ftruncate(fd, 0)
        os.write(fd, json.dumps({"pid": os.getpid()}).encode())
    except OSError:
        pass
    return fd


def release(fd: int) -> None:
    if fd >= 0:
        os.close(fd)


def _responds(url: str) -> bool:
    """A real reply, not just an open port: a frozen program's port still accepts connections."""
    try:
        httpx.get(f"{url}/api/auth/status", timeout=5, trust_env=False)
        return True
    except (httpx.HTTPError, httpx.InvalidURL):
        return False


def only_copy(file: Path, wait_s: float = 60, silent_s: float = 20, *, focus=None) -> int:
    """Call before loading any business: two copies on one folder would run every agent twice and overwrite each other.
    Returns what to release() once everything is saved. If another Workforce has this folder, opens that one and exits;
    one that is still saving as it closes is waited for, then this one starts."""
    lockfile = file.with_name("running.lock")
    end, silent_since, told = time.monotonic() + wait_s, None, False
    while (fd := _lock(lockfile)) is None:
        d, now = _read(file), time.monotonic()
        if d.get("pid") and d["pid"] == _read(lockfile).get("pid"):   # not one left by an earlier crash
            url = f"http://{d.get('host') or '127.0.0.1'}:{d.get('port')}"
            if _responds(url):
                if _read(file).get("pid") != d["pid"]:
                    continue  # started closing while we checked
                if focus and focus(d["pid"]):
                    raise SystemExit(0)
                print(f"Workforce is already open, so this opens it in your browser: {url}")
                try:
                    webbrowser.open(url)
                except (webbrowser.Error, OSError):
                    pass
                raise SystemExit(0)
            silent_since = silent_since or now
        else:   # still starting, or closing
            silent_since = None
        if now >= end or (silent_since and now - silent_since >= silent_s):
            raise SystemExit("Workforce is still running but not responding, so a second copy wasn't started. "
                             "Wait a minute and try again, or close it first.")
        if not told:
            told = True
            print("Workforce is still closing or starting up. Waiting for it, up to a minute...")
        time.sleep(0.5)
    return fd


async def keep(file: Path, port: int, server, host: str = "127.0.0.1") -> None:
    """Write it once the server has its port (a second Workforce that can't get one never does), unless it belongs to
    another Workforce that is still running on another port. Remove it as soon as the server is told to stop."""
    while not server.started:
        await asyncio.sleep(0.1)
    old = _read(file).get("port")
    if old and old != port and await _answers(old):
        return
    tmp = file.with_suffix(".tmp")
    for last in (False, True):
        try:
            tmp.write_text(json.dumps({"pid": os.getpid(), "port": port, "host": host, "started": time.time()}),
                           encoding="utf-8")
            os.replace(tmp, file)
            break
        except OSError as e:
            if last:
                print(f"Couldn't write {file}: {e}")
                return
        await asyncio.sleep(1)   # Windows refuses while another program is reading the old one
    while not server.should_exit:   # don't wait for the lifespan: a slow request or a second Ctrl+C can hold it up
        await asyncio.sleep(0.5)
    remove(file)


def remove(file: Path) -> None:
    if _read(file).get("pid") == os.getpid():
        try:
            file.unlink(missing_ok=True)
        except OSError as e:
            print(f"Couldn't remove {file}: {e}")
