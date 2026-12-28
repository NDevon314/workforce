"""A worker's conversation, kept during work and when staff are stopped (a quit, a restart, a paused business), so they carry on where
they stopped instead of starting the task over. Workforce's own tool loop only: Claude Code and Codex keep their own
sessions (claude_sessions.py, codex_agent.py), and a CLI run starts fresh. Kept in <workspace>/.workforce/resume/<task id>.json until the task is started again."""
from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .secrets import redact

if TYPE_CHECKING:
    from .models import Agent, Task
    from .org import Org

MAX_AGE_S = 24 * 3600
MAX_BYTES = 8_000_000
CARRY_ON = ("Workforce was restarted. You're carrying on where you stopped. If your last step isn't shown above, it may "
            "have partly run: check before repeating it.")
# What Org._recover adds to a task's handoff notes. A kept conversation is still good with these added, and nothing else.
RESTARTED = "The system restarted mid-task. Check the workspace for your partial work and continue."
PAUSED_MID = "The boss paused the business mid-task. Check the workspace for your partial work and continue."
ASKED_END = "The answer reaches you as a message. Don't ask it again."
_ASKED = re.compile(r"You asked .*? \(\w+\): .*?" + re.escape(ASKED_END), re.S)
# The counts of the run that a new start of the task would reset.
COUNTS = ("progress", "task_steps", "progress_step", "progress_seen", "runaway", "ctx_tokens", "ctx_pct", "ctx_alerted")


def opening(org: "Org") -> str:
    """Said after a restart: ComfyUI opens a minute or so after Workforce, and leaders asked the boss to open it."""
    from .discover import is_local_url
    cc = org.cfg.get("comfyui") or {}
    if not cc.get("enabled", True) or not cc.get("autostart", True) \
            or not any(h.kind == "comfyui" and is_local_url(h.url) for h in org.compute.hosts):
        return ""
    return ("Workforce opens ComfyUI by itself, which can take three minutes after a restart. If it doesn't answer yet, do "
            "something else first and try again then. Don't ask the boss to open it.")


def _path(org: "Org", task_id: str) -> Path:
    return org.meta / "resume" / f"{task_id}.json"


def has(org: "Org", task_id: str | None) -> bool:
    return bool(task_id) and _path(org, task_id).is_file()


def drop(org: "Org", task_id: str) -> None:
    try:
        _path(org, task_id).unlink(missing_ok=True)
    except OSError:
        pass


def sweep(org: "Org") -> None:
    """Forget the conversations of tasks that are closed or gone."""
    for p in (org.meta / "resume").glob("*"):
        t = org.tasks.get(p.stem)
        if p.suffix != ".json" or not t or not t.open:
            try:
                p.unlink()
            except OSError:
                pass


def consistent(messages: list[dict]) -> list[dict]:
    """The conversation up to the last tool call that has its result. In a step that was cut off, the calls already
    done stay, so nobody does them twice, and the ones still waiting are left out."""
    for i, m in enumerate(messages):
        if m["role"] == "assistant" and m.get("tool_calls"):
            after = messages[i + 1] if i + 1 < len(messages) else {}
            got = {r["id"] for r in after.get("results") or []} if after.get("role") == "tool" else set()
            if not {c["id"] for c in m["tool_calls"]} <= got:
                done = [c for c in m["tool_calls"] if c["id"] in got]
                return messages[:i] + ([{**m, "tool_calls": done}, {**after, "results": list(after["results"])}] if done else [])
    return list(messages)


def _snapshot(org: "Org", rt) -> dict | None:
    """Keep what `rt` (a worker's runtime) has said and done on its task, if it's in the middle of one."""
    run = getattr(rt, "run", None)
    t = org.tasks.get(getattr(rt, "_loop_task_id", None) or "")
    a = rt.agent
    if (not run or not t or not t.open or t.assignee_id != a.id or a.current_task_id != t.id
            or not rt.job or rt.job.done() or rt.job.cancelling()):      # cancelling: taken away or restarted on purpose
        return
    messages = consistent(run["messages"])
    if not any(m["role"] == "assistant" for m in messages):
        return
    data = {**run, "messages": messages, "task": t.id, "agent": a.id, "ts": time.time(),
            "instructions": t.instructions, "handoff": t.handoff_notes, "notes": rt.task_notes[:run["told"]],
            "looked": rt._looked, "failed_looks": rt._failed_looks, "recent_sigs": list(rt.recent_sigs),
            "compact": rt.compact_reason, "jobs": [j.id for j in rt.jobs.values() if j.running()],
            "counts": {k: getattr(a, k) for k in COUNTS}}
    # Completed turns are append-only. Freeze both growing lists before yielding.
    return {**data, "messages": list(messages), "worked": list(run["worked"])}


def _stage(path: Path, data: dict) -> Path:
    raw = redact(json.dumps(data, default=str)).encode()
    if len(raw) > MAX_BYTES:
        raise ValueError("too large")
    path.parent.mkdir(parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False)
    try:
        with f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        return Path(f.name)
    except OSError:
        Path(f.name).unlink(missing_ok=True)
        raise


def save(org: "Org", rt) -> None:
    data = _snapshot(org, rt)
    if not data:
        return
    path = _path(org, data["task"])
    try:
        os.replace(_stage(path, data), path)
        rt._saved_stop = True
    except (OSError, ValueError) as e:
        org.log(rt.agent, "system", f"Couldn't keep the conversation on {data['task']} ({type(e).__name__}).")


def checkpoint(org: "Org", rt) -> None:
    """Never wait on a previous write. Only the original live run may publish its staged file."""
    now = time.monotonic()
    if now < rt._next_save or (rt._saving and not rt._saving.done()):
        return
    data = _snapshot(org, rt)
    if data:
        rt._next_save = now + 60
        data["checkpoint"] = True
        rt._saving = asyncio.create_task(_publish(org, rt, rt.run, data))


async def _publish(org: "Org", rt, run, data: dict) -> None:
    path = _path(org, data["task"])
    tmp = None
    try:
        tmp = await asyncio.to_thread(_stage, path, data)
        if rt.run is run and not rt._saved_stop and not rt.job.cancelling():
            os.replace(tmp, path)
            rt._published = True
            tmp = None
    except Exception as e:
        org.log(rt.agent, "system", f"Couldn't checkpoint {data['task']} ({type(e).__name__}).")
    finally:
        if tmp:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def take(org: "Org", a: "Agent", t: "Task") -> dict | None:
    """The kept conversation for this start of `t`, ready to go on from, or None to start fresh. Used once: the file
    is removed either way."""
    kept = _path(org, t.id)
    path = kept.with_suffix(".taken")
    try:
        os.replace(kept, path)          # claimed first: one that can't be removed must never be used a second time
    except FileNotFoundError:
        return None
    except OSError as e:
        org.log(a, "system", f"Starting {t.id} over: the kept conversation can't be used ({type(e).__name__}).")
        return None
    try:
        if path.stat().st_size > MAX_BYTES:
            raise ValueError("it is too large")
        d = json.loads(path.read_text(encoding="utf-8"))
        if not 0 <= time.time() - float(d["ts"]) <= MAX_AGE_S:
            raise ValueError("it is more than a day old")
        if d["task"] != t.id or d["agent"] != a.id:
            raise ValueError("it is someone else's")
        now, was = redact(t.handoff_notes), redact(d["handoff"])      # state.json is saved redacted
        since = now[len(was):] if now.startswith(was) else None
        asked = _ASKED.findall(since or "")
        if (redact(d["instructions"]) != redact(t.instructions) or since is None
                or _ASKED.sub("", since).replace(RESTARTED, "").replace(PAUSED_MID, "").strip()):
            raise ValueError("the task has changed")
        _check(d)
        from .prompts import moved_note
        said = [*filter(None, [CARRY_ON, opening(org), moved_note(org, a)])]
        if d.get("checkpoint"):
            # >=: Windows' clock ticks in 15 ms, so the next step can carry the save's own time. One named too many is safe.
            later = list(dict.fromkeys(e.text.partition(" ")[0] for e in a.log
                                       if e.kind == "tool" and e.ts >= d["ts"]))
            said.append("Several later steps may already have run. Check files, jobs and delivery records before "
                        "repeating work. If you cannot verify an external action, ask your manager before retrying."
                        + (" Later tool attempts include: " + ", ".join(later) if later else ""))
            if d["jobs"]:
                said.append("Check whether these background commands are still running: " + ", ".join(map(str, d["jobs"])))
        elif d["jobs"]:
            said.append(f"Background commands you had running were ended: {', '.join(map(str, d['jobs']))}.")
        d["messages"].append({"role": "user", "content": "\n\n".join(said + asked)})
        return d
    except Exception as e:  # noqa: BLE001 - whatever is wrong with the file, the task simply starts over
        org.log(a, "system", f"Starting {t.id} over: the kept conversation can't be used ({type(e).__name__}: {e}).")
        return None
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass                        # sweep() removes it later


def _check(d: dict) -> None:
    """Raise unless the file has the shape the tool loop and the model providers expect."""
    msgs = d["messages"]
    if not isinstance(msgs, list) or not msgs or msgs[0]["role"] != "user" or consistent(msgs) != msgs:
        raise ValueError("it is damaged")
    for m in msgs:
        if m["role"] == "user":
            ok = isinstance(m["content"], str)
        elif m["role"] == "assistant":
            ok = isinstance(m["text"], str) and all(
                isinstance(c["id"], str) and isinstance(c["name"], str) and isinstance(c["args"], dict) for c in m["tool_calls"])
        else:
            ok = m["role"] == "tool" and all(
                isinstance(r["id"], str) and isinstance(r["name"], str) and isinstance(r["content"], str) for r in m["results"])
        if not ok:
            raise ValueError("it is damaged")
    for k in ("steps", "nudges", "held", "looked", "failed_looks"):
        d[k] = int(d[k])
    if not (isinstance(d["ended"], str) and all(isinstance(d[k], list) for k in ("worked", "notes", "recent_sigs", "jobs"))
            and isinstance(d["counts"], dict)):
        raise ValueError("it is damaged")
