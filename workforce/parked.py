"""Parked tasks: work that must wait (for the boss, another task, or until the leader says) is neither done nor failed.

It stays "blocked" with what it waits for. It resumes by itself once the tasks and questions it named are done and
answered; when that can't happen, or nothing it named is on its way, whoever assigned it is reminded once."""
from __future__ import annotations

import re
import time

# First line of a result, from the finish tool's waiting_for or written by an agent that has no tools.
_MARK = re.compile(r"\W{0,4}WAITING FOR:[ \t]*(.+)")
_ID = re.compile(r"\b(?:tk|q)_[0-9a-f]{6}\b")
HOW = ("If the work has to wait (for the boss, another task, or you were told to pause), don't report it done or "
       "failed: start your summary with a line `WAITING FOR: <task or question ids, or what must happen>`.")


_NOTHING = {"", "none", "n/a", "na", "nothing", "no", "-"}     # a form filled in, not a wait


def _wait(text: str) -> str:
    text = str(text or "").strip().strip(" *`\"'").strip()
    return "" if text.rstrip(".").lower() in _NOTHING else text[:300]


def waits(result: str) -> str:
    m = _MARK.match((result or "").lstrip())
    return _wait(m.group(1)) if m else ""


def mark(result: str, waiting_for) -> str:
    """The result as complete() reads it, for a tool's waiting_for."""
    return f"WAITING FOR: {w}\n{result}" if (w := _wait(waiting_for)) else result


def note(t) -> str:
    """What the next person needs to know about a parked task; "" when it isn't parked."""
    if not (t.open and t.waiting_for):
        return ""
    return f"This was parked, waiting for {t.waiting_for}. The report then:\n{t.result[:1500]}"


def stalled(t) -> bool:
    """Parked and already reminded about: nobody is moving it, so it no longer keeps its request looking busy."""
    return t.status == "blocked" and bool(t.waiting_for) and t.reminded


def report(t) -> str:
    """What a parked task had to say besides what it waits for; "" when nothing, or it isn't parked."""
    if not note(t):
        return ""
    text = t.result.lstrip()
    return (text.partition("\n")[2] if waits(text) else text).strip()


def naming(org, d) -> str:
    """For a leader about to close a request: what is still parked under it."""
    left = [t for t in org.tasks.values() if t.directive_id == d.id and note(t)]
    return ("\nNot done: these are still parked, and closing the request cancels them. Resume or settle them first if "
            "they matter:\n" + "\n".join(f"- {t.id} \"{t.title}\", waiting for {t.waiting_for}" for t in left)) if left else ""


def _news(q) -> str:
    """What an answer settled. A check-in's is what was decided, not the words the boss happened to use."""
    c = q.checkin
    if not c:
        return q.answer
    lines = [f"{it['question']} " + (c["settled"].get(str(n)) or f"left open, so the recommended: {it['options'][0]}")
             for n, it in enumerate(c["items"], 1)]
    return "; ".join(lines + ([f"Also: {c['also']}"] if c.get("also") else []))


def _resumer(org, t) -> str:
    """Who to remind: whoever assigned it if they have reassign_task, else the leader above the assignee, else them."""
    def leads(i):
        a = org.agents.get(i or "")
        return bool(a and a.alive and a.kind == "leader" and a.role_tag != "comms")
    a = org.agents.get(t.assignee_id or "")
    up = a.parent_id if a else ""
    return t.assigned_by if leads(t.assigned_by) or not leads(up) else up


def _coming(org, i: str, seen: set) -> str:
    """One awaited id: "arrived", "coming" (someone is on it) or "lost" (it won't happen by itself)."""
    if q := org.questions.get(i):
        if c := q.checkin:     # answered isn't settled: the boss's own words (a "no", a "wait") are read by a leader first
            if c.get("reading") or q.status == "open":
                return "coming"
            return "arrived" if "settled" in c and not c.get("replaced") else "lost"
        return {"answered": "arrived", "open": "coming"}.get(q.status, "lost")
    t = org.tasks.get(i)
    if not t or i in seen:
        return "lost"
    if t.status == "done":
        return "arrived"
    if not t.open:
        return "lost"
    if t.status == "blocked" and t.waiting_for:     # parked itself: only as good as what it waits for
        ids = _ids(t)
        return "coming" if ids and all(_coming(org, x, seen | {i}) != "lost" for x in ids) else "lost"
    return "coming"


def _ids(t) -> list[str]:
    return [i for i in _ID.findall(t.waiting_for) if i not in (t.id, t.parent_task_id)]


def park(org, t, result: str, waiting_for: str):
    t.status, t.result, t.waiting_for, t.reminded = "blocked", result, waiting_for, False
    t.infra = t.infra_service = ""
    t.blocked_ts = t.updated_ts = time.time()
    a = org.agents.get(t.assignee_id or "")
    if a:
        if a.current_task_id == t.id:
            a.current_task_id = None
        if t.id in a.queue:
            a.queue.remove(t.id)
        org.log(a, "system", f"PARKED {t.id} \"{t.title}\": waiting for {waiting_for}")
        org.emit_agent(a)
    org.emit_task(t)
    # Quiet: nothing to do yet, and waking the leader would only spend tokens.
    org.notify(t.assigned_by, {"kind": "task_blocked", "ref": t.id, "from": t.assignee_id or "system", "text":
        f"{org.name_of(t.assignee_id)} parked {t.id} \"{t.title}\" (not done, not failed), waiting for {waiting_for}."
        f"\nTheir report:\n{result}"}, wake=False)
    return t


def check(org, t, now: float) -> bool:
    """Resume a parked task whose wait is over, or send one reminder. True when it resumed."""
    d = org.directives.get(t.directive_id or "")
    if d and d.status != "open":      # nobody wants it any more
        by = t.assigned_by if org._is_comms(t.assigned_by) else "system"     # as its assigner, the Chief isn't woken
        org.cancel_task(t.id, by=by, reason="The request it belongs to was closed")
        org.notify(t.assigned_by, {"kind": "task_blocked", "ref": t.id, "from": t.assignee_id or "system", "text":
            f"{t.id} \"{t.title}\" was parked, waiting for {t.waiting_for}. Its request was closed, so it is cancelled, "
            f"not done."}, wake=False)
        return False
    ids = _ids(t)
    states = [_coming(org, i, {t.id}) for i in ids]
    # Already there when it was parked: that can't be what will move it, so it isn't resumed (it would park again).
    fresh = any((x.checkin.get("at") if x.checkin else x.closed_ts) > t.blocked_ts if (x := org.questions.get(i))
                else org.tasks[i].updated_ts > t.blocked_ts
                for i, s in zip(ids, states) if s == "arrived")
    a = org.agents.get(t.assignee_id or "")
    if ids and all(s == "arrived" for s in states) and fresh and a and a.alive:
        news = "\n".join(f"- {i}: " + (_news(q) if (q := org.questions.get(i)) else org.tasks[i].result)[:1500] for i in ids)
        news = (f"You parked this waiting for {t.waiting_for}. It has arrived:\n{news}\nYour report then:\n"
                f"{t.result[:1500]}\nCheck the workspace for partial work and continue.")
        t.handoff_notes = news + ("\n\n" + t.handoff_notes if t.handoff_notes else "")     # first: prompts clip the end
        org.log(a, "system", f"Resuming {t.id}: what it waited for has arrived.")
        org._deliver(t, a)
        return True
    if t.reminded:
        return False
    stuck = "lost" in states or (ids and all(s == "arrived" for s in states))     # waiting longer won't help
    if not stuck and (ids and all(s != "lost" for s in states)
                      or now - t.blocked_ts < float(org.cfg["limits"].get("park_remind_s", 7200))):
        return False
    t.reminded, org._dirty = True, True
    to, who = _resumer(org, t), org.name_of(t.assignee_id)
    a = org.agents.get(to or "")
    if a and a.alive and a.role_tag == "comms":
        how = "Tell the boss with report_to_boss and ask what they want done."
    elif a and a.alive:
        how = (f"If it can go on, reassign_task it to {who} (or someone else); if the boss has to decide, ask them; "
               f"if it's no longer wanted, cancel_task it.")
    else:     # the boss: no way to move an existing task, only to cancel it and give a new one
        how = f"If it can go on, cancel it on the task board and give {who} a new task saying what to do."
    org.notify(to, {"kind": "task_blocked", "ref": t.id, "from": t.assignee_id or "system", "text":
        f"Reminder (only this once): {t.id} \"{t.title}\" is still parked, waiting for {t.waiting_for}. It won't resume by "
        f"itself{'' if not stuck else ' (what it named has failed, gone or already arrived)'}. {how}"})
    return False
