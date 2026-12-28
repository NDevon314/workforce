"""The owner's everyday choices follow the businesses, for a computer with two systems or a folder that moves.

choices.json beside the businesses holds what was chosen last, on whichever system. Each system also remembers what the
two agreed on (SEEN): a choice changed on one side only is taken over by the other. Changed on both sides, nothing is
overwritten: this system keeps its own, and the owner is told and settles it by choosing again on the Settings page.
Only choices travel: never keys, sign-ins, addresses, folders, or anything about one computer."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from . import errorlog, preferences
from .config import DEFAULTS, write_approvals, write_reach
from .tools import approval as gates

FILE = "choices.json"
FORMAT = 1
GATES, REACH = "approvals", "reach"
HERE_ONLY = "This computer"         # this group of the Settings page is about the computer itself
KEYS = [key for title, items in preferences.GROUPS if title != HERE_ONLY for key, *_ in items if key not in preferences.OWN]


def _seen(base: Path) -> Path:
    name = hashlib.sha256(str(base).lower().encode()).hexdigest()[:16]
    return Path(os.path.expanduser("~")) / ".workforce" / "choices" / f"{name}.json"


def _read(path: Path) -> dict | None:
    """The valid choices in the file; None when there's no such file, or a newer Workforce wrote it."""
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
        if d["format"] > FORMAT:
            return None
        return {k: v for k, v in d["choices"].items() if _valid(k, v)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _write(path: Path, choices: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"format": FORMAT, "choices": choices}, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _valid(key: str, value) -> bool:
    if key == GATES:
        return isinstance(value, list) and all(x in gates.CATEGORIES for x in value)
    if key == REACH:
        return isinstance(value, bool)
    return key in KEYS and preferences.allowed(key, value)


def _now(cfg: dict) -> dict:
    """What counts here. A value typed in config.yaml that the Settings page doesn't offer stays here."""
    wanted = gates.wanted(cfg)
    later = cfg.get("_preferences_later") or {}
    got = {k: later.get(k, preferences.get(cfg, k)) for k in KEYS}
    got |= {GATES: [c for c in gates.CATEGORIES if c in wanted], REACH: bool((cfg.get("reach") or {}).get("enabled"))}
    return {k: v for k, v in got.items() if _valid(k, v)}


def _take(cfg: dict, key: str, value) -> None:
    if key == GATES:
        items = [x for x in gates.wanted(cfg) if x not in gates.CATEGORIES] + list(value)     # tool names are config.yaml's
        write_approvals(cfg, items)
        cfg.setdefault("tools", {})["require_approval"] = items
    elif key == REACH:
        write_reach(cfg, value)
        cfg.setdefault("reach", {})["enabled"] = value
    else:
        preferences.save([cfg], key, value)
        preferences.put(cfg, key, value)        # before anything has started: no need to wait for a restart
        cfg.pop("_preferences_later", None)


def label(key: str) -> str:
    return {GATES: "What waits for your yes", REACH: "Extra research sources"}.get(key) or preferences.ITEMS[key][1]


def sync(cfg: dict, base: Path) -> str:
    """Before the businesses open. Returns what to tell the owner, or ''. A failure here never stops the start."""
    if cfg.get("mock_mode"):
        return ""
    try:
        file, note = base / FILE, _seen(base)
        shared = _read(file)
        if shared is None and file.exists():
            return ""               # damaged, or from a newer Workforce: left as it is
        mine, was = _now(cfg), _read(note)
        first = was is None
        was, out, agreed, differ = was or {}, dict(shared or {}), {}, []
        for key, value in mine.items():
            if key not in out or out[key] == value:
                out[key] = agreed[key] = value
            elif value == was.get(key) or first and value == _now(DEFAULTS).get(key):
                _take(cfg, key, out[key])
                agreed[key] = out[key]
            elif out[key] == was.get(key):
                out[key] = agreed[key] = value
            else:
                differ.append(key)
                if key in was:
                    agreed[key] = was[key]
                if key == GATES:            # until it's settled, whatever either side wants to be asked about is asked
                    both = [c for c in gates.CATEGORIES if c in value or c in out[key]]
                    cfg["tools"]["require_approval"] = [x for x in gates.wanted(cfg) if x not in gates.CATEGORIES] + both
        if out != shared:
            _write(file, out)
        _write(note, agreed)
        if not differ:
            return ""
        return ("These choices differ from the ones you made on your other system: " + ", ".join(map(label, differ))
                + ". This system keeps its own for now. Choose again in Settings, and it counts on both.")
    except Exception as e:  # noqa: BLE001 - choices must never keep the businesses closed
        errorlog.note("bringing over your choices", e)
        return ""


def chosen(cfg: dict, base: Path, key: str) -> None:
    """The owner just chose this here: it counts on every system."""
    if cfg.get("mock_mode") or key not in (*KEYS, GATES, REACH):
        return
    try:
        value, file, note = _now(cfg).get(key), base / FILE, _seen(base)
        shared = _read(file)
        if value is None or shared is None and file.exists():
            return          # it can't be shared now, so nothing was agreed on: the next sync must see it as changed here
        _write(file, {**(shared or {}), key: value})
        _write(note, {**(_read(note) or {}), key: value})
    except Exception as e:  # noqa: BLE001 - it is saved here; the other system hears at the next start
        errorlog.note("sharing your choice", e)
