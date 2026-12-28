"""The everyday choices on the Settings page. Each is one setting of config.yaml; what the owner picks is saved in
preferences.yaml next to it and wins over it, so nobody has to edit a file. A few are kept elsewhere (OWN)."""
from __future__ import annotations

import re
from pathlib import Path

import yaml

from . import autostart

FILE = "preferences.yaml"
ON = [(True, "On"), (False, "Off")]
TIME = "time"                                    # any time of day, "HH:MM"
CLOCK = re.compile(r"([01]\d|2[0-3]):[0-5]\d")

# (group, [(setting, label, help, options, counts only after a restart)]). The page draws them in this order.
GROUPS = [
    ("What staff ask you", [
        ("limits.check_in_every", "How often staff bring you choices", "They research first, then bring you options to pick from.",
         [(6, "Often"), (12, "Normal"), (30, "Less often"), (0, "Never")], False),
        ("limits.plan_approval", "Plans you approve before work starts", "",
         [("always", "All plans"), ("big", "Only big ones"), ("off", "None")], False),
        ("limits.roadmap_approval", "Approve the roadmap and changes to it", "", ON, False),
    ]),
    ("Staff", [
        ("web.enabled", "Staff may search and read the web", "", ON, True),
        ("hiring.personal_names", "New staff get a person's name", "Off: they're called by their job.", ON, False),
        ("codex.resume_agents", "GPT engineers carry on after a restart", "Off: they start the task they were on again.", ON, False),
    ]),
    ("Your phone", [
        ("push.quiet", "Quiet at night", "No phone notifications in these hours. After, one says how many cards wait.", ON, False),
        ("push.quiet_from", "Quiet from", "This computer's time.", TIME, False),
        ("push.quiet_to", "Quiet until", "This computer's time.", TIME, False),
    ]),
    ("Backups", [
        ("backup.every", "How often to back up", "Choose the folder and turn backups on under Backups.",
         [("day", "Each day"), ("week", "Each week")], False),
        ("backup.keep", "Backups to keep", "For each business. Older ones go at the next backup.",
         [(3, "3"), (7, "7"), (14, "14"), (30, "30")], False),
    ]),
    ("This computer", [
        ("autostart", "Start Workforce when this computer starts", "It opens when you sign in.", ON, False),
        ("keep_awake", "Keep this computer awake while Workforce runs", "The screen can still turn off.", ON, True),
        ("ollama.stop_on_quit", "Close Ollama when Workforce closes", "", ON, False),
        ("comfyui.stop_on_quit", "Close ComfyUI when Workforce closes", "", ON, False),
    ]),
]
ITEMS = {item[0]: item for _, items in GROUPS for item in items}


def _backup(name: str) -> tuple:
    """(read, write, is it offered) for one of backup.yaml's settings. The demo would write the real one, so not there."""
    def read(cfg):
        from .backup import read_settings           # here: config.py imports this file, and backup.py is most of the app
        return read_settings(cfg)[name]

    def write(cfg, value):
        from .backup import write_setting
        write_setting(cfg, name, value)

    return read, write, lambda cfg: not cfg.get("mock_mode")


# Not kept in preferences.yaml: what each one reads, writes, and whether it can work here.
OWN = {"autostart": (autostart.is_on, autostart.turn, autostart.works), "backup.every": _backup("every"),
       "backup.keep": _backup("keep")}


def get(cfg: dict, key: str):
    for part in key.split("."):
        cfg = cfg.get(part) if isinstance(cfg, dict) else None
    if type(cfg) is int and key in ITEMS and ITEMS[key][3] == TIME:
        return f"{cfg // 60:02d}:{cfg % 60:02d}"                                 # YAML reads a bare 22:00 as 1320
    return "off" if cfg is False and key == "limits.plan_approval" else cfg      # YAML reads a bare off as false


def put(cfg: dict, key: str, value) -> None:
    *path, last = key.split(".")
    for part in path:
        cfg = cfg.setdefault(part, {})
    cfg[last] = value


def allowed(key: str, value) -> bool:
    """One of the offered values. 1 and True are equal in Python, but not the same choice."""
    if key not in ITEMS:
        return False
    if ITEMS[key][3] == TIME:
        return isinstance(value, str) and bool(CLOCK.fullmatch(value))
    return any(type(value) is type(v) and value == v for v, _ in ITEMS[key][3])


def _path(cfg: dict) -> Path:
    from .config import ROOT
    p = cfg.get("config_path")
    return (Path(p).parent if p else ROOT) / FILE


def read(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return {k: v for k, v in data.items() if k not in OWN and allowed(k, v)} if isinstance(data, dict) else {}


def apply(cfg: dict, path: Path) -> None:
    for key, value in read(path).items():
        put(cfg, key, value)


def over(config_path: Path, typed: dict) -> list[str]:
    """The choices that keep config.yaml's own value from being used: the page says so when that file is saved."""
    return [ITEMS[k][1] for k, v in read(config_path.parent / FILE).items() if get(typed, k) not in (None, v)]


def view(cfg: dict) -> dict:
    later = cfg.get("_preferences_later") or {}
    groups = []
    for title, items in GROUPS:
        rows = []
        for key, label, more, options, restart in items:
            own = OWN.get(key)
            if own and not own[2](cfg):
                continue
            value = own[0](cfg) if own else later.get(key, get(cfg, key))
            kind = "switch" if options is ON else "time" if options == TIME else "choice"
            row = {"key": key, "label": label, "help": more, "kind": kind, "value": value, "restart": restart,
                   "waiting": key in later}
            if kind == "choice":
                said_in = "Now" if own else "Set in config.yaml"
                offered = options if allowed(key, value) else [*options, (value, f"{said_in} ({value})")]
                row["options"] = [{"value": v, "label": said} for v, said in offered]
            elif kind == "switch":
                row["value"] = bool(value)
            elif not allowed(key, value):               # a time nobody can read: what's used instead
                from .config import DEFAULTS
                row["value"] = get(DEFAULTS, key)
            rows.append(row)
        if rows:
            groups.append({"title": title, "items": rows})
    return {"groups": groups}


def save(cfgs: list[dict], key: str, value) -> None:
    """Remember a choice, and use it at once in every business, or after a restart when it can't change while running."""
    if not allowed(key, value) or key in OWN and not OWN[key][2](cfgs[0]):
        raise ValueError("That isn't one of the choices.")
    if key in OWN:
        OWN[key][1](cfgs[0], value)
        return
    path = _path(cfgs[0])
    if not cfgs[0].get("mock_mode"):              # the demo saves nothing. The file first: if that fails, nothing changed
        tmp = path.with_suffix(".tmp")
        tmp.write_text("# Saved from the Settings page. Overrides config.yaml.\n" + yaml.safe_dump({**read(path), key: value}),
                       encoding="utf-8")
        tmp.replace(path)
    for cfg in cfgs:
        if not ITEMS[key][4]:
            put(cfg, key, value)
            continue
        later = cfg.setdefault("_preferences_later", {})
        if get(cfg, key) == value:
            later.pop(key, None)
        else:
            later[key] = value
