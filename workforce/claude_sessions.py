"""A Claude Code engineer's session, so that a task cut off by a restart or a pause carries on (claude --resume).

Claude Code saves a session in its owner's own Claude folder, where other apps list it as one of yours. So Workforce
makes up the id, records it, and removes that session as soon as nobody will carry it on. The record and the single-use
reference to carry on are kept in ~/.workforce/claude-resume, outside the workspace, which staff can write to."""
from __future__ import annotations

import json
import os
import shutil
import time
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from . import codex_agent, resume

if TYPE_CHECKING:
    from .models import Task
    from .org import Org
    from .runtime import WorkerRuntime

STORE = "claude-resume"
# With one of these in claude_code.extra_args the sessions are yours to manage: runs go as they would with resume off.
OWN_FLAGS = {"--session-id", "--resume", "-r", "--continue", "-c", "--fork-session", "--no-session-persistence"}


def own_flags(extra: list) -> bool:
    return any(str(x).split("=")[0] in OWN_FLAGS for x in extra or [])


def _identity(rt: "WorkerRuntime", t: "Task", flags: list[str], handoff: str) -> str:
    """What a run depends on. flags: the command without the prompt and the session."""
    return codex_agent._digest(rt.agent.id, t.assignee_id, t.id, t.title, t.instructions, t.done_checks, handoff,
                               rt.agent.guidance, flags, os.environ.get("CLAUDE_CONFIG_DIR"))


def identity(rt: "WorkerRuntime", t: "Task", flags: list[str]) -> str:
    return _identity(rt, t, flags, t.handoff_notes)


def _made() -> Path:
    return Path.home() / ".workforce" / STORE / "made"


def project_dir(config: str, root: str) -> Path | None:
    """The one folder Claude Code saves this workspace's sessions in: its path with everything but letters and digits
    as "-". None for a path too long for that (Claude Code then shortens it its own way): no session is saved then."""
    name = "".join(c if c.isascii() and c.isalnum() else "-" * (2 if ord(c) > 0xFFFF else 1)     # it counts in UTF-16
                   for c in unicodedata.normalize("NFC", root))
    return Path(config, "projects", name) if len(name) <= 200 else None


def _load(session: str) -> dict | None:
    """The record of a session Workforce made. None unless it's whole and its folder is the one its workspace has."""
    try:
        if str(UUID(session)) != session:
            return None
        d = json.loads((_made() / f"{session}.json").read_text(encoding="utf-8"))
        if (isinstance(d, dict) and type(d.get("ts")) in (int, float)
                and all(isinstance(d.get(k), str) and d[k] for k in ("root", "task", "config", "project"))
                and str(project_dir(d["config"], d["root"])) == d["project"]):
            return d
    except (OSError, ValueError):
        pass
    return None


def _records() -> list[tuple[str, dict]]:
    return [(p.stem, d) for p in _made().glob("*.json") if (d := _load(p.stem))]


def record(rt: "WorkerRuntime", t: "Task", config: str, session: str | None = None) -> str | None:
    """Write down a session before Claude Code makes it. None when that can't be done: then it mustn't be saved."""
    session = session or str(uuid4())
    root = str(rt.org.root.resolve())
    project = project_dir(config, root)
    if not project:
        return None
    try:
        _made().mkdir(parents=True, exist_ok=True, mode=0o700)
        (_made() / f"{session}.json").write_text(json.dumps(
            {"ts": time.time(), "root": root, "task": t.id, "config": config, "project": str(project)}), encoding="utf-8")
    except OSError:
        return None
    return session


def forget(session: str) -> bool:
    """Remove a session Workforce made: its transcript and folder in its workspace's project folder, then the record.
    Nothing elsewhere is deleted. What can't be removed now (still open) keeps its record and is tried again at the next
    start. True when the session isn't where it should be but is somewhere else, which is left alone."""
    d = _load(session)
    if not d:
        return False
    project, config = Path(d["project"]), Path(d["config"])
    transcript, folder = project / f"{session}.jsonl", project / session
    try:
        stray = not transcript.exists() and any(config.glob(f"projects/*/{session}.jsonl"))
        if folder.is_dir():
            shutil.rmtree(folder)
        transcript.unlink(missing_ok=True)
        (_made() / f"{session}.json").unlink()
    except OSError:
        return False
    try:
        (config / "session-env" / session).rmdir()      # the empty folder Claude Code makes for every session
    except OSError:
        pass
    return stray


def claim(rt: "WorkerRuntime", t: "Task", flags: list[str], enabled: bool, config: str) -> tuple[str | None, str, dict]:
    """For a new run of `t`: (the session to carry on, or None; what was said to it; what it had cost). The reference
    is used up, and any other session of this task is removed. Only a session with our record of it is carried on."""
    session = codex_agent._claim(rt, t, flags, enabled, STORE, _identity)
    root, path = str(rt.org.root.resolve()), None
    d = _load(session) if session else None
    if d and (d["root"], d["task"], d["config"]) == (root, t.id, config):
        kept = Path(d["project"], f"{session}.jsonl")
        path = kept if kept.is_file() else None
    said, spent = _read(path) if path else ("", {})
    for other, o in _records():
        if o["root"] == root and o["task"] == t.id and not (path and other == session):
            forget(other)
    return (session if path else None), said, spent


def _read(path: Path) -> tuple[str, dict]:
    """The words sent to a session (not tool results), and the running cost Claude Code saved in it. A resumed run
    reports its cost on top of that one; a run that was killed saved none."""
    said, spent = [], {}
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    d = json.loads(line)
                    if d.get("type") == "cost-state":
                        spent = d
                    elif d.get("type") == "user":
                        c = d["message"]["content"]
                        said += [c] if isinstance(c, str) else [b["text"] for b in c if b.get("type") == "text"]
                except (ValueError, KeyError, TypeError, AttributeError):
                    pass
    except OSError:
        pass
    return "\n".join(said), spent


def remember(rt: "WorkerRuntime", t: "Task", identity: str, session: str) -> bool:
    """The run is being cancelled: keep its session if that's because Workforce or the business is stopping."""
    return codex_agent._remember(rt, t, identity, session, STORE, "Claude Code")


def sweep(org: "Org") -> None:
    """At the start of a business nothing of it is running: remove every session of its own that nobody can carry on (a
    crash, a closed task, more than a day old). Another business's may be running now: it looks after its own."""
    root = str(org.root.resolve())
    for session, d in _records():
        if d["root"] != root:
            continue
        t = org.tasks.get(d["task"])
        ref = _made().parent / (codex_agent._digest(root, d["task"]) + ".json")   # as codex_agent._claim_path
        try:
            kept = json.loads(ref.read_text(encoding="utf-8"))["thread"] == session
        except (OSError, ValueError, KeyError, TypeError):
            kept = False
        if not 0 <= time.time() - d["ts"] <= resume.MAX_AGE_S or not kept or not t or not t.open:
            if kept:
                try:
                    ref.unlink(missing_ok=True)
                except OSError:
                    pass
            forget(session)
