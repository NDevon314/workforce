"""A short plain-text report the owner can paste into a bug report: GET /api/problem-report.

It must hold nothing private, so no error's own message is in it: only the type, the place in the code, and words from
Workforce or the system (errorlog._plain_message). The messages are in the log file on this computer."""
from __future__ import annotations

import os
import platform
import time
from pathlib import Path

from fastapi import APIRouter, Depends

from . import __version__, errorlog
from .providers import codex_login

SHOWN = 30
FRAMES = 6
PROGRAMS = {"openclaw": "OpenClaw", "hermes": "Hermes"}     # an agent the owner added has their own name for it


def _frame(path: str, line: int, func: str) -> str:
    """Paths inside Workforce, or inside an installed library; nothing else says where on this computer it was."""
    p = Path(path)
    if p.is_relative_to(errorlog.PACKAGE):
        where = "workforce/" + p.relative_to(errorlog.PACKAGE).as_posix()
    elif "site-packages" in p.parts:
        where = "/".join(p.parts[p.parts.index("site-packages") + 1:])
    elif p.is_relative_to(Path(os.__file__).parent):
        where = p.name
    else:
        return "(outside Workforce)"
    return f"{where}:{line} in {func}"


def _duration(seconds: float) -> str:
    days, rest = divmod(int(seconds), 86400)
    hours, minutes = divmod(rest // 60, 60)
    return (f"{days} d " if days else "") + (f"{hours} h " if days or hours else "") + f"{minutes} min"


def _ai_programs(companies) -> list[str]:
    cfg = companies.cfg
    claude = next((o.claude_via for o in companies.active_orgs() if getattr(o, "claude_via", None)), None)
    out = ["Claude: " + {"api": "connected with an API key", "login": "connected with a subscription"}.get(claude, "not connected"),
           "ChatGPT: " + ("signed in" if codex_login.login_ready(cfg) else "not connected")]
    for kind, label in (("ollama", "Ollama"), ("comfyui", "ComfyUI")):
        hosts = [h for h in companies.compute.hosts if h.kind == kind]
        if hosts:
            out.append(f"{label}: {sum(bool(h.up) for h in hosts)} of {len(hosts)} online")
    out += [f"{label}: found" for key, label in PROGRAMS.items() if cfg.get("detected_agents", {}).get(key)]
    return out


def report(companies) -> dict:
    errors = []
    for e in errorlog.entries()[:SHOWN]:
        errors.append({"ts": e["last"], "count": e["count"], "where": e["where"], "type": e["type"],
                       "message": e["message"], "trace": [_frame(*f) for f in e["frames"][-FRAMES:]]})
    orgs = companies.active_orgs()
    staff = sum(a.alive for o in orgs for a in o.agents.values())
    lines = ["Workforce problem report",
             f"Workforce {__version__}, {platform.system()} {platform.release()} ({platform.version()}), "
             f"Python {platform.python_version()}" + (" (demo mode)" if companies.cfg.get("mock_mode") else ""),
             f"Running for {_duration(time.time() - errorlog.since)}",
             f"Businesses running: {len(orgs)}. Staff: {staff}.",
             "AI programs: " + "; ".join(_ai_programs(companies)) + ".",
             "",
             f"Latest errors ({len(errors)}):" if errors else "No errors since Workforce started."]
    for e in errors:
        times = "once" if e["count"] == 1 else f"{e['count']} times"
        lines.append(f"- {time.strftime('%Y-%m-%d %H:%M', time.localtime(e['ts']))}, {times}, {e['where']}")
        what = ": ".join(x for x in (e["type"], e["message"]) if x)
        lines.append("    " + (what or "(details are in the log file)"))
        lines += ["      at " + f for f in e["trace"]]
    return {"text": "\n".join(lines), "errors": errors, "since_ts": errorlog.since}


def problem_report_router(companies, same_site) -> APIRouter:
    r = APIRouter()

    @r.get("/api/problem-report", dependencies=[Depends(same_site)])
    async def problem_report():
        return report(companies)

    return r
