"""Outputs (artifacts): every file an agent creates or overwrites through Workforce's tools (write_file, edit_file,
generate_image), so the boss can look through them in the Gallery. Saying anything about one is optional: no work waits.

Kept in the company state as a list of dicts, newest last, one entry per path (a newer write of the same file replaces
the older entry and starts it again as "new"), and only the last MAX_ARTIFACTS of them.

Rejecting sends the work back: the same agent (or whoever took over, or their leader) gets a follow-up task that quotes
the reason and the file, with parent_task_id set to the task that made it. A comment goes the same way without the No:
it's a change request or a question, it stays on the output, and the output is "commented" until a new version is saved.
Approving is noted in the leader's briefing. "aside" is an option the boss didn't pick: nobody redoes it, the file stays,
and it's out of what's left to look at. Only the boss sets one aside: an answer to a question never does it by itself,
since "B) Redo fox-2.png" names a picture too (alternatives offers it when they approve one).
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import errorlog
from .models import OrgError

MAX_ARTIFACTS = 2000
STATUSES = ("new", "commented", "approved", "rejected", "aside")
TO_LOOK_AT = ("new", "commented")     # the boss hasn't settled these
KINDS = ("image", "pdf", "html", "text", "other")
_IMAGE = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_HTML = {".html", ".htm"}
_TEXT = {".md", ".markdown", ".txt", ".csv", ".json", ".yaml", ".yml", ".xml", ".py", ".js", ".ts", ".css", ".rst",
         ".log", ".ini", ".toml", ".sh", ".ps1", ".sql", ".tsx", ".jsx", ".svg"}
MAX_REASON = 500
MAX_COMMENT, MAX_COMMENTS = 2000, 20  # characters in one, and kept per output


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
             "decided_ts": x.get("decided_ts"), "followup_task_id": x.get("followup_task_id"),
             "comments": [{"text": str(c["text"]), "ts": float(c.get("ts") or 0)} for c in x.get("comments") or []
                          if isinstance(c, dict) and c.get("text")][-MAX_COMMENTS:]}
        out.pop(a["path"], None)
        out[a["path"]] = a
    return list(out.values())[-MAX_ARTIFACTS:]


def record(org, path, agent_id: str = "", task_id: str | None = None) -> dict | None:
    """Note a file an agent just created or overwrote. The latest write of a path wins and is "new" again; what the boss
    said about earlier versions stays on it."""
    from .decisions import is_record
    rel = _rel(org, path)
    if not rel or is_record(rel):     # the boss's own saved answers aren't the team's output
        return None
    arts, comments = org.artifacts, []
    for i in range(len(arts) - 1, -1, -1):
        if arts[i]["path"] == rel:
            comments = arts[i].get("comments") or []
            del arts[i]
            break
    a = {"path": rel, "task_id": task_id or None, "agent_id": agent_id or "", "ts": time.time(), "kind": kind_of(rel),
         "status": "new", "reason": "", "decided_ts": None, "followup_task_id": None, "comments": comments}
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
    except Exception as e:   # noqa: BLE001 - bookkeeping must never break the work itself
        errorlog.note("recording a written file", e)


def view(org, a: dict) -> dict:
    """An artifact for the dashboard: names filled in, and whether the file is still there."""
    agent = org.agents.get(a["agent_id"])
    t = org.tasks.get(a["task_id"] or "")
    try:
        exists = (Path(org.root) / a["path"]).is_file()
    except OSError:
        exists = False
    return {**a, "comments": a.get("comments") or [], "agent_name": agent.name if agent else (a["agent_id"] or ""), "agent_title": agent.title if agent else "",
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


def approve(org, paths: list[str], by: str = "human", aside: list[str] | None = None) -> list[dict]:
    """aside: the options the boss didn't pick, set aside in the same go."""
    paths = [p for p in dict.fromkeys(paths or []) if p]
    if not paths:
        raise OrgError("Nothing to approve.")
    found = [find(org, p) for p in paths]
    if rest := [a["path"] for a in (find(org, p) for p in aside or []) if a not in found]:
        set_aside(org, rest, by=by)
    now = time.time()
    for a in found:
        a.update(status="approved", reason="", decided_ts=now)
        org.bus.emit("artifact", a)
    org._dirty = True
    label = found[0]["path"] if len(found) == 1 else f"{len(found)} outputs"
    org.audit(by, "approve_output", label, {"paths": [a["path"] for a in found][:50], "count": len(found)})
    return found


def set_aside(org, paths: list[str], by: str = "human", undo: bool = False) -> list[dict]:
    """Options the boss didn't pick: out of what's left to look at, with no redo. The files stay. undo puts them back."""
    found = [find(org, p) for p in dict.fromkeys(paths or []) if p]
    if not found:
        raise OrgError("Nothing to set aside.")
    for a in found:
        if undo and a["status"] != "aside":
            continue
        a.update(status="new" if undo else "aside", reason="", decided_ts=None if undo else time.time())
        org.bus.emit("artifact", a)
    org._dirty = True
    org.audit(by, "put_back_output" if undo else "set_aside_output",
              found[0]["path"] if len(found) == 1 else f"{len(found)} outputs", {"paths": [a["path"] for a in found][:50]})
    return found


# ------------------------------------------------------------------ pictures shown as options of one question
def _named(label: str, path: str) -> bool:
    """Does an option name this picture ("B) art/fox-2.png", "B) fox-2: bolder")? Whole names only: fox-1 isn't fox-12."""
    return any(re.search(rf"(?<![\w-]){re.escape(x)}(?![\w-])", label, re.I) for x in (Path(path).name, Path(path).stem))


def option_groups(org, q) -> list[list[str]]:
    """The pictures shown as options of one choice, one list per list of options in which every option names one picture of its own. "Ship it" /
    "Change it" under two pictures is no choice between them, so that gives none."""
    from . import decisions
    if len(q.images) < 2:
        return []
    _, letter, parsed = decisions.read(org, q)
    out = []
    for opts in [] if letter else [it["options"] for it in parsed["items"]] or [parsed["options"]]:
        got = [ps[0] for o in opts if len(ps := [p for p in q.images if _named(o["label"], p)]) == 1]
        if len(got) >= 2 and len(set(got)) == len(got):
            out.append(got)
    return out


def alternatives(org) -> dict[str, list[str]]:
    """{picture: the others it was shown against as an option, still to look at}, for the offer to set those aside when
    the boss approves one. Only an offer, so as many pictures as options is enough here, named or not."""
    from . import decisions
    left = {a["path"] for a in org.artifacts if a["status"] in TO_LOOK_AT}
    out: dict[str, list[str]] = {}
    for q in org.questions.values():
        if len(q.images) < 2 or not left.intersection(q.images):
            continue
        groups = option_groups(org, q)
        if not groups and not decisions.read(org, q)[1] and len(decisions.read(org, q)[2]["options"]) == len(q.images):
            groups = [list(q.images)]
        for g in groups:
            for p in g:
                out[p] = [x for x in g if x != p and x in left]      # the newest question about it counts
    return out


# ------------------------------------------------------------------ sending one back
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


def _back_to_maker(org, a: dict, who, note: str, title: str, kind: str):
    """Give `note` to whoever made the output: on the task they're doing for it, or as a follow-up task. Returns the task."""
    orig = org.tasks.get(a["task_id"] or "")
    # Still being worked on (the original task, or an earlier follow-up for this file): add the note to it.
    open_t = next((t for t in (orig, org.tasks.get(a.get("followup_task_id") or ""))
                   if t and t.open and t.assignee_id == who.id), None)
    if open_t:
        open_t.handoff_notes = (open_t.handoff_notes + "\n\n" if open_t.handoff_notes else "") + note
        open_t.updated_ts = time.time()
        org.emit_task(open_t)
        org.notify(who.id, {"kind": kind, "ref": open_t.id, "from": "human", "text": f"On {open_t.id}: {note}"})
        t = open_t
    else:
        instr = note + (f"\n\nThe original task was {orig.id} \"{orig.title}\":\n{orig.instructions[:3000]}" if orig else "")
        t = org.assign(by="human", assignee_id=who.id, title=title, instructions=instr,
                       parent_task_id=orig.id if orig else None)
    a["followup_task_id"] = t.id
    org.bus.emit("artifact", a)
    org._dirty = True
    return t


def comment(org, path: str, text: str, by: str = "human") -> dict:
    """The boss says something about an output without rejecting it. Returns {"artifact", "task_id", "assignee_id"}."""
    text = str(text or "").strip()
    if not text:
        raise OrgError("Write your comment first.")
    if len(text) > MAX_COMMENT:
        raise OrgError(f"That's {len(text):,} characters; a comment takes {MAX_COMMENT:,}. Send it in parts.")
    a = find(org, path)
    who = _who_fixes(org, a["agent_id"])
    if not who:
        raise OrgError("Nobody is left to read it: hire someone first.")
    note = (f"The boss commented on {a['path']}:\n\"{text}\"\n"
            f"If it asks for a change, make it and save the new version to {a['path']} (same path), changing nothing else, "
            "then say what you changed. If it's a question, or needs no change, answer it in your result in plain words.")
    t = _back_to_maker(org, a, who, note, f"The boss's comment on {Path(a['path']).name}", "output_comment")
    a["comments"] = [*(a.get("comments") or []), {"text": text, "ts": time.time()}][-MAX_COMMENTS:]
    a.update(status="commented", reason="", decided_ts=time.time())
    org.bus.emit("artifact", a)
    org._feed("directive", f"Comment on {a['path']}: \"{text}\". {who.name} has it in {t.id}.", from_id="human",
              directive_id=t.directive_id, images=[a["path"]] if a["kind"] == "image" else None)
    org.audit(by, "comment_output", a["path"], {"text": text, "title": f"sent to {who.name}"}, task_id=t.id)
    return {"artifact": a, "task_id": t.id, "assignee_id": who.id}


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
    note = (f"The boss rejected {a['path']}. Reason: \"{reason}\"\n"
            f"Fix it and save the new version to {a['path']} (same path), then report what you changed.")
    t = _back_to_maker(org, a, who, note, f"Redo {Path(a['path']).name}: the boss rejected it", "output_rejected")
    org._feed("directive", f"Rejected {a['path']}: \"{reason}\". {who.name} redoes it in {t.id}.", from_id="human",
              directive_id=t.directive_id, images=[a["path"]] if a["kind"] == "image" else None)
    org.audit(by, "reject_output", a["path"], {"reason": reason, "title": f"sent back to {who.name}"}, task_id=t.id)
    return {"artifact": a, "task_id": t.id, "assignee_id": who.id}


def verdicts_for(org, leader_id: str, n: int = 10, days: float = 3.0) -> str:
    """The boss's recent verdicts on outputs made by the leader or anyone below them, newest first, for the briefing."""
    team = {leader_id} | {x.id for x in org.all_descendants(leader_id)}
    since = time.time() - days * 86400
    done = [a for a in reversed(org.artifacts)
            if a["status"] != "new" and (a.get("decided_ts") or 0) >= since and a["agent_id"] in team]
    if not done:
        return ""
    lines = []
    for a in done[:n]:
        if a["status"] == "approved":
            lines.append(f"- Boss approved: {a['path']}")
        elif a["status"] == "aside":
            lines.append(f"- Boss set aside: {a['path']} (not the one they chose; don't redo it)")
        elif a["status"] == "commented":
            lines.append(f"- Boss commented on {a['path']}: \"{a['comments'][-1]['text'][:200]}\" "
                         f"(with whoever made it, in {a.get('followup_task_id') or '-'})")
        else:
            lines.append(f"- Boss rejected: {a['path']} (\"{a['reason'][:200]}\"; follow-up {a.get('followup_task_id') or '-'})")
    more = f"\n({len(done) - n} more not listed.)" if len(done) > n else ""
    return ("## The boss's verdicts on your team's outputs (newest first)\n" + "\n".join(lines) + more + "\n"
            "Approved work is final: build on it. Rejected and commented work is already with whoever made it.")
