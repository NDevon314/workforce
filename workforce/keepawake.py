"""Keep the computer from going to sleep while Workforce runs (the screen may still turn off).

Windows: SetThreadExecutionState from a thread that lives as long as Workforce.
macOS: `caffeinate -i -w <our pid>`. Linux: `systemd-inhibit` when available.
Turn off with `keep_awake: false` in config.yaml."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading

from . import errorlog

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

_started = False


def _windows_hold(stop: threading.Event) -> None:
    import ctypes
    k32 = ctypes.windll.kernel32
    k32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    try:
        stop.wait()
    finally:
        k32.SetThreadExecutionState(ES_CONTINUOUS)


def start(cfg: dict) -> str:
    """Start holding the computer awake. Returns a short note for the console ('' when off)."""
    global _started
    if _started or not cfg.get("keep_awake", True) or cfg.get("mock_mode"):
        return ""
    _started = True
    try:
        if os.name == "nt":
            threading.Thread(target=_windows_hold, args=(threading.Event(),), name="keep-awake", daemon=True).start()
            return "Keeping this computer awake while Workforce runs (the screen can still turn off)."
        if sys.platform == "darwin" and shutil.which("caffeinate"):
            subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return "Keeping this Mac awake while Workforce runs."
        if shutil.which("systemd-inhibit"):
            subprocess.Popen(["systemd-inhibit", "--what=sleep", "--who=Workforce", "--why=Agents are working",
                              "tail", f"--pid={os.getpid()}", "-f", "/dev/null"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return "Keeping this computer awake while Workforce runs."
    except Exception as e:   # never stop Workforce from starting over this
        errorlog.note("keeping the computer awake", e)
        return f"Couldn't keep the computer awake: {e}"
    return ""
