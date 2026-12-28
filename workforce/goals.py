"""Business goals: a few measurable targets per business ("First Etsy listing live by Jan 15", "10 sales in January",
"Site has an order page"). Leaders see them in their briefing and steer by them instead of drifting into paperwork.

A goal is {id, text, metric, target, current, due, status, owner_id, notes, updated_ts, created_ts, by}:
- metric: a free-text target ("Order page live") or the unit of a number ("sales"); target: the number, or None for a
  yes/no goal; current: progress toward target.
- due: an ISO date ("2027-01-15") or "". status: open, met or dropped. owner_id: who owns it (their team sees it).

The boss adds, edits and deletes goals. Leaders report progress with update_goal and may suggest a goal with
propose_goal, which asks the boss "A) Add / B) Don't"; the proposal waits in `org.goal_proposals` under the question id.
"""
from __future__ import annotations

import datetime as _dt
import math
import re
import time

from . import errorlog
from .models import new_id
from .secrets import redact
from .yesno import picked

STATUSES = ["open", "met", "dropped"]
MAX_GOALS = 30
MAX_TEXT = 200
MAX_METRIC = 80
MAX_NOTES = 1500
MAX_PROPOSALS = 5            # waiting for the boss at once
PROMPT_GOALS = 5             # goals listed in a briefing (plus 2 header lines and a "more" line: 8 lines at most)
PROPOSAL_HEAD = "Goal proposal:"
_UNSET = object()


def _err(msg: str) -> Exception:
    from .org import OrgError
    return OrgError(msg)


def _goals(org) -> list[dict]:
    return getattr(org, "goals", None) or []


def _changed(org) -> None:
    org._dirty = True
    org.bus.emit("goals", {"list": list(org.goals)})


def today() -> str:
    return time.strftime("%Y-%m-%d")


# ------------------------------------------------------------------ cleaning
def _clean_text(text) -> str:
    text = " ".join(str(text or "").split())
    if not text:
        raise _err("A goal needs some text, e.g. '10 sales in January'.")
    text = redact(text)
    if len(text) > MAX_TEXT:
        raise _err(f"Goal is too long ({len(text)} characters, at most {MAX_TEXT}). Please shorten it.")
    return text


def _clean_metric(metric) -> str:
    return redact(" ".join(str(metric or "").split())[:MAX_METRIC])


def _num(v, what: str) -> float | None:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    try:
        f = float(str(v).replace(",", "").strip()) if isinstance(v, str) else float(v)
    except (TypeError, ValueError):
        raise _err(f"{what} must be a number, not '{v}'.")
    if not math.isfinite(f) or f < 0:
        raise _err(f"{what} must be a number of 0 or more.")
    return int(f) if f == int(f) else round(f, 2)


def parse_due(due) -> str:
    """An ISO date ("2027-01-15"), or "" for no due date."""
    s = str(due or "").strip()
    if not s:
        return ""
    try:
        return _dt.date.fromisoformat(s[:10]).isoformat()
    except ValueError:
        raise _err(f"Due date '{s}' isn't a date. Use YYYY-MM-DD, e.g. 2027-01-15.")


def parse_metric(metric) -> tuple[str, float | None]:
    """"10 sales" -> ("sales", 10); "$500 revenue" -> ("$ revenue", 500); "Order page live" -> ("Order page live", None)."""
    m = _clean_metric(metric)
    hit = re.fullmatch(r"(\$?)\s*(\d[\d,]*(?:\.\d+)?)\s*(.*)", m)
    if not hit:
        return m, None
    unit = " ".join(x for x in (hit.group(1), hit.group(3).strip()) if x)
    return unit, _num(hit.group(2), "The target")


def _clean_owner(org, owner_id) -> str:
    owner_id = str(owner_id or "").strip()
    if not owner_id or owner_id in ("human", "none"):
        return ""
    a = org.agents.get(owner_id)
    if not a or not a.alive:
        raise _err(f"No such person on the team: {owner_id}")
    return owner_id


def _clean_status(status) -> str:
    s = str(status or "").strip().lower()
    if s not in STATUSES:
        raise _err(f"Status must be one of: {', '.join(STATUSES)}.")
    return s


def normalize(g: dict) -> dict:
    """A saved goal with every field, so goals from any version load."""
    now = time.time()
    try:
        target = _num(g.get("target"), "target")
    except Exception as e:
        errorlog.note("reading a saved goal", e)
        target = None
    try:
        current = _num(g.get("current"), "current") or 0
    except Exception as e:
        errorlog.note("reading a saved goal", e)
        current = 0
    try:
        due = parse_due(g.get("due"))
    except Exception as e:
        errorlog.note("reading a saved goal", e)
        due = ""
    return {"id": str(g.get("id") or new_id("gl")), "text": " ".join(str(g.get("text") or "").split())[:MAX_TEXT],
            "metric": str(g.get("metric") or "")[:MAX_METRIC], "target": target, "current": current, "due": due,
            "status": g.get("status") if g.get("status") in STATUSES else "open",
            "owner_id": str(g.get("owner_id") or ""), "notes": str(g.get("notes") or "")[-MAX_NOTES:],
            "updated_ts": float(g.get("updated_ts") or now), "created_ts": float(g.get("created_ts") or now),
            "by": str(g.get("by") or "human")}


def load(raw) -> list[dict]:
    return [normalize(g) for g in (raw or []) if isinstance(g, dict) and str(g.get("text") or "").strip()]


def load_proposals(raw) -> dict:
    return {str(k): v for k, v in (raw or {}).items() if isinstance(v, dict) and v.get("text")} \
        if isinstance(raw, dict) else {}


# ------------------------------------------------------------------ the boss's changes
def get(org, goal_id: str) -> dict:
    for g in _goals(org):
        if g["id"] == goal_id:
            return g
    raise _err(f"No goal {goal_id}")


def add(org, text: str, metric: str = "", target=None, current=0, due: str = "", owner_id: str = "",
        notes: str = "", by: str = "human", source: str = "") -> dict:
    text = _clean_text(text)
    unit, num = parse_metric(metric)
    target = _num(target, "The target") if target not in (None, "") else num
    for g in org.goals:   # the same goal twice is one goal
        if g["text"].lower() == text.lower() and g["status"] != "dropped":
            return g
    if len([g for g in org.goals if g["status"] != "dropped"]) >= MAX_GOALS:
        raise _err(f"This business already has {MAX_GOALS} goals. Mark some met or drop them first.")
    now = time.time()
    g = {"id": new_id("gl"), "text": text, "metric": unit, "target": target,
         "current": _num(current, "Progress") or 0, "due": parse_due(due), "status": "open",
         "owner_id": _clean_owner(org, owner_id), "notes": redact(str(notes or "").strip())[-MAX_NOTES:],
         "updated_ts": now, "created_ts": now, "by": by}
    if g["target"] is not None and g["current"] >= g["target"]:
        g["status"] = "met"
    org.goals.append(g)
    org.audit(by, "goal_add", g["id"], {"text": text, "metric": unit, "target": target, "due": g["due"],
                                        "owner": g["owner_id"], **({"source": source} if source else {})})
    _changed(org)
    return g


def update(org, goal_id: str, *, by: str = "human", text=None, metric=None, target=_UNSET, current=None, due=None,
           status=None, owner_id=None, notes=None) -> dict:
    """The boss edits a goal (any field). target=None clears a numeric target (a yes/no goal)."""
    g = get(org, goal_id)
    before = {k: g[k] for k in ("text", "metric", "target", "current", "due", "status", "owner_id")}
    if text is not None:
        g["text"] = _clean_text(text)
    if metric is not None:
        unit, num = parse_metric(metric)
        g["metric"] = unit
        if num is not None and target is _UNSET:
            g["target"] = num
    if target is not _UNSET:
        g["target"] = _num(target, "The target")
    if current is not None:
        g["current"] = _num(current, "Progress") or 0
    if due is not None:
        g["due"] = parse_due(due)
    if owner_id is not None:
        g["owner_id"] = _clean_owner(org, owner_id)
    if notes is not None:
        g["notes"] = redact(str(notes).strip())[-MAX_NOTES:]
    if status is not None:
        g["status"] = _clean_status(status)
    g["updated_ts"] = time.time()
    after = {k: g[k] for k in before}
    org.audit(by, "goal_edit", g["id"], {"before": {k: v for k, v in before.items() if after[k] != v},
                                         "after": {k: v for k, v in after.items() if before[k] != v}, "text": g["text"]})
    if before["status"] != "met" and g["status"] == "met":
        _met_note(org, g, by)
    _changed(org)
    return g


def can_update(org, agent_id: str, g: dict) -> bool:
    """The boss and the top (CEO, Chief of Staff) update any goal; other leaders only their own team's."""
    if agent_id in ("human", "system"):
        return True
    a = org.agents.get(agent_id)
    if not a or not a.alive:
        return False
    if a.parent_id is None and a.kind == "leader":
        return True
    owner = g.get("owner_id") or ""
    return bool(owner) and (owner == agent_id or org.is_above(agent_id, owner))


def progress(org, goal_id: str, *, by: str, current=None, status=None, note: str = "") -> dict:
    """Report progress: a new current value, a status, and/or a note. Leaders can't drop a goal (the boss decides)."""
    g = get(org, goal_id)
    if not can_update(org, by, g):
        raise _err(f"Goal {goal_id} belongs to another team. Tell your boss about the progress instead.")
    if current is None and status is None and not str(note or "").strip():
        raise _err("Give a new current value, a status, or a note.")
    st = _clean_status(status) if status not in (None, "") else None
    if st == "dropped" and by not in ("human", "system"):
        raise _err("Only the boss drops a goal. If it no longer makes sense, say why in report_to_boss.")
    before = {"current": g["current"], "status": g["status"]}
    if current is not None and current != "":
        g["current"] = _num(current, "current")
    if st:
        g["status"] = st
    elif g["target"] is not None and g["status"] == "open" and g["current"] >= g["target"]:
        g["status"] = "met"   # the number reached the target
    note = redact(" ".join(str(note or "").split()))[:300]
    if note:
        who = "boss" if by == "human" else org.name_of(by)
        line = f"{today()} {who}: {note}"
        g["notes"] = (g["notes"] + "\n" + line if g["notes"] else line)[-MAX_NOTES:]
    g["updated_ts"] = time.time()
    org.audit(by, "goal_progress", g["id"], {"text": g["text"], "before": before,
                                             "after": {"current": g["current"], "status": g["status"]}, "note": note})
    if before["status"] != "met" and g["status"] == "met":
        _met_note(org, g, by)
    _changed(org)
    return g


def _met_note(org, g: dict, by: str) -> None:
    who = "" if by == "human" else f" ({org.name_of(by)})"
    org._feed("report", f"Goal met: {g['text']}{who}", from_id=by if by in org.agents else "system")


def delete(org, goal_id: str, by: str = "human") -> None:
    g = get(org, goal_id)
    org.audit(by, "goal_delete", goal_id, {"text": g["text"], "status": g["status"]})   # first, so it names the goal
    org.goals.remove(g)
    _changed(org)


# ------------------------------------------------------------------ reading
def overdue(g: dict, day: str | None = None) -> bool:
    return g["status"] == "open" and bool(g.get("due")) and g["due"] < (day or today())


def urgency_order(goals: list[dict], day: str | None = None) -> list[dict]:
    """Open goals, most urgent first: overdue, then soonest due, then those with no date (oldest first)."""
    day = day or today()
    return sorted((g for g in goals if g["status"] == "open"),
                  key=lambda g: (not overdue(g, day), g.get("due") or "9999-99-99", g.get("created_ts") or 0))


def most_urgent(org, day: str | None = None) -> dict | None:
    order = urgency_order(_goals(org), day)
    return order[0] if order else None


def _fmt(n) -> str:
    return f"{n:g}" if isinstance(n, (int, float)) else str(n)


def progress_text(g: dict) -> str:
    if g.get("target") is not None:
        pct = min(100, round(100 * (g["current"] or 0) / g["target"])) if g["target"] else 100
        unit = f" {g['metric']}" if g.get("metric") else ""
        return f"{_fmt(g['current'])}/{_fmt(g['target'])}{unit} ({pct}%)"
    return (f"{g['metric']}: " if g.get("metric") else "") + ("met" if g["status"] == "met" else "not yet")


def line(org, g: dict, day: str | None = None) -> str:
    bits = [progress_text(g)]
    if g.get("due"):
        bits.append(f"due {g['due']}" + (" OVERDUE" if overdue(g, day) else ""))
    owner = org.agents.get(g.get("owner_id") or "")
    if owner:
        bits.append(f"owner {owner.name}")
    return f"- {g['id']} \"{g['text']}\": " + ", ".join(bits)


def _is_top(org, a) -> bool:
    return a is None or a.role_tag == "comms" or (a.parent_id is None and a.kind == "leader")


def visible_to(org, a) -> list[dict]:
    """The goals an agent steers by: all of them for the CEO and the Chief of Staff, their team's for other leaders."""
    gs = _goals(org)
    if _is_top(org, a):
        return gs
    return [g for g in gs if g.get("owner_id") and (g["owner_id"] == a.id or org.is_above(a.id, g["owner_id"]))]


def prompt_block(org, a=None, day: str | None = None) -> str:
    """The "## Business goals" section of a leader's briefing, at most 8 lines. "" when there's nothing to show."""
    mine = visible_to(org, a)
    live = [g for g in mine if g["status"] != "dropped"]
    if not live:
        return ""
    met = sum(1 for g in live if g["status"] == "met")
    order = urgency_order(live, day)
    who = "" if _is_top(org, a) else " your team owns"
    head = (f"## Business goals{who} ({met}/{len(live)} met)\nSteer the work by these. Report progress with "
            "update_goal; suggest a missing goal with propose_goal.")
    if not order:
        return head + "\nAll met. Keep them that way, and propose the next goal if one is clearly missing."
    lines = [line(org, g, day) for g in order[:PROMPT_GOALS]]
    if len(order) > PROMPT_GOALS:
        lines.append(f"(+{len(order) - PROMPT_GOALS} more open goals)")
    return head + "\n" + "\n".join(lines)


def summary(org) -> dict:
    live = [g for g in _goals(org) if g["status"] != "dropped"]
    return {"met": sum(1 for g in live if g["status"] == "met"), "total": len(live),
            "overdue": sum(1 for g in live if overdue(g))}


# ------------------------------------------------------------------ proposals from leaders
def _open_proposals(org) -> dict:
    props = getattr(org, "goal_proposals", None) or {}
    return {qid: p for qid, p in props.items()
            if (q := org.questions.get(qid)) is not None and q.status == "open"}


def propose(org, by: str, text: str, metric: str = "", due: str = "", why: str = ""):
    """A leader suggests a goal: the boss gets a question with A) Add / B) Don't. Returns the question."""
    text = _clean_text(text)
    unit, target = parse_metric(metric)
    due = parse_due(due)
    for g in org.goals:
        if g["text"].lower() == text.lower() and g["status"] != "dropped":
            raise _err(f"That goal already exists ({g['id']}). Report progress with update_goal.")
    waiting = _open_proposals(org)
    org.goal_proposals = dict(waiting)   # forget proposals whose question was withdrawn or expired
    for qid, p in waiting.items():
        if p["text"].lower() == text.lower():
            raise _err(f"That goal is already waiting for the boss ({qid}).")
    if len(waiting) >= MAX_PROPOSALS:
        raise _err(f"{MAX_PROPOSALS} goal proposals are already waiting for the boss. Wait for answers first.")
    target_s = f"{_fmt(target)} {unit}".strip() if target is not None else unit
    bits = [x for x in (f"Target: {target_s}" if target_s else "", f"due {due}" if due else "") if x]
    lines = [f"{PROPOSAL_HEAD} {text}"]
    if bits:
        lines.append(" · ".join(bits))
    why = redact(" ".join(str(why or "").split()))
    if why:
        lines.append(f"Why: {why}")
    lines += ["A) Add it to the business goals", "B) Don't add it"]
    q = org.ask(by, "\n".join(lines), to_id="human", fixed=True)
    org.goal_proposals[q.id] = {"text": text, "metric": unit, "target": target, "due": due, "by": by, "ts": time.time()}
    org._dirty = True
    return q


def verdict(answer: str) -> str:
    """add | skip | other. Only a plain A or yes adds the goal; anything else is passed back to the proposer."""
    a = (answer or "").strip()
    if key := picked(a, {"A": "Add it to the business goals", "B": "Don't add it"}) or picked(a, {"A": "Add it to the eval set"}):
        return "add" if key == "A" else "skip"
    if re.fullmatch(r"(?i)(yes|yep|ok|okay|add|add it|approve|approved|sure)[.!]*", a):
        return "add"
    if re.fullmatch(r"(?i)(no|nope|don['\u2019]?t|don['\u2019]?t add( it)?|do not add( it)?|skip|reject)[.!]*", a):
        return "skip"
    return "other"


def on_answer(org, q) -> bool:
    """The boss answered a goal proposal. Returns True when it was one (handled here)."""
    props = getattr(org, "goal_proposals", None) or {}
    p = props.pop(q.id, None)
    if p is None:
        return False
    org._dirty = True
    kind = verdict(q.answer)
    by = p.get("by") or ""
    if kind == "add":
        try:
            g = add(org, p["text"], metric=p.get("metric") or "", target=p.get("target"), due=p.get("due") or "",
                    by="human", source=f"proposed by {org.name_of(by)}")
            text = f"The boss added your proposed goal {g['id']} \"{g['text']}\". Steer by it and report progress with update_goal."
        except Exception as e:
            text = f"The boss said yes to your proposed goal \"{p['text']}\", but it couldn't be added: {e}"
    elif kind == "skip":
        text = f"The boss said don't add your proposed goal \"{p['text']}\". Don't propose it again."
    else:
        text = (f"The boss answered your proposed goal \"{p['text']}\" (not added): {q.answer[:500]}. "
                "If they want a changed goal, propose that version.")
    if by in org.agents:
        org.notify(by, {"kind": "answer", "ref": q.id, "text": text})
    return True
