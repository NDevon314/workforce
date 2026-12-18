"""Plan approval: for a big directive, the leader who owns it writes a short plan and the boss approves it before any
work goes out. It stops a team spending a day on the wrong approach.

- limits.plan_approval: off | big (default) | always. "big" means a directive from the boss longer than
  limits.plan_min_chars (400), or one the boss ticked "Plan first" (plan: true). A ticked box counts even when the
  setting is off: the boss asked for it on that directive.
- A directive to the Chief of Staff gets plan_state "brief": the briefs it forwards from it need the plan, from the
  leader who gets each brief.
- The leader calls submit_plan (3-8 steps, optional risks and cost). The boss gets "Plan for ...: A) Go / B) Change it:
  <note> / C) Stop". Until Go, Org.assign refuses work for the directive, except read-only research tasks
  (research_only=true, at most MAX_RESEARCH open at once) that help write the plan.
- A) Go unlocks the directive and keeps the plan on it (shown in its task tree). B) sends the boss's note back; the
  leader revises and submits again. C) closes the directive as stopped.

The state lives on the Directive (plan_state, plan) and the question (plan_for), so it survives a restart.
"""
from __future__ import annotations

import re
import time

from .secrets import redact

MODES = ("off", "big", "always")
PLAN_HEAD = "Plan for"
MIN_STEPS, MAX_STEPS = 3, 8
MAX_STEP = 160
MAX_RESEARCH = 2                 # research tasks open at once for a directive whose plan isn't approved yet
WAITING = ("needed", "pending", "changes")   # no work goes out in these states
OPTIONS = ["A) Go", "B) Change it: <your note>", "C) Stop"]


def _err(msg: str) -> Exception:
    from .org import OrgError
    return OrgError(msg)


def norm_mode(value) -> str | None:
    """off | big | always, or None when it's none of them. YAML reads a bare `off` as False."""
    if value is False or value is None:
        return "off"
    if value is True:
        return "big"
    m = str(value).strip().lower()
    return m if m in MODES else None


def mode(org) -> str:
    return norm_mode(org.cfg["limits"].get("plan_approval", "big")) or "big"


def min_chars(org) -> int:
    return int(org.cfg["limits"].get("plan_min_chars", 400) or 400)


def initial_state(org, text: str, by: str, plan_first: bool, origin=None, to_comms: bool = False) -> str:
    """The plan_state a new directive starts in."""
    if by == "human":
        m = mode(org)
        need = plan_first or m == "always" or (m == "big" and len((text or "").strip()) > min_chars(org))
    else:   # a brief the Chief of Staff wrote from a boss directive that needs a plan
        need = bool(origin is not None and origin.plan_state in ("brief", *WAITING))
    if not need:
        return ""
    return "brief" if to_comms else "needed"


def state(org, d) -> str:
    """The directive's plan state, with a pending plan whose question is gone (withdrawn, expired) back to needed."""
    st = getattr(d, "plan_state", "") or ""
    if st == "pending":
        q = org.questions.get((d.plan or {}).get("qid") or "")
        if not q or q.status != "open":
            return "needed"
    return st


def waiting(org, d) -> bool:
    return d is not None and d.status == "open" and state(org, d) in WAITING


def pending(org, d) -> bool:
    return d is not None and d.status == "open" and state(org, d) == "pending"


def gate(org, d, research_only: bool) -> None:
    """Org.assign calls this before work goes out for directive d. Raises when the plan isn't approved yet."""
    if not waiting(org, d):
        return
    st = state(org, d)
    if research_only:
        open_research = sum(1 for t in org.tasks.values() if t.open and t.directive_id == d.id and t.research_only)
        if open_research >= MAX_RESEARCH:
            raise _err(f"{open_research} research tasks for {d.id} are already open. Wait for them, then submit_plan.")
        return
    tail = " Only read-only research (research_only=true) can go out meanwhile."
    if st == "pending":
        raise _err(f"Your plan for {d.id} is waiting for the boss ({d.plan.get('qid')}). Wait for their Go before "
                   f"handing out work: you'll get their answer as an event.{tail}")
    if st == "changes":
        raise _err(f"The boss asked for changes to your plan for {d.id}: {d.plan.get('note') or '(no note)'}. "
                   f"Revise it and call submit_plan again; work goes out after their Go.{tail}")
    raise _err(f"Directive {d.id} needs a plan the boss approves first. Call submit_plan (3-8 short steps: who does "
               f"what, what gets built), then wait for the boss's Go.{tail}")


# ------------------------------------------------------------------ prompt lines (kept short: local models)
def directive_note(org, d) -> str:
    """One line for a leader's briefing under an open directive, or ""."""
    st = state(org, d)
    if st == "needed":
        return "  Plan first: submit_plan, then wait for the boss's Go."
    if st == "pending":
        return f"  Plan sent ({d.plan.get('qid')}): wait for the boss's Go before assigning work."
    if st == "changes":
        return f"  Boss wants plan changes: {(d.plan.get('note') or '')[:300]}. Revise, then submit_plan again."
    if st == "approved" and d.plan.get("steps"):
        return "  Approved plan: " + "; ".join(d.plan["steps"])[:500]
    return ""


def stall_note(org, a, d) -> str:
    st = state(org, d)
    if st not in ("needed", "changes"):
        return ""
    why = f" The boss's note: {(d.plan.get('note') or '')[:300]}." if st == "changes" else ""
    return (f"SYSTEM CHECK: directive {d.id} needs a plan the boss approves before work goes out.{why} Call "
            f"submit_plan now (3-8 short steps). Don't end your turn without it.\nDirective {d.id}: {d.text[:600]}")


# ------------------------------------------------------------------ submitting
def clean_steps(steps) -> list[str]:
    if isinstance(steps, str):
        steps = steps.splitlines()
    out = []
    for s in steps or []:
        s = re.sub(r"^\s*(?:[-*•]|\d+[.)]|step\s*\d+\s*[:.)-])\s*", "", " ".join(str(s or "").split()), flags=re.I)
        if s:
            out.append(redact(s[:MAX_STEP]))
    if not MIN_STEPS <= len(out) <= MAX_STEPS:
        raise _err(f"A plan is {MIN_STEPS}-{MAX_STEPS} short steps (you gave {len(out)}). Each: who does what, and "
                   "what gets built, e.g. 'Designer: 3 cover mockups in art/covers/'.")
    return out


def _pick(org, by: str, directive_id: str):
    did = str(directive_id or "").strip()
    if did:
        d = org.directives.get(did)
        if not d:
            raise _err(f"No directive {did}")
        return d
    mine = [d for d in org.directives.values() if d.to_id == by and d.status == "open" and state(org, d) in WAITING]
    if len(mine) == 1:
        return mine[0]
    raise _err("Give directive_id: the directive this plan is for." if mine else
               "None of your open directives needs a plan.")


def _short(text: str, n: int = 90) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n - 1].rsplit(" ", 1)[0] + "…"


def submit(org, by: str, directive_id: str = "", steps=None, risks: str = "", cost_estimate: str = ""):
    """A leader's plan for a directive: asks the boss A) Go / B) Change it / C) Stop. Returns the question."""
    d = _pick(org, by, directive_id)
    if d.to_id != by:
        raise _err(f"Directive {d.id} isn't yours to plan; {org.name_of(d.to_id)} owns it.")
    if d.status != "open":
        raise _err(f"Directive {d.id} is already {d.status}.")
    st = state(org, d)
    if st == "approved":
        raise _err(f"The boss already approved your plan for {d.id}. Go ahead and assign the work.")
    if st not in WAITING:
        raise _err(f"Directive {d.id} doesn't need a plan. Go ahead and assign the work.")
    clean = clean_steps(steps)
    risks = redact(" ".join(str(risks or "").split()))[:300]
    cost = redact(" ".join(str(cost_estimate or "").split()))[:120]
    old = org.questions.get((d.plan or {}).get("qid") or "")
    if old and old.status == "open":   # a revision before the boss answered: one card, the newest
        org.withdraw_question(old.id, by="system", reason="replaced by a revised plan")
    origin = org.directives.get(d.origin_id or "")
    lines = [f"{PLAN_HEAD} \"{_short(origin.text if origin else d.text)}\" ({d.id}):"]
    lines += [f"- {s}" for s in clean]
    if risks:
        lines.append(f"Risks: {risks}")
    if cost:
        lines.append(f"Cost: {cost}")
    lines += OPTIONS
    q = org.ask(by, "\n".join(lines), to_id="human", plan_for=d.id)
    version = int((d.plan or {}).get("version") or 0) + 1
    d.plan = {"steps": clean, "risks": risks, "cost_estimate": cost, "by": by, "ts": time.time(), "version": version,
              "qid": q.id, "note": (d.plan or {}).get("note", "") if st == "changes" else ""}
    d.plan_state = "pending"
    org.audit(by, "plan_submit", d.id, {"question_id": q.id, "version": version, "steps": clean, "risks": risks,
                                        "cost_estimate": cost})
    if by in org.agents:
        org.log(org.agents[by], "system", f"Submitted plan v{version} for {d.id}; waiting for the boss ({q.id}).")
    _changed(org, d)
    return q


def _changed(org, d) -> None:
    org.bus.emit("directive", d.to_dict())
    org._dirty = True


# ------------------------------------------------------------------ the boss's answer
_OPT = re.compile(r"^\s*\(?([abc])\s*(?:[).:\-\u2013\u2014]|$)", re.I)
_B_PREFIX = re.compile(r"^\s*\(?b\s*(?:[).:\-\u2013\u2014]\s*|$)", re.I)
_CHANGE_PREFIX = re.compile(r"^\s*change(?: it)?\s*(?:[:\-\u2013\u2014]\s*|$)|^\s*change it\s+", re.I)


def verdict(answer: str) -> tuple[str, str]:
    """(go | change | stop, note). A plain A / go / yes approves and C / stop stops; anything else is a change request,
    with the boss's words as the note."""
    a = (answer or "").strip()
    m = _OPT.match(a)
    if m and m.group(1).lower() == "a":
        return "go", ""
    if m and m.group(1).lower() == "c":
        return "stop", ""
    if not m:
        if re.fullmatch(r"(?i)(a\)? ?go|go|go ahead|yes|yep|ok|okay|approve|approved|sure|lgtm|do it)[.!]*", a):
            return "go", ""
        if re.fullmatch(r"(?i)(stop|stop it|cancel|cancel it|drop it|abort)[.!]*", a):
            return "stop", ""
    note = _CHANGE_PREFIX.sub("", _B_PREFIX.sub("", a, count=1), count=1).strip()
    if note.lower() in ("<your note>", "your note"):
        note = ""
    return "change", note[:1000]


def on_answer(org, q) -> bool:
    """The boss answered a plan question. Returns True when it was one (handled here)."""
    did = getattr(q, "plan_for", "") or ""
    d = org.directives.get(did) if did else None
    if d is None or (d.plan or {}).get("qid") != q.id:
        return False
    kind, note = verdict(q.answer)
    leader = d.plan.get("by") or d.to_id
    d.plan["answered_ts"] = time.time()
    if d.status != "open":
        org.audit("human", "plan_answer", d.id, {"question_id": q.id, "verdict": kind, "note": note,
                                                 "skipped": f"directive already {d.status}"})
        return True
    if kind == "go":
        d.plan_state, d.plan["note"] = "approved", ""
        text = (f"The boss approved your plan for {d.id} (Go). Hand out the work now, following it:\n"
                + "\n".join(f"- {s}" for s in d.plan.get("steps") or []))
    elif kind == "change":
        d.plan_state, d.plan["note"] = "changes", note
        text = (f"The boss wants changes to your plan for {d.id}: {note or '(no note given: simplify it)'}\n"
                "Revise it and call submit_plan again. No work goes out until the boss says Go.")
    else:
        d.plan_state = "stopped"
        text = f"The boss stopped directive {d.id} at the plan stage. Drop it: no work or report is needed."
    org.audit("human", "plan_answer", d.id, {"question_id": q.id, "verdict": kind, "note": note,
                                             "version": d.plan.get("version")})
    if kind == "stop":
        _stop(org, d)
    if leader in org.agents:
        org.notify(leader, {"kind": "plan", "ref": d.id, "text": text})
    _changed(org, d)
    return True


def _stop(org, d) -> None:
    for t in [t for t in org.tasks.values() if t.open and t.directive_id == d.id]:
        if not t.open:
            continue   # already cancelled with its parent
        org.cancel_task(t.id, by="human", reason="The boss stopped this directive at the plan stage")
    org._close_directive(d, "human")
    origin = org.directives.get(d.origin_id or "")
    if origin and origin.status == "open":
        others = [b for b in org.directives.values() if b.origin_id == origin.id and b.id != d.id and b.status == "open"]
        if not others:
            origin.plan_state = "stopped"
            org._close_directive(origin, "human")
        comms = org.agents.get(origin.to_id)
        if comms and comms.alive:
            org.notify(comms.id, {"kind": "fyi", "ref": origin.id, "text":
                f"FYI: the boss stopped brief {d.id} (from {origin.id}) at the plan stage. "
                + ("The request is closed; nothing to report." if not others else "Its other briefs carry on.")},
                       wake=False)


# ------------------------------------------------------------------ dashboard
def view(org, did: str) -> dict | None:
    """The plan to show for a directive: its own, or else its newest brief's (a boss directive the Chief of Staff
    passed on). None when no plan is involved."""
    d = org.directives.get(did)
    if not d:
        return None
    cands = [d] + sorted((b for b in org.directives.values() if b.origin_id == did), key=lambda b: b.ts, reverse=True)
    for x in cands:
        st = state(org, x)
        if st and st != "brief":
            p = dict(x.plan or {})
            return {"directive_id": x.id, "state": st, "steps": p.get("steps") or [], "risks": p.get("risks", ""),
                    "cost_estimate": p.get("cost_estimate", ""), "note": p.get("note", ""),
                    "version": p.get("version", 0), "question_id": p.get("qid", ""),
                    "by": p.get("by") or x.to_id, "by_name": org.name_of(p.get("by") or x.to_id),
                    "ts": p.get("ts"), "answered_ts": p.get("answered_ts")}
    return None
