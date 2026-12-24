"""Wide research: one question across many items at once (the leader tool research_many).

A leader asks, for example, "price and turnaround" for 12 competitor sites. Workforce makes one parent task, owned by
the leader, and one small child task per item. The children run in parallel on a cheap tier, a few at a time; each
answers for its one item and finishes with a small JSON object. When every child has finished (or failed after the
usual automatic recovery, or been cancelled), the rows are merged into `research/<slug>.md` and `.csv` in the
workspace, and the parent completes with a short summary: rows, failures, the failed items and the file paths. The
children's answers never go to the leader one by one; only that summary does.

Who runs the children: the leader's own idle workers on that tier first; the rest of the parallel slots go to
temporary "Research Assistant" workers hired for the fan-out (role_tag "temp", no feed lines) and let go when it ends.
If nobody can be hired, the children run one after another on a single worker of that tier.

Tier: `assignee_tier` when given; otherwise the junior tier while Claude has room (recovery.claude_room), else its
local fallback. Local tiers share the GPU anyway, so they run at most LOCAL_PARALLEL at a time.

Limits: temporary assistants are hired as the leader's own hires (tier allowed for workers, org depth, team budget),
but they sit outside hiring.max_reports: they never take one of the leader's slots, and a leader's own hire is never
refused because of them. Instead, a leader has at most MAX_PARALLEL of them alive at once.

While the parent's directive waits for its plan to be approved (plans.py), the rows are read-only research
(research_only, with the "build nothing" preamble), run at most plans.MAX_RESEARCH at a time, and no one is hired:
idle workers, or one after another on one worker.

A row queued behind unrelated work for QUEUED_TOO_LONG_S moves to a free worker of the fan-out, if there is one.
Needs web research: with web.enabled off the tool isn't offered and start() refuses."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import time
from typing import TYPE_CHECKING

from . import ultra
from .config import METERED, PAID, cloud_ready, real_provider, resolve_local, tier_available
from .models import IDLE, OrgError, Task, new_id

if TYPE_CHECKING:
    from .models import Agent
    from .org import Org

MAX_ITEMS = 30
DEFAULT_PARALLEL = 4
MAX_PARALLEL = 8
LOCAL_PARALLEL = 2           # local models queue on the GPU: more at once only waits longer
MAX_COLUMNS = 12
DEFAULT_TIER = "junior"
TEMP_TAG = "temp"
TEMP_TITLE = "Research Assistant"
RESERVED = {"item", "notes", "sources", "status"}
CELL_CHARS = 400             # a table cell is cut to this
RAW_NOTES_CHARS = 600        # an unparsable answer kept in notes, cut to this
FAILED_LISTED = 10           # failed items named in the summary
QUEUED_TOO_LONG_S = 120      # a row waiting this long behind other work moves to a free worker of the fan-out
RESEARCH_ONLY_NOTE = ("Research only: read, search and report back what you find. Build, buy, send or publish "
                      "nothing yet; the plan for this work is still waiting for the boss.\n\n")   # as Org.assign words it


# ---------------------------------------------------------------------------------------------- input
def clean_items(raw) -> list[str]:
    """Items as a list (or one per line), trimmed, without blanks or repeats."""
    if isinstance(raw, str):
        raw = raw.splitlines()
    out, seen = [], set()
    for x in raw or []:
        s = " ".join(str(x).split())[:300]
        if s and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def clean_columns(raw) -> list[str]:
    """Column names as a list (or comma-separated), trimmed, without repeats or the fixed columns."""
    if isinstance(raw, str):
        raw = raw.split(",")
    out = []
    for x in raw or []:
        s = " ".join(str(x).split())[:40]
        if s and s.lower() not in RESERVED and s.lower() not in [c.lower() for c in out]:
            out.append(s)
    return out[:MAX_COLUMNS] or ["answer"]


def slugify(text: str, n: int = 48) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:n].strip("-") or "research"


def _unique_slug(org: "Org", question: str) -> str:
    base = slugify(question)
    taken = {str(t.fanout.get("slug")) for t in org.tasks.values() if t.fanout}
    slug, n = base, 2
    while slug in taken or (org.root / "research" / f"{slug}.md").exists():
        slug, n = f"{base}-{n}", n + 1
    return slug


# ---------------------------------------------------------------------------------------------- queries
def is_local(org: "Org", tier: str) -> bool:
    eff = org.effective_for(tier)
    return real_provider(org.cfg["tiers"].get(eff, {})) not in METERED


def children(org: "Org", parent: Task) -> list[Task]:
    return sorted((t for t in org.tasks.values() if t.fanout_of == parent.id),
                  key=lambda t: int((parent.fanout.get("rows") or {}).get(t.id, 0)))


def running(org: "Org", leader_id: str) -> Task | None:
    """The leader's open wide research, if any (one at a time per leader)."""
    return next((t for t in org.tasks.values() if t.fanout and t.open and t.assigned_by == leader_id), None)


def progress(org: "Org", parent: Task) -> tuple[int, int, int]:
    """(closed, total, failed) children."""
    kids = children(org, parent)
    return (sum(1 for c in kids if not c.open), len(kids),
            sum(1 for c in kids if c.status in ("failed", "cancelled")))


def choose_tier(org: "Org", leader: "Agent", requested: str | None = None) -> tuple[str, str]:
    """(tier, why) for the children."""
    from .recovery import claude_room
    cfg = org.cfg
    if requested:
        if requested not in cfg["tiers"]:
            raise OrgError(f"Unknown tier '{requested}'. Options: {', '.join(cfg['hiring']['worker_tiers'])}")
        if requested not in cfg["hiring"]["worker_tiers"]:
            raise OrgError(f"Tier '{requested}' isn't a worker tier. Options: {', '.join(cfg['hiring']['worker_tiers'])}")
        if not tier_available(cfg, requested):
            raise OrgError(f"Tier '{requested}' isn't installed on this machine.")
        return requested, "the tier you asked for"
    junior = DEFAULT_TIER if DEFAULT_TIER in cfg["tiers"] else None
    if junior and real_provider(cfg["tiers"][junior]) in PAID and cloud_ready(cfg, junior):
        why_not = claude_room(org, leader)
        if not why_not:
            return junior, "Claude has room"
    else:
        why_not = "no Claude junior tier is ready"
    local = (resolve_local(cfg, junior) if junior else None) or next(
        (t for t in cfg["hiring"]["worker_tiers"] if t in cfg["tiers"] and tier_available(cfg, t)
         and real_provider(cfg["tiers"][t]) not in METERED), None)
    if local:
        return local, f"local, because {why_not}"
    if junior:
        return junior, f"no local tier is set up ({why_not})"
    raise OrgError("No tier can run research here: set up a junior or a local tier.")


def parallel_cap(org: "Org", tier: str, requested=None, items: int = MAX_ITEMS) -> int:
    boost = 2 if ultra.active(org) else 1
    try:
        n = int(requested) if requested not in (None, "") else DEFAULT_PARALLEL * boost
    except (TypeError, ValueError):
        raise OrgError("max_parallel must be a whole number.")
    n = max(1, min(n, MAX_PARALLEL * boost))
    if is_local(org, tier):
        n = min(n, LOCAL_PARALLEL)
    return max(1, min(n, items))


def _fits(org: "Org", a: "Agent", tier: str) -> bool:
    return a.tier == tier or org.effective_for(a.tier) == org.effective_for(tier)


def _idle(org: "Org", a: "Agent") -> bool:
    return (a.alive and a.status == IDLE and not a.stuck and not a.queue and not a.current_task_id
            and not any(t.open and t.assignee_id == a.id for t in org.tasks.values()))


def _free(org: "Org", a: "Agent") -> bool:
    """Nothing left to do: no queue and no open task (its status may still say busy for a moment)."""
    return a.alive and not a.queue and not any(t.open and t.assignee_id == a.id for t in org.tasks.values())


def _staff(org: "Org", leader_id: str, tier: str, want: int, exclude=()) -> list["Agent"]:
    """The leader's own idle workers on a fitting tier, at most `want`."""
    pool = [a for a in org.reports(leader_id) if a.kind == "worker" and a.role_tag != "comms" and a.id not in exclude
            and _fits(org, a, tier) and _idle(org, a)]
    return sorted(pool, key=lambda a: (a.role_tag != TEMP_TAG, a.hired_ts))[:max(0, want)]


def _hire_temps(org: "Org", leader_id: str, tier: str, n: int) -> tuple[list["Agent"], str]:
    """Hired as the leader's own hires, so the usual limits apply (worker tiers, depth, the team's budget); only
    max_reports leaves them out (see the module notes). At most MAX_PARALLEL alive per leader."""
    out, err = [], ""
    have = sum(1 for a in org.reports(leader_id) if a.role_tag == TEMP_TAG)
    n = min(max(0, n), MAX_PARALLEL * (2 if ultra.active(org) else 1) - have)
    for _ in range(n):
        try:
            out.append(org.hire(kind="worker", tier=tier, title=TEMP_TITLE, by=leader_id, parent_id=leader_id,
                                specialty="Temporary: answers one item of a wide research question at a time "
                                          "(web_search, fetch_url), then is let go.",
                                role_tag=TEMP_TAG, quiet=True))
        except OrgError as e:
            err = str(e)
            break
    return out, err


def _pool(org: "Org", parent: Task) -> list["Agent"]:
    """The fan-out's live workers (a fired one's replacement takes its place)."""
    out, seen = [], set()
    for aid in parent.fanout.get("workers") or []:
        a, hops = org.agents.get(aid), 0
        while a and not a.alive and a.replaced_by and hops < 10:
            a, hops = org.agents.get(a.replaced_by), hops + 1
        if a and a.alive and a.kind == "worker" and a.id not in seen:
            seen.add(a.id)
            out.append(a)
    return out


# ---------------------------------------------------------------------------------------------- start
def child_brief(question: str, item: str, columns: list[str], i: int, n: int) -> str:
    shape = {c: "..." for c in columns}
    shape.update({"notes": "...", "sources": ["https://..."]})
    return (f"Wide research, row {i} of {n}. Answer for THIS item only: {item}\n\n"
            f"Question: {question}\n\n"
            f"Keep it short: a few web_search/fetch_url calls, not a report. Don't write files. Don't research the "
            f"other items.\n"
            f"Finish with the finish tool. Its result must be ONLY one JSON object with exactly these keys:\n"
            f"{json.dumps(shape, ensure_ascii=False)}\n"
            f"- One short value per column. Use \"unknown\" when you can't find it, and say why in notes.\n"
            f"- notes: one or two sentences (caveats, how sure you are).\n"
            f"- sources: the URLs of the pages you used. Cite every page a value came from; never invent one.")


def start(org: "Org", leader_id: str, question: str, items, columns=None, tier: str | None = None,
          max_parallel=None, for_task_id: str | None = None, directive_id: str | None = None) -> Task:
    leader = org.live(leader_id)
    if leader.kind != "leader":
        raise OrgError("Only leaders can start a wide research.")
    if not org.cfg.get("web", {}).get("enabled", True):
        raise OrgError("Wide research needs web search, and web access is turned off for this company (web.enabled). "
                       "Assign the work as normal tasks, or ask the boss to turn web access on.")
    question = " ".join(str(question or "").split())
    if not question:
        raise OrgError("Give the question to answer for each item.")
    items = clean_items(items)
    if not items:
        raise OrgError("Give at least one item.")
    if len(items) > MAX_ITEMS:
        raise OrgError(f"That's {len(items)} items; the most is {MAX_ITEMS}. Split it, or narrow the list.")
    cur = running(org, leader.id)
    if cur:
        done, total, _ = progress(org, cur)
        raise OrgError(f"You already have a wide research running ({cur.id}, {done}/{total} done). Wait for its "
                       f"result, or cancel_task it first.")
    over = org._over_budget(leader.id)
    if over:
        raise OrgError(f"Can't start it: {over.who()} is over its budget.")
    columns = clean_columns(columns)
    tier, why = choose_tier(org, leader, tier)
    cap = parallel_cap(org, tier, max_parallel, len(items))
    parent_task_id, directive_id = org.link_for(leader.id, for_task_id, directive_id)
    from . import kickoff, plans
    if directive_id or not org._from_boss(org.tasks.get(parent_task_id or "")):      # as in Org.assign
        kickoff.gate(org, leader.id, org.directives.get(directive_id or ""))
    if not directive_id:   # like assign_task: while one of the leader's plans waits, say which directive this serves
        waits = [x.id for x in org.directives.values() if x.to_id == leader.id and plans.waiting(org, x)]
        if waits:
            raise OrgError(f"Which directive is this research for? Your directive(s) {', '.join(waits)} wait on a "
                           f"plan the boss approves, so give directive_id.")
    plan_wait = plans.waiting(org, org.directives.get(directive_id or ""))
    if plan_wait:   # the plan isn't approved yet: read-only research, few at a time, nobody hired for it
        cap = min(cap, plans.MAX_RESEARCH)

    # Who runs it: idle workers of the leader's on that tier, then temporary hires for the rest of the slots.
    pool = _staff(org, leader.id, tier, cap)
    temps, err = ([], "the plan isn't approved yet, so no one is hired") if plan_wait else \
        _hire_temps(org, leader.id, tier, cap - len(pool))
    pool += temps
    sequential = False
    if not pool:   # nobody to hire: queue the rows one after another on one worker of that tier, busy or not
        fit = [a for a in org.reports(leader.id) if a.kind == "worker" and _fits(org, a, tier) and a.role_tag != "comms"]
        if not fit:
            raise OrgError(f"No one can run it: {err or 'no worker on tier ' + tier} and none of your workers is on "
                           f"tier {tier}. Hire one, or pass assignee_tier.")
        pool, sequential = [min(fit, key=lambda a: (len(a.queue), a.hired_ts))], True
        cap = 1

    slug = _unique_slug(org, question)
    parent = Task(new_id("tk"), f"Research: {question}"[:120],
                  f"Wide research across {len(items)} items, merged into one table.\nQuestion: {question}\n"
                  f"Columns: {', '.join(columns)} (+ notes, sources)\nItems:\n" + "\n".join(f"- {x}" for x in items),
                  assigned_by=leader.id, parent_task_id=parent_task_id, directive_id=directive_id)
    parent.status = "in_progress"
    parent.fanout = {"question": question, "columns": columns, "items": items, "tier": tier, "why": why,
                     "max_parallel": cap, "sequential": sequential, "workers": [a.id for a in pool],
                     "temps": [a.id for a in temps], "slug": slug, "path": f"research/{slug}.md",
                     "csv": f"research/{slug}.csv", "rows": {}, "started_ts": time.time(), "no_temps": plan_wait}
    org.tasks[parent.id] = parent
    for i, item in enumerate(items):
        c = Task(new_id("tk"), f"Research {i + 1}/{len(items)}: {item}"[:120],
                 (RESEARCH_ONLY_NOTE if plan_wait else "") + child_brief(question, item, columns, i + 1, len(items)),
                 assigned_by=leader.id, parent_task_id=parent.id, directive_id=directive_id, fanout_of=parent.id,
                 fanout_item=item, research_only=plan_wait)
        org.tasks[c.id] = c
        parent.fanout["rows"][c.id] = i
        org.emit_task(c)
    org.emit_task(parent)
    org.log(leader, "system", f"Started wide research {parent.id}: {len(items)} items on {tier}, {cap} at a time.")
    who = (f"{len(temps)} temporary research assistant{'s' if len(temps) != 1 else ''}" if temps else "")
    mine = len(pool) - len(temps)
    staff = " and ".join(x for x in (f"{mine} of {leader.name}'s workers" if mine else "", who) if x)
    org._feed("system", f"{leader.name} started wide research \"{question[:120]}\": {len(items)} items, "
                        f"{cap} at a time on {tier} ({why}), run by {staff}"
                        + (" one after another" if sequential else "") + ".", from_id=leader.id,
              directive_id=directive_id)
    org.audit(leader.id, "research_many", parent.id, {"items": len(items), "tier": tier, "parallel": cap,
                                                      "temps": [a.id for a in temps]}, task_id=parent.id)
    dispatch(org, parent)
    return parent


# ---------------------------------------------------------------------------------------------- running
def dispatch(org: "Org", parent: Task) -> None:
    """Hand waiting rows to free workers, up to the parallel cap; merge when every row is closed."""
    if not parent.open or not parent.fanout:
        return
    fo = parent.fanout
    kids = children(org, parent)
    if kids and not any(c.open for c in kids):
        finish(org, parent)
        return
    waiting = [c for c in kids if c.status == "pending" and not c.assignee_id]
    active = [c for c in kids if c.open and c.assignee_id]
    if not waiting:
        _move_stuck_rows(org, active, _pool(org, parent), {c.assignee_id for c in active})
        return
    pool = _pool(org, parent)
    if not pool:     # everyone it had was let go or fired without a replacement: find staff again
        leader_id = parent.assigned_by
        if leader_id in org.agents and org.agents[leader_id].alive:
            pool = _staff(org, leader_id, fo["tier"], fo["max_parallel"])
            if not pool and not fo.get("no_temps") and not org._over_budget(leader_id):
                temps, _ = _hire_temps(org, leader_id, fo["tier"], fo["max_parallel"])
                fo["temps"] = list(fo.get("temps") or []) + [a.id for a in temps]
                pool = temps
            fo["workers"] = [a.id for a in pool]
            org._dirty = True
        if not pool:
            return
    busy = {c.assignee_id for c in active}
    _move_stuck_rows(org, active, pool, busy)
    slots = int(fo.get("max_parallel") or 1) - len(active)
    pool = sorted(pool, key=lambda w: (bool(w.queue) or bool(w.current_task_id), len(w.queue)))   # free ones first
    for w in pool:
        if slots <= 0 or not waiting:
            break
        rt = org.runtimes.get(w.id)
        if w.id in busy or (rt and rt.paused):
            continue
        org._deliver(waiting.pop(0), w)
        busy.add(w.id)
        slots -= 1


def _move_stuck_rows(org: "Org", active: list[Task], pool: list["Agent"], busy: set) -> None:
    """A row still queued behind someone's other work after QUEUED_TOO_LONG_S goes to a free worker of the fan-out."""
    now = time.time()
    free = [w for w in pool if w.id not in busy and _idle(org, w)
            and not (org.runtimes.get(w.id) and org.runtimes[w.id].paused)]
    for c in active:
        if not free:
            return
        old = org.agents.get(c.assignee_id or "")
        if c.status != "queued" or not old or now - c.updated_ts < QUEUED_TOO_LONG_S:
            continue
        if old.queue and old.queue[0] == c.id and not old.current_task_id:
            continue          # next up anyway: it just hasn't been picked up yet
        new = free.pop(0)
        if c.id in old.queue:
            old.queue.remove(c.id)
        org.log(old, "system", f"{c.id} \"{c.title}\" moved to {new.name}: it was waiting behind other work.")
        org.emit_agent(old)
        busy.discard(old.id)
        busy.add(new.id)
        org._deliver(c, new)


def child_closed(org: "Org", child: Task) -> None:
    """A row finished, failed after recovery, or was cancelled."""
    parent = org.tasks.get(child.fanout_of)
    if not parent or not parent.open:
        return
    org.emit_task(parent)      # the card's "research 7/12" chip
    dispatch(org, parent)


def cancelled(org: "Org", parent: Task) -> None:
    """The parent was cancelled (its open rows already were): let the temporary staff go."""
    for c in children(org, parent):
        if c.open:
            org.cancel_task(c.id, by="system", reason=f"Wide research {parent.id} cancelled")
    _later(org, dismiss_temps, parent.id)


def tick(org: "Org") -> None:
    """From the watchdog: keep each open fan-out moving (rows that lost their worker, a restart) and let idle
    temporary staff go once no running fan-out needs them."""
    in_use = set()
    for t in [t for t in org.tasks.values() if t.fanout and t.open]:
        try:
            dispatch(org, t)
            if t.open:
                in_use |= {a.id for a in _pool(org, t)}
        except Exception as e:   # noqa: BLE001 - one bad fan-out must not stop the watchdog
            in_use |= set(t.fanout.get("workers") or [])
            org.log_watchdog_error(f"wide research {t.id}", e)
    for a in list(org.agents.values()):
        try:
            if a.alive and a.role_tag == TEMP_TAG and a.id not in in_use and _free(org, a):
                _dismiss(org, a, "its wide research is over")
        except Exception as e:   # noqa: BLE001 - nor one temp that can't be let go
            org.log_watchdog_error("letting temporary research staff go", e)


def _later(org: "Org", fn, *args) -> None:
    """Run after the current call stack: the temp being let go may be the one whose finish got us here."""
    try:
        asyncio.get_running_loop().call_soon(fn, org, *args)
    except RuntimeError:
        fn(org, *args)


def _dismiss(org: "Org", a: "Agent", why: str) -> None:
    try:
        org.fire(a.id, by="system", reason=f"Temporary research assistant: {why}", replace=False, quiet=True)
    except OrgError:
        pass


def dismiss_temps(org: "Org", parent_id: str) -> None:
    parent = org.tasks.get(parent_id)
    if not parent:
        return
    for aid in parent.fanout.get("temps") or []:
        a = org.agents.get(aid)
        if a and a.alive and _free(org, a) and not any(
                aid in (t.fanout.get("workers") or []) for t in org.tasks.values() if t.fanout and t.open):
            _dismiss(org, a, f"wide research {parent_id} is over")


# ---------------------------------------------------------------------------------------------- merging
def _json_object(text: str):
    s = (text or "").strip()
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, re.S)
    for cand in ([s, fenced.group(1)] if fenced else [s]) + ([s[s.find("{"):s.rfind("}") + 1]] if "{" in s else []):
        try:
            v = json.loads(cand)
        except (ValueError, TypeError):
            continue
        if isinstance(v, dict):
            return v
    return None


def _norm_key(k) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(k).lower())


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return "; ".join(_cell(x) for x in v if _cell(x))
    if isinstance(v, dict):
        return json.dumps(v, ensure_ascii=False)
    return " ".join(str(v).split())


def _sources(v) -> list[str]:
    if isinstance(v, (list, tuple)):
        return [s for s in (_cell(x) for x in v) if s]
    s = _cell(v)
    return [x for x in re.split(r"[\s,;]+", s) if x] if s else []


def parse_row(text: str, columns: list[str]) -> dict:
    """One child's answer as a row: {values, notes, sources, status}. status: ok | unparsed."""
    obj = _json_object(text)
    if obj is None:
        raw = " ".join((text or "").split())
        if len(raw) > RAW_NOTES_CHARS:
            raw = raw[:RAW_NOTES_CHARS] + " …"
        return {"values": {c: "" for c in columns}, "notes": raw or "(no answer)", "sources": [], "status": "unparsed"}
    keys = {_norm_key(k): v for k, v in obj.items()}
    values = {c: _cell(keys.get(_norm_key(c))) for c in columns}
    missing = [c for c in columns if _norm_key(c) not in keys]
    notes = _cell(keys.get("notes") or keys.get("note"))
    if missing:
        notes = (notes + " " if notes else "") + f"(No value given for: {', '.join(missing)}.)"
    return {"values": values, "notes": notes, "sources": _sources(keys.get("sources") or keys.get("source")),
            "status": "ok"}


def answers_row(org: "Org", child: Task, text: str) -> bool:
    """A row's answer written as plain text instead of a finish call: is it the JSON the row asks for?"""
    parent = org.tasks.get(child.fanout_of)
    obj = _json_object(text)
    return bool(parent and obj) and bool({_norm_key(k) for k in obj} & {_norm_key(c) for c in parent.fanout["columns"]})


def row_for(child: Task, columns: list[str]) -> dict:
    if child.status == "done":
        row = parse_row(child.result, columns)
    else:
        why = " ".join((child.result or child.status).split())[:200]
        row = {"values": {c: "" for c in columns}, "notes": f"{child.status.upper()}: {why}", "sources": [],
               "status": child.status}
    row["item"] = child.fanout_item
    return row


def _md_cell(s: str) -> str:
    s = " ".join(str(s).split()).replace("|", "\\|")
    return s[:CELL_CHARS] + " …" if len(s) > CELL_CHARS else s


def _csv_cell(s: str) -> str:
    """Web text in a spreadsheet: a cell starting with = + - @ would run as a formula, so it's quoted as text."""
    s = str(s)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def render_md(question: str, columns: list[str], rows: list[dict], tier: str) -> str:
    ok = sum(1 for r in rows if r["status"] == "ok")
    bad = [r for r in rows if r["status"] in ("failed", "cancelled")]
    raw = sum(1 for r in rows if r["status"] == "unparsed")
    head = ["Item", *columns, "Notes", "Sources"]
    lines = [f"# Wide research: {question}", "",
             f"{time.strftime('%Y-%m-%d %H:%M')} · {len(rows)} items · {ok} answered · {len(bad)} failed · "
             f"{raw} not in the asked format (raw answer kept in Notes) · tier {tier}", "",
             "| " + " | ".join(_md_cell(h) for h in head) + " |", "|" + "---|" * len(head)]
    for r in rows:
        cells = [r["item"], *[r["values"].get(c, "") for c in columns], r["notes"], " ".join(r["sources"])]
        lines.append("| " + " | ".join(_md_cell(c) for c in cells) + " |")
    if bad:
        lines += ["", "## Failed items", *[f"- {_md_cell(r['item'])}: {_md_cell(r['notes'])}" for r in bad]]
    return "\n".join(lines) + "\n"


def render_csv(columns: list[str], rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["item", *columns, "notes", "sources", "status"])
    for r in rows:
        w.writerow([_csv_cell(x) for x in
                    (r["item"], *[r["values"].get(c, "") for c in columns], r["notes"], " ".join(r["sources"]),
                     r["status"])])
    return buf.getvalue()


def summary(parent: Task, rows: list[dict], wrote: str = "") -> str:
    fo = parent.fanout
    bad = [r for r in rows if r["status"] in ("failed", "cancelled")]
    raw = sum(1 for r in rows if r["status"] == "unparsed")
    ok = len(rows) - len(bad) - raw
    lines = [f"Wide research finished: {len(rows)} rows, {len(bad)} failed"
             + (f", {raw} not in the asked format (raw answer kept in notes)" if raw else "") + f"; {ok} answered.",
             (f"Table: {fo['path']} (also {fo['csv']}). Read it for the answers; they aren't repeated here."
              if not wrote else f"The table couldn't be written: {wrote}")]
    if bad:
        named = [f"\"{r['item'][:80]}\" ({r['notes'][:100]})" for r in bad[:FAILED_LISTED]]
        more = f" and {len(bad) - FAILED_LISTED} more (see the file)" if len(bad) > FAILED_LISTED else ""
        lines.append("Failed: " + "; ".join(named) + more)
    return "\n".join(lines)


def finish(org: "Org", parent: Task) -> None:
    """Every row is closed: write the table and complete the parent (the leader gets the usual task event)."""
    fo = parent.fanout
    rows = [row_for(c, fo["columns"]) for c in children(org, parent)]
    wrote = ""
    try:
        folder = org.root / "research"
        folder.mkdir(parents=True, exist_ok=True)
        (org.root / fo["path"]).write_text(render_md(fo["question"], fo["columns"], rows, fo["tier"]), encoding="utf-8")
        (org.root / fo["csv"]).write_text(render_csv(fo["columns"], rows), encoding="utf-8", newline="")
    except OSError as e:
        wrote = f"{type(e).__name__}: {e}"
    bad = sum(1 for r in rows if r["status"] in ("failed", "cancelled"))
    fo.update({"done_ts": time.time(), "ok": len(rows) - bad, "failed": bad,
               "unparsed": sum(1 for r in rows if r["status"] == "unparsed")})
    org.complete(parent.id, by="system", result=summary(parent, rows, wrote), ok=bad < len(rows) and not wrote)
    _later(org, dismiss_temps, parent.id)
