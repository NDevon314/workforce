"""Improvement plans: the normal path before anyone is fired for their work.

When an agent keeps failing its own tasks while its health is in the red (below `limits.pip_health_below`, 50), for
`limits.pip_after_failures` (3) tasks in a row, Workforce opens a plan by itself: coaching notes saying what went
wrong are added to theirs, their leader is told, and the feed says so. Their next `limits.pip_test_tasks` (3) tasks
are the test. Most of them succeed: the plan closes and the feed congratulates them. Too many fail: their leader is
told to replace them, with a ready-made fire call on a stronger tier (done automatically only when
`limits.auto_replace_after_pip` is on).

Failures that aren't the agent's fault don't count: infrastructure (Ollama/ComfyUI down, the GPU, the rate limit),
unclear instructions, and missing input files or permissions."""
from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING

from .recovery import ESCALATE_KINDS, stronger_tier, text_kind

if TYPE_CHECKING:
    from .models import Agent, Task
    from .org import Org

BEGIN, END = "[Improvement plan]", "[/Improvement plan]"
_BLOCK = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n*", re.S)
GUIDANCE_MAX = 4000

_GOALS = {
    "format": "Call tools with valid arguments (check each tool's required fields) and always end with the finish tool.",
    "step_limit": "Plan before you start, work in fewer and bigger steps, report progress, and finish before the step limit.",
    "too_hard": "When a task is beyond you, say so early with ask_boss instead of guessing; split big work into parts.",
    "other": "Re-read the brief before you start, check your output against its acceptance criteria, and test what you make.",
}


_WHAT = {
    "format": "a bad tool call or a badly formatted answer",
    "step_limit": "ran out of steps",
    "too_hard": "too hard for them as they worked it",
    "other": "the work didn't meet the brief",
}


def _lim(org: "Org", key: str, default):
    v = org.cfg["limits"].get(key, default)
    return default if v is None else v


def strip_block(guidance: str) -> str:
    """Coaching notes without the improvement-plan section Workforce added (a replacement doesn't inherit it)."""
    return _BLOCK.sub("", guidance or "").strip()


def health(org: "Org", a: "Agent") -> float | None:
    from .metrics import Metrics
    return Metrics(org).agent_metrics(a)["health"]


def _counted(t: "Task") -> bool:
    """Whether this outcome is the agent's own: not infrastructure, not an unclear brief, not a missing input."""
    if t.infra:
        return False
    return not any(r.get("action") == "escalate" and r.get("kind") in ESCALATE_KINDS for r in t.recovery)


def after_task(org: "Org", a: "Agent", t: "Task", ok: bool) -> None:
    """Called by Org.complete once a task's outcome is final (done or failed, not blocked, not being retried)."""
    if not a.alive or a.role_tag in ("comms", "temp") or not _counted(t):   # temp: wide research staff, let go soon
        return
    if a.pip and a.pip.get("status", "active") == "active":
        _test(org, a, t, ok)
        return
    if a.pip:          # a failed plan waiting for the leader's decision
        return
    if ok:
        a.pip_streak = 0
        return
    h = health(org, a)
    thr = float(_lim(org, "pip_health_below", 50))
    if h is None or h >= thr:
        return
    a.pip_streak += 1
    if a.pip_streak >= int(_lim(org, "pip_after_failures", 3)):
        open_plan(org, a, f"health {round(h)} (below {thr:g}) and {a.pip_streak} failed tasks in a row")


def _failed_tasks(org: "Org", a: "Agent", n: int = 5) -> list["Task"]:
    out = []
    for tid in reversed(a.task_history):
        t = org.tasks.get(tid)
        if t and t.assignee_id == a.id and t.status == "failed" and _counted(t):
            out.append(t)
            if len(out) >= n:
                break
    return list(reversed(out))


def open_plan(org: "Org", a: "Agent", reason: str, by: str = "system") -> dict:
    k = max(1, int(_lim(org, "pip_test_tasks", 3)))
    failed = _failed_tasks(org, a)
    went_wrong, kinds = [], []
    for t in failed:
        kind = text_kind(t.result)
        kind = kind if kind in _GOALS else "other"
        kinds.append(kind)
        # The kind of failure and the title only: a failed task's own output never goes into coaching notes (it would
        # read as instructions every time they work).
        went_wrong.append(f"- {t.id} \"{' '.join(t.title.split())[:120]}\": {_WHAT[kind]}")
    goals = [_GOALS[x] for x in dict.fromkeys(kinds or ["other"])]
    need = k // 2 + 1
    goals.append(f"Succeed at {need} of your next {k} tasks.")
    a.pip = {"started_ts": time.time(), "reason": reason, "goals": goals, "until_tasks": k, "status": "active",
             "results": [], "by": by, "leader_id": a.parent_id}
    a.pip_streak = 0
    notes = (f"{BEGIN} You're on an improvement plan ({reason}). Your next {k} tasks are the test: "
             f"{need} of them must succeed.\nWhat went wrong:\n" + ("\n".join(went_wrong) or "- repeated failures")
             + "\nGoals:\n" + "\n".join(f"- {g}" for g in goals) + f"\n{END}")
    before = a.guidance
    base = strip_block(a.guidance)
    keep = max(0, GUIDANCE_MAX - len(notes) - 2)
    a.guidance = ((base[-keep:] + "\n\n") if base and keep else "") + notes      # appended: their own notes stay
    org.audit(by, "pip_open", a.id, {"reason": reason, "goals": goals, "until_tasks": k, "guidance_before": before})
    org.log(a, "note", f"Put on an improvement plan: {reason}.")
    rt = org.runtimes.get(a.id)
    if a.kind == "worker" and rt:
        rt.pending_notes.append(notes)
    org.emit_agent(a)
    if a.parent_id:       # a top leader's leader is the boss, who reads the feed line below
        org.notify(a.parent_id, {"kind": "alert", "ref": a.id, "text":
               f"IMPROVEMENT PLAN: {a.name} ({a.id}, {a.title}, tier {a.tier}) is on an improvement plan: {reason}. "
               f"Workforce added coaching notes on what went wrong. Their next {k} tasks are the test ({need} must "
               f"succeed). Keep giving them work, and coach them if you can add something specific. Don't fire them "
               f"while the plan runs."}, wake=False)
    org._feed("hr", f"{a.name} ({a.title}) is on an improvement plan: {reason}. Their next {k} tasks are the test.",
              from_id="system")
    return a.pip


def _test(org: "Org", a: "Agent", t: "Task", ok: bool) -> None:
    p = a.pip
    if any(r["task_id"] == t.id for r in p["results"]):
        return
    p["results"].append({"task_id": t.id, "ok": bool(ok), "ts": time.time()})
    k = int(p.get("until_tasks") or 3)
    need = k // 2 + 1
    wins = sum(1 for r in p["results"] if r["ok"])
    losses = len(p["results"]) - wins
    org.emit_agent(a)
    if wins >= need:
        close_plan(org, a, passed=True)
    elif losses > k - need:
        close_plan(org, a, passed=False)


def suggestion(org: "Org", a: "Agent") -> tuple[str, str | None]:
    up = stronger_tier(org.cfg, a.tier, a.kind)
    call = (f'fire(agent_id="{a.id}", reason="Failed their improvement plan", replace=true'
            + (f', new_tier="{up}")' if up else ")"))
    return call, up


def close_plan(org: "Org", a: "Agent", passed: bool) -> None:
    p = a.pip
    wins = sum(1 for r in p["results"] if r["ok"])
    score = f"{wins} of {len(p['results'])} test tasks succeeded"
    if passed:
        a.pip = None
        a.pip_streak = 0
        a.guidance = strip_block(a.guidance)
        org.audit("system", "pip_passed", a.id, {"score": score, "started_ts": p["started_ts"]})
        org.log(a, "note", f"Passed the improvement plan: {score}.")
        org.emit_agent(a)
        if a.parent_id:
            org.notify(a.parent_id, {"kind": "message", "ref": a.id,
                       "text": f"{a.name} passed their improvement plan ({score}). The plan is closed."}, wake=False)
        org._feed("hr", f"Well done, {a.name}! They passed their improvement plan: {score}.", from_id="system")
        return
    call, up = suggestion(org, a)
    p.update(status="failed", failed_ts=time.time(), suggestion=call)
    org.audit("system", "pip_failed", a.id, {"score": score, "suggestion": call})
    org.log(a, "note", f"Failed the improvement plan: {score}.")
    org.emit_agent(a)
    tier_note = f"a stronger tier ({up})" if up else "the same tier (no stronger tier is set up)"
    auto = bool(org.cfg["limits"].get("auto_replace_after_pip"))
    text = (f"IMPROVEMENT PLAN FAILED: {a.name} ({a.id}, {a.title}, tier {a.tier}): {score}. Replace them on "
            f"{tier_note}. Ready to run: {call}")
    if auto:
        org._feed("hr", f"{a.name} ({a.title}) failed their improvement plan: {score}. Replacing them on {tier_note}.",
                  from_id="system")
        _later(_auto_fire, org, a.id, score, up, text)
        return
    if a.parent_id:
        org._feed("hr", f"{a.name} ({a.title}) failed their improvement plan: {score}. {org.name_of(a.parent_id)} "
                        f"should replace them on {tier_note}.", from_id="system")
    org.notify(a.parent_id or "human", {"kind": "alert", "ref": a.id, "text": text})


def _later(fn, *args) -> None:
    """Run after the current step: the plan can fail inside the worker's own run, which firing would stop."""
    try:
        asyncio.get_running_loop().call_soon(fn, *args)
    except RuntimeError:
        fn(*args)


def _auto_fire(org: "Org", agent_id: str, score: str, up: str | None, text: str) -> None:
    from .org import OrgError
    a = org.agents.get(agent_id)
    if not a or not a.alive:
        return
    try:
        org.fire(a.id, by="system", reason=f"Failed their improvement plan ({score})", replace=True, new_tier=up)
    except OrgError as e:
        org.notify(a.parent_id or "human", {"kind": "alert", "ref": a.id,
                   "text": text + f"\n(Automatic replacement didn't work: {e})"})


def fire_note(org: "Org", a: "Agent") -> str:
    """For the fire tool's result when a leader fires someone who isn't on an improvement plan."""
    if a.pip:
        return ""
    n = int(_lim(org, "pip_after_failures", 3))
    k = int(_lim(org, "pip_test_tasks", 3))
    return (f" Note: {a.name} wasn't on an improvement plan. For performance problems the normal path is a plan "
            f"first: Workforce opens one by itself after {n} failed tasks in a row with health in the red, adds "
            f"coaching notes, and gives them {k} tasks to recover. Next time coach them and let the plan run, unless "
            f"the problem is serious (stuck for good, wrong role, harmful work).")


def review_line(a: "Agent") -> str:
    if not a.pip:
        return ""
    p = a.pip
    wins = sum(1 for r in p.get("results", []) if r["ok"])
    if p.get("status") == "failed":
        return f", FAILED their improvement plan (suggested: {p.get('suggestion', 'replace them')})"
    return f", on an improvement plan ({wins} of {len(p.get('results', []))} test tasks passed, {p.get('until_tasks')} in all)"
