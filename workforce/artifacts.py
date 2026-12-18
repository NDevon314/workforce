"""Outputs (artifacts): every file an agent creates or overwrites through Workforce's tools (write_file, edit_file,
generate_image), so the boss can look through them in the Gallery and approve or reject each one.

Kept in the company state as a list of dicts, newest last, one entry per path (a newer write of the same file replaces
the older entry and starts it again as "new"), and only the last MAX_ARTIFACTS of them.

Rejecting sends the work back: the same agent (or whoever took over, or their leader) gets a follow-up task that quotes
the reason and the file, with parent_task_id set to the task that made it. Approving is noted in the leader's briefing.
"""
from __future__ import annotations

import time
from pathlib import Path

from .models import OrgError

MAX_ARTIFACTS = 2000
STATUSES = ("new", "approved", "rejected")
KINDS = ("image", "pdf", "html", "text", "other")
_IMAGE = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_HTML = {".html", ".htm"}
_TEXT = {".md", ".markdown", ".txt", ".csv", ".json", ".yaml", ".yml", ".xml", ".py", ".js", ".ts", ".css", ".rst",
         ".log", ".ini", ".toml", ".sh", ".ps1", ".sql", ".tsx", ".jsx", ".svg"}
MAX_REASON = 500


def kind_of(path: str) -> str:
    ext = Path(path).suffix.lower()
    if ext in _IMAGE:
        return "image"
    if ext == ".pdf":
        return "pdf"
    if ext in _HTML:
        return "html"
    if ext in _TEXT:
        return "text"
    return "other"


def _rel(org, path) -> str | None:
    """A workspace-relative posix path, or None when it isn't inside the workspace."""
    p = Path(path)
    root = Path(org.root).resolve()
    try:
        p = (p if p.is_absolute() else root / p).resolve()
        rel = p.relative_to(root).as_posix()
    except (ValueError, OSError):
        return None
    return rel if rel not in ("", ".") else None


def load(raw) -> list[dict]:
    """Artifacts from saved state. State saved before the gallery existed has none: an empty list."""
    out: dict[str, dict] = {}
    for x in raw or []:
        if not isinstance(x, dict) or not x.get("path"):
            continue
        a = {"path": str(x["path"]), "task_id": x.get("task_id") or None, "agent_id": str(x.get("agent_id") or ""),
             "ts": float(x.get("ts") or 0), "kind": x.get("kind") if x.get("kind") in KINDS else kind_of(str(x["path"])),
             "status": x.get("status") if x.get("status") in STATUSES else "new", "reason": str(x.get("reason") or ""),
             "decided_ts": x.get("decided_ts"), "followup_task_id": x.get("followup_task_id")}
        out.pop(a["path"], None)
        out[a["path"]] = a
    return list(out.values())[-MAX_ARTIFACTS:]


def record(org, path, agent_id: str = "", task_id: str | None = None) -> dict | None:
    """Note a file an agent just created or overwrote. The latest write of a path wins and is "new" again."""
    from .decisions import in_records
    rel = _rel(org, path)
    if not rel or in_records(org, Path(org.root) / rel):     # the boss's own saved answers aren't the team's output
        return None
    arts = org.artifacts
    for i in range(len(arts) - 1, -1, -1):
        if arts[i]["path"] == rel:
            del arts[i]
            break
    a = {"path": rel, "task_id": task_id or None, "agent_id": agent_id or "", "ts": time.time(), "kind": kind_of(rel),
         "status": "new", "reason": "", "decided_ts": None, "followup_task_id": None}
    arts.append(a)
    if len(arts) > MAX_ARTIFACTS:
        del arts[:len(arts) - MAX_ARTIFACTS]
    org._dirty = True
    org.bus.emit("artifact", a)
    return a


def record_from_tool(rt, path) -> None:
    """Record a file written by a tool call: who wrote it and for which task. Never fails the tool call."""
    try:
        agent = getattr(rt, "agent", None)
        t = getattr(rt, "current_task", None)
        task_id = getattr(t, "id", None) or getattr(agent, "current_task_id", None)
        record(rt.org, path, getattr(agent, "id", "") or "", task_id)
    except Exception:   # noqa: BLE001 - bookkeeping must never break the work itself
        pass


def view(org, a: dict) -> dict:
    """An artifact for the dashboard: names filled in, and whether the file is still there."""
    agent = org.agents.get(a["agent_id"])
    t = org.tasks.get(a["task_id"] or "")
    try:
        exists = (Path(org.root) / a["path"]).is_file()
    except OSError:
        exists = False
    return {**a, "agent_name": agent.name if agent else (a["agent_id"] or ""), "agent_title": agent.title if agent else "",
            "task_title": t.title if t else "", "exists": exists}


def query(org, status: str = "", agent: str = "", task: str = "", kind: str = "", limit: int = 200) -> list[dict]:
    """Newest first. kind may be one kind or a comma-separated list."""
    kinds = {k.strip() for k in (kind or "").split(",") if k.strip()}
    limit = max(1, min(int(limit or 200), MAX_ARTIFACTS))
    out = []
    for a in reversed(org.artifacts):
        if status and a["status"] != status:
            continue
        if agent and a["agent_id"] != agent:
            continue
        if task and a["task_id"] != task:
            continue
        if kinds and a["kind"] not in kinds:
            continue
        out.append(a)
        if len(out) >= limit:
            break
    return out


def facets(org) -> dict:
    """Who and which tasks have outputs, and how many of each status: for the gallery's filters."""
    agents, tasks, counts = {}, {}, {s: 0 for s in STATUSES}
    for a in reversed(org.artifacts):
        counts[a["status"]] = counts.get(a["status"], 0) + 1
        if a["agent_id"] and a["agent_id"] not in agents:
            ag = org.agents.get(a["agent_id"])
            agents[a["agent_id"]] = ag.name if ag else a["agent_id"]
        if a["task_id"] and a["task_id"] not in tasks:
            t = org.tasks.get(a["task_id"])
            tasks[a["task_id"]] = t.title if t else a["task_id"]
    return {"agents": [{"id": k, "name": v} for k, v in agents.items()],
            "tasks": [{"id": k, "title": v} for k, v in tasks.items()], "counts": counts}


def find(org, path: str) -> dict:
    rel = _rel(org, path) or str(path or "")
    for a in reversed(org.artifacts):
        if a["path"] == rel:
            return a
    raise OrgError(f"No output {path} in the gallery.")


def approve(org, paths: list[str], by: str = "human") -> list[dict]:
    paths = [p for p in dict.fromkeys(paths or []) if p]
    if not paths:
        raise OrgError("Nothing to approve.")
    found = [find(org, p) for p in paths]
    now = time.time()
    for a in found:
        a.update(status="approved", reason="", decided_ts=now)
        org.bus.emit("artifact", a)
    org._dirty = True
    label = found[0]["path"] if len(found) == 1 else f"{len(found)} outputs"
    org.audit(by, "approve_output", label, {"paths": [a["path"] for a in found][:50], "count": len(found)})
    return found


def _who_fixes(org, agent_id: str):
    """The agent who made it; if they're gone, whoever replaced them, else the nearest leader above them who is still
    here, else a top leader."""
    a = org.agents.get(agent_id or "")
    hops = 0
    while a and not a.alive and hops < 10:
        nxt = org.agents.get(a.replaced_by or "")
        a = nxt if nxt and nxt.alive else org.agents.get(a.parent_id or "")
        hops += 1
    if a and a.alive:
        return a
    tops = org.top_leaders()
    return tops[0] if tops else None


def reject(org, path: str, reason: str, by: str = "human") -> dict:
    """Send an output back with the boss's reason. Returns {"artifact", "task_id", "assignee_id"}."""
    reason = " ".join(str(reason or "").split())[:MAX_REASON]
    if not reason:
        raise OrgError("Say briefly why it's rejected, so it can be fixed.")
    a = find(org, path)
    who = _who_fixes(org, a["agent_id"])
    if not who:
        raise OrgError("Nobody is left to redo it: hire someone first.")
    a.update(status="rejected", reason=reason, decided_ts=time.time())
    orig = org.tasks.get(a["task_id"] or "")
    note = (f"The boss rejected {a['path']}. Reason: \"{reason}\"\n"
            f"Fix it and save the new version to {a['path']} (same path), then report what you changed.")
    # Still being worked on (the original task, or an earlier follow-up for this file): add the note to it.
    open_t = next((t for t in (orig, org.tasks.get(a.get("followup_task_id") or ""))
                   if t and t.open and t.assignee_id == who.id), None)
    if open_t:
        open_t.handoff_notes = (open_t.handoff_notes + "\n\n" if open_t.handoff_notes else "") + note
        open_t.updated_ts = time.time()
        org.emit_task(open_t)
        org.notify(who.id, {"kind": "output_rejected", "ref": open_t.id, "from": "human", "text": f"On {open_t.id}: {note}"})
        t = open_t
    else:
        title = f"Redo {Path(a['path']).name}: the boss rejected it"
        instr = note + (f"\n\nThe original task was {orig.id} \"{orig.title}\":\n{orig.instructions[:3000]}" if orig else "")
        t = org.assign(by="human", assignee_id=who.id, title=title, instructions=instr,
                       parent_task_id=orig.id if orig else None)
    a["followup_task_id"] = t.id
    org.bus.emit("artifact", a)
    org._dirty = True
    org._feed("directive", f"Rejected {a['path']}: \"{reason}\". {who.name} redoes it in {t.id}.", from_id="human",
              directive_id=t.directive_id, images=[a["path"]] if a["kind"] == "image" else None)
    org.audit(by, "reject_output", a["path"], {"reason": reason, "title": f"sent back to {who.name}"}, task_id=t.id)
    return {"artifact": a, "task_id": t.id, "assignee_id": who.id}


def verdicts_for(org, leader_id: str, n: int = 10, days: float = 3.0) -> str:
    """The boss's recent verdicts on outputs made by the leader or anyone below them, newest first, for the briefing."""
    team = {leader_id} | {x.id for x in org.all_descendants(leader_id)}
    since = time.time() - days * 86400
    done = [a for a in reversed(org.artifacts)
            if a["status"] in ("approved", "rejected") and (a.get("decided_ts") or 0) >= since and a["agent_id"] in team]
    if not done:
        return ""
    lines = []
    for a in done[:n]:
        if a["status"] == "approved":
            lines.append(f"- Boss approved: {a['path']}")
        else:
            lines.append(f"- Boss rejected: {a['path']} (\"{a['reason'][:200]}\"; follow-up {a.get('followup_task_id') or '-'})")
    more = f"\n({len(done) - n} more not listed.)" if len(done) > n else ""
    return ("## The boss's verdicts on your team's outputs (newest first)\n" + "\n".join(lines) + more + "\n"
            "Approved work is final: build on it. Rejected work is already sent back to whoever made it.")
