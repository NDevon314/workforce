"""What changed in each version, read from CHANGELOG.md, and which version the owner has already seen."""
from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

from fastapi import APIRouter, Depends

from . import __version__
from .config import ROOT

CHANGELOG = ROOT / "CHANGELOG.md"
_HEADING = re.compile(r"##\s+(\d+(?:\.\d+)+)(?:\s+-\s+(\d{4}-\d\d-\d\d))?\s*")


def entries(path: Path | None = None) -> list[dict]:
    """[{"version", "date", "items"}], newest first as written. A missing or unreadable file gives none."""
    try:
        text = (path or CHANGELOG).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return []
    out: list[dict] = []
    current = None
    for line in text.splitlines():
        if line.startswith("## "):
            m = _HEADING.fullmatch(line)
            current = {"version": m[1], "date": m[2] or "", "items": []} if m else None
            if current:
                out.append(current)
        elif current and line.startswith("- ") and line[2:].strip():
            current["items"].append(line[2:].strip())
    return out


def _seen_path() -> Path:
    return Path(os.path.expanduser("~")) / ".workforce" / "whats_new.json"


def seen_version() -> str:
    try:
        return str(json.loads(_seen_path().read_text(encoding="utf-8"))["seen"])
    except (OSError, ValueError, KeyError, TypeError):
        return ""


def mark_seen() -> bool:
    p = _seen_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps({"seen": __version__}), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        return False
    return True


def whats_new_router(companies, same_site) -> APIRouter:
    r = APIRouter()
    # Saved work from before means an update. Without any, this is a new install: nothing is new to its owner.
    # Looked at now, before the businesses start and save for the first time.
    used = any((companies._abs(m["workspace"]) / ".workforce" / "state.json").is_file() for m in companies.meta.values())
    if not used and not seen_version() and not companies.cfg.get("mock_mode"):      # the demo isn't an install
        mark_seen()

    @r.get("/api/whats-new")
    async def whats_new():
        found = await asyncio.to_thread(entries)
        return {"version": __version__, "unseen": bool(found) and seen_version() != __version__, "entries": found}

    @r.post("/api/whats-new/seen", dependencies=[Depends(same_site)])
    async def seen():
        return {"ok": mark_seen()}

    return r
