"""Scheduled routines: recurring tasks. On its schedule a routine gives its assignee a fresh task, exactly as the leader
(or the boss) who set it up would with assign_task. A run is skipped while the previous run's task is still open, and
runs missed while Workforce was off are skipped, not caught up.

Schedules (local time, no cron needed):
  daily HH:MM · weekdays HH:MM · weekly <mon..sun> HH:MM · every N hours · every N minutes (at least 15)
  manual: never on a clock; only "Run now" or its webhook (webhooks.py) gives the task out
"""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import fields
from datetime import datetime, timedelta

from . import errorlog, roadmaps
from .models import PAUSED, Routine, Task, new_id
from .org import OrgError

CHECK_S = 60                 # how often the loop looks for due routines
MISSED_GRACE_S = 30 * 60     # a run more than this late (Workforce was off, the PC slept) is skipped, not caught up
MIN_EVERY_MINUTES = 15
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
EXAMPLES = ["daily 09:00", "weekdays 08:30", "weekly mon 10:00", "every 4 hours", "every 30 minutes", "manual"]
MANUAL = "manual"
_MANUAL_WORDS = {"manual", "manually", "never", "on demand", "webhook", "webhook only", "by webhook", "on webhook", "none"}
_DAY_NAMES = {**{d: i for i, d in enumerate(DAYS)},
              **{n: i for i, n in enumerate(["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"])},
              "tues": 1, "wednes": 2, "thur": 3, "thurs": 3}


class ScheduleError(OrgError):
    pass


def _bad(text: str) -> ScheduleError:
    return ScheduleError(f"Can't read the schedule '{text}'. Use one of: {', '.join(EXAMPLES)} (24-hour local time; "
                         f"'every' at least {MIN_EVERY_MINUTES} minutes).")


def _clock(s: str, text: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?", s)
    if not m:
        raise _bad(text)
    hh, mm = int(m.group(1)), int(m.group(2) or 0)
    if hh > 23 or mm > 59:
        raise _bad(text)
    return hh, mm


def parse_schedule(text: str) -> dict:
    """Read a schedule. Returns {"kind": daily|weekdays|weekly|every, ...}; raises ScheduleError when it can't."""
    raw = str(text or "")
    s = re.sub(r"\s+", " ", raw.strip().lower().replace(",", " "))
    if s in _MANUAL_WORDS:
        return {"kind": MANUAL}
    s = re.sub(r"\b(at|on)\b ?", "", s).strip()
    s = re.sub(r"^every day\b", "daily", s)
    s = re.sub(r"^(every weekday|weekdays?)\b", "weekdays", s)
    m = re.fullmatch(r"(daily|weekdays) (\S+)", s)
    if m:
        hh, mm = _clock(m.group(2), raw)
        return {"kind": m.group(1), "hh": hh, "mm": mm}
    m = re.fullmatch(r"(?:weekly|every) ([a-z]+?)s? (\S+)", s)
    if m and m.group(1) in _DAY_NAMES:
        hh, mm = _clock(m.group(2), raw)
        return {"kind": "weekly", "dow": _DAY_NAMES[m.group(1)], "hh": hh, "mm": mm}
    m = re.fullmatch(r"every (?:(\d+) ?)?(hours?|hrs?|h|minutes?|mins?|m)", s)
    if m:
        n = int(m.group(1) or 1)
        minutes = n * 60 if m.group(2).startswith("h") else n
        if minutes < MIN_EVERY_MINUTES:
            raise ScheduleError(f"'{raw}' is too often: routines run at most every {MIN_EVERY_MINUTES} minutes.")
        return {"kind": "every", "minutes": minutes}
    raise _bad(raw)


def normalize(text: str) -> str:
    """The schedule in its standard spelling ("daily 09:00", "every 2 hours")."""
    p = parse_schedule(text)
    if p["kind"] == MANUAL:
        return MANUAL
    at = f"{p.get('hh', 0):02d}:{p.get('mm', 0):02d}"
    if p["kind"] in ("daily", "weekdays"):
        return f"{p['kind']} {at}"
    if p["kind"] == "weekly":
        return f"weekly {DAYS[p['dow']]} {at}"
    mins = p["minutes"]
    if mins % 60 == 0:
        h = mins // 60
        return f"every {h} hour{'s' if h != 1 else ''}"
    return f"every {mins} minutes"


def next_run(schedule: str, after_ts: float) -> float | None:
    """The first time strictly after `after_ts` (epoch seconds) that the schedule is due, in local time.
    None for a manual routine (it never comes due on its own)."""
    p = parse_schedule(schedule)
    if p["kind"] == MANUAL:
        return None
    if p["kind"] == "every":
        return after_ts + p["minutes"] * 60
    after = datetime.fromtimestamp(after_ts)
    day = after.replace(hour=p["hh"], minute=p["mm"], second=0, microsecond=0)
    for _ in range(9):
        ok = (p["kind"] == "daily" or (p["kind"] == "weekdays" and day.weekday() < 5)
              or (p["kind"] == "weekly" and day.weekday() == p["dow"]))
        if ok and day.timestamp() > after_ts:
            return day.timestamp()
        # step a calendar day, keeping the wall-clock time (correct across daylight-saving changes)
        day = datetime.combine(day.date() + timedelta(days=1), day.time())
    raise AssertionError("unreachable: every schedule is due within 8 days")


# ---------------------------------------------------------------- state
def load(saved: list | None) -> dict[str, Routine]:
    names = {f.name for f in fields(Routine)}
    out = {}
    for d in saved or []:
        r = Routine(**{k: v for k, v in d.items() if k in names})
        out[r.id] = r
    return out


def changed(org) -> None:
    org.bus.emit("routines", {"list": [r.to_dict() for r in org.routines.values()]})
    org._dirty = True


def get(org, rid: str) -> Routine:
    r = org.routines.get(rid)
    if not r:
        raise OrgError(f"No routine {rid}")
    return r


def _check_assignee(org, by: str, assignee_id: str):
    a = org.live(assignee_id)
    if by not in ("human", "system") and not org.is_above(by, a.id):
        raise OrgError(f"{org.name_of(a.id)} is not in your organization.")
    return a


def _authorize(org, by: str, r: Routine) -> None:
    if by in ("human", "system") or r.created_by == by or org.is_above(by, r.assignee_id):
        return
    raise OrgError(f"Routine {r.id} isn't yours (set up by {org.name_of(r.created_by)}).")


# ---------------------------------------------------------------- actions
def create(org, *, by: str, title: str, brief: str, assignee_id: str, schedule: str, directive_id: str = "") -> Routine:
    title, brief = str(title or "").strip(), str(brief or "").strip()
    if not title or not brief:
        raise OrgError("A routine needs a title and a brief.")
    sched = normalize(schedule)
    a = _check_assignee(org, by, assignee_id)
    if by not in ("human", "system"):     # a routine's tasks are work like any other: no way around a hold
        from . import checkins, kickoff, plans
        if directive_id and directive_id not in org.directives:
            raise OrgError(f"No directive {directive_id}")
        parent, did = org.link_for(by, None, directive_id or None)
        d = org.directives.get(did or "")
        if d or not org._from_boss(org.tasks.get(parent or "")):      # as in Org.assign
            kickoff.gate(org, by, d)
        plans.gate_assign(org, by, d, False, org.tasks.get(parent or ""))
        checkins.gate(org, by, d, False, org.tasks.get(parent or ""))
    dup = next((r for r in org.routines.values() if r.enabled and r.assignee_id == a.id
                and r.title.lower() == title.lower()), None)
    if dup:
        raise OrgError(f"{a.name} already has the routine {dup.id} \"{dup.title}\" ({dup.schedule}). "
                       "Cancel it first, or use a different title.")
    r = Routine(new_id("rt"), title[:120], brief, a.id, sched, created_by=by)
    r.next_ts = next_run(sched, time.time())
    org.routines[r.id] = r
    if by not in ("human", "system"):
        org.log(org.agents[by], "system", f"Set up routine {r.id} \"{r.title}\" for {a.name}: {sched}")
    org._feed("system", f"{org.name_of(by)} set up a routine for {a.name}: \"{r.title}\", {sched}.", from_id=by)
    changed(org)
    return r


def update(org, rid: str, *, by: str, enabled: bool | None = None, schedule: str | None = None,
           title: str | None = None, brief: str | None = None, assignee_id: str | None = None,
           hook_queue: bool | None = None) -> Routine:
    r = get(org, rid)
    _authorize(org, by, r)
    if hook_queue is not None:
        r.hook_queue = bool(hook_queue)
    if schedule is not None and schedule.strip():
        r.schedule = normalize(schedule)
        r.next_ts = next_run(r.schedule, time.time())
    if title is not None and title.strip():
        r.title = title.strip()[:120]
    if brief is not None and brief.strip():
        r.brief = brief.strip()
    if assignee_id:
        r.assignee_id = _check_assignee(org, by, assignee_id).id
    if enabled is not None and bool(enabled) != r.enabled:
        r.enabled = bool(enabled)
        if r.enabled:
            r.next_ts = next_run(r.schedule, time.time())
            r.noted = ""
    changed(org)
    return r


def cancel(org, rid: str, *, by: str, reason: str = "") -> Routine:
    r = get(org, rid)
    _authorize(org, by, r)
    del org.routines[rid]
    org._feed("system", f"{org.name_of(by)} cancelled the routine \"{r.title}\" ({r.schedule})"
              + (f": {reason}" if reason else "."), from_id=by)
    changed(org)
    return r


def _resolve_assignee(org, r: Routine):
    """Who does the work now: the assignee, or whoever replaced them. None (and the routine is turned off) when they
    were fired with no replacement."""
    a, hops = org.agents.get(r.assignee_id), 0
    while a and not a.alive and a.replaced_by and hops < 10:
        a, hops = org.agents.get(a.replaced_by), hops + 1
    if not a or not a.alive:
        r.enabled = False
        org._feed("alert", f"Routine \"{r.title}\" is off: {org.name_of(r.assignee_id)} was fired and nobody took over. "
                           "Pick someone for it and turn it back on.", from_id="system")
        changed(org)
        return None
    if a.id != r.assignee_id:
        org._feed("system", f"Routine \"{r.title}\" now goes to {a.name}, who replaced {org.name_of(r.assignee_id)}.",
                  from_id="system")
        r.assignee_id = a.id
    return a


def _why_not(org, r: Routine, a) -> str:
    rt = org.runtimes.get(a.id)
    if a.status == PAUSED or (rt and getattr(rt, "paused", False)):
        return f"{a.name} is paused"
    stopped = roadmaps.stops_routine(org, r)
    if stopped:
        return stopped
    last = org.tasks.get(r.last_task_id or "")
    if last and last.open:
        return f"the last run ({last.id}) is still open"
    return ""


def _skip(org, r: Routine, why: str) -> None:
    r.skips += 1
    if r.noted != why:      # say it once, not every time it comes round
        r.noted = why
        org._feed("system", f"Routine \"{r.title}\" skipped a run: {why}.", from_id="system")
    changed(org)


def _deliver(org, r: Routine, a, now: float, extra: str = "", via: str = "") -> Task:
    """Create the task as the routine's creator would with assign_task (assigned_by = created_by). `extra` is added
    after the brief (a webhook's incoming data); `via` says what started this run ("webhook")."""
    how = f"started by its {via}" if via else r.schedule
    roadmaps.scan(org)      # like a task an agent hands out: it waits when its roadmap changed (roadmaps.holds_start)
    t = Task(new_id("tk"), r.title[:120],
             f"{r.brief}\n\n(Recurring routine {r.id}, {how}; run {r.runs + 1}.)" + (f"\n\n{extra}" if extra else ""),
             assigned_by=r.created_by, routine_id=r.id)
    org.tasks[t.id] = t
    creator = org.agents.get(r.created_by)
    if creator:
        org.log(creator, "system", f"Routine {r.id} assigned {t.id} \"{t.title}\" to {a.name}")
    org._deliver(t, a)
    r.last_run_ts, r.last_task_id, r.noted = now, t.id, ""
    r.runs += 1
    org._feed("system", f"Routine \"{r.title}\" ({via or r.schedule}): gave {a.name} task {t.id}.", from_id=r.created_by)
    changed(org)
    return t


def run_now(org, rid: str, *, by: str) -> Task:
    r = get(org, rid)
    _authorize(org, by, r)
    a = _resolve_assignee(org, r)
    if not a:
        raise OrgError(f"Routine {r.id} has nobody to do it: its assignee was fired.")
    why = _why_not(org, r, a)
    if why:
        raise OrgError(f"Not run: {why}.")
    return _deliver(org, r, a, time.time())


def tick(org, now: float | None = None) -> list[Task]:
    """Run every routine that's due. Called each minute by run_forever; tests call it with a fake `now`."""
    now = time.time() if now is None else now
    out = []
    for r in list(org.routines.values()):
        if not r.enabled or r.schedule == MANUAL:
            continue
        if r.next_ts is None:
            r.next_ts = next_run(r.schedule, now)
            changed(org)
            continue
        if now < r.next_ts:
            continue
        late = now - r.next_ts
        nxt = next_run(r.schedule, r.next_ts)     # keeps an "every N hours" routine on its cadence
        r.next_ts = nxt if nxt > now else next_run(r.schedule, now)   # at most one run per due time, however late
        if late > MISSED_GRACE_S:                 # Workforce was off: skip it, don't catch up
            changed(org)
            continue
        a = _resolve_assignee(org, r)
        if not a:
            continue
        why = _why_not(org, r, a)
        if why:
            _skip(org, r, why)
            continue
        out.append(_deliver(org, r, a, now))
    return out


async def run_forever(org) -> None:
    while True:
        await asyncio.sleep(CHECK_S)
        if org.ledger.restarting:
            continue
        try:
            tick(org)
        except Exception as e:   # keep checking; say so once, not every minute
            errorlog.note("routines check", e)
            if getattr(org, "_routines_error", "") != str(e):
                org._routines_error = str(e)
                org._feed("alert", f"Routines check failed: {e}", from_id="system")


def describe(org, r: Routine) -> str:
    nxt = ("manual" if r.schedule == MANUAL else
           time.strftime("%a %H:%M", time.localtime(r.next_ts)) if r.enabled and r.next_ts else "off")
    last = f", last {r.last_task_id}" if r.last_task_id else ""
    return f"- {r.id} \"{r.title}\" → {org.name_of(r.assignee_id)}, {r.schedule} (next {nxt}{last})"
