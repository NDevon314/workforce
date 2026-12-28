"""Start Workforce when this computer starts. The computer is the only record: the switch shows whether our start-up file
is there, and off removes that one file. It runs for whoever signs in and needs no admin rights."""
from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from .config import ROOT

PLATFORM = sys.platform
LABEL = "com.workforce.autostart"


def _file() -> Path:
    """Where this system looks for things to open at sign-in."""
    home = Path(os.path.expanduser("~"))
    if PLATFORM == "win32":
        roaming = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
        return roaming / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "Workforce.lnk"
    if PLATFORM == "darwin":
        return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    return Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "autostart" / "workforce.desktop"


def _launcher() -> Path:
    """What double-clicking runs: it updates, installs when needed, then opens Workforce."""
    return ROOT / "scripts" / "launch.ps1" if PLATFORM == "win32" else ROOT / "Start Workforce.command"


def works(cfg: dict) -> bool:
    return not cfg.get("mock_mode") and PLATFORM.startswith(("win32", "darwin", "linux")) and _launcher().is_file()


def is_on(cfg: dict) -> bool:
    return _file().is_file()


def _quoted(path: Path) -> str:
    """One argument of a .desktop Exec line, with that format's two rounds of escaping."""
    text = str(path)
    for special in '\\"`$':             # the backslash first, or it would escape the others' too
        text = text.replace(special, "\\" + special)
    return '"' + text.replace("\\", "\\\\").replace("%", "%%") + '"'


def turn(cfg: dict, on: bool) -> None:
    target = _file()
    if not on:
        target.unlink(missing_ok=True)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    if PLATFORM == "win32":        # the desktop shortcut's own script, so both start it the same way: no console window
        try:
            done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                                   str(ROOT / "scripts" / "make_shortcut.ps1"), "-Folder", str(target.parent)],
                                  capture_output=True, timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as e:
            raise OSError("Making the shortcut took too long.") from e
        if done.returncode or not target.is_file():
            raise OSError("The shortcut couldn't be made.")
    elif PLATFORM == "darwin":
        logs = Path(os.path.expanduser("~")) / ".workforce" / "logs"
        logs.mkdir(parents=True, exist_ok=True)          # launchd makes the log file, not its folder
        log = str(logs / "autostart.log")
        target.write_bytes(plistlib.dumps({"Label": LABEL, "ProgramArguments": ["/bin/bash", str(_launcher())],
                                           "WorkingDirectory": str(ROOT), "RunAtLoad": True,
                                           "StandardOutPath": log, "StandardErrorPath": log}))
    else:
        target.write_text(f"[Desktop Entry]\nType=Application\nName=Workforce\nExec=/bin/bash {_quoted(_launcher())}\n"
                          "Terminal=false\n", encoding="utf-8")
