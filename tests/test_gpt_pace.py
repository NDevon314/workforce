"""GPT's pace: the ChatGPT plan's week is used along a line, and a week that resets early starts it again."""
import asyncio
import time
from types import SimpleNamespace

import pytest
from conftest import run, wait_for
from test_gpt_backup import World, _org, _said, limit_error
from test_gpt_plan import _gpt

from workforce import activity_monitor, codex_agent, compute, gpt_backup, gpt_pace, plan_share, prompts
from workforce import runtime as runtime_mod
from workforce.models import Directive, Task
from workforce.org import ClaudeLedger, Org
from workforce.providers import ProviderError, Reply, ToolCall, codex_login

DAY = 86400


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def _read(org, pct, resets, seen=None):
    """Codex gives a reading. Newer than the last one, also where the clock stands still for 16 ms (Windows, Python 3.11)."""
    seen = seen or max(time.time(), (org.ledger.gpt_plan.get("seen_at") or 0) + 0.001)
    org.note_gpt_plan({"seen_at": seen, "windows": {"seven_day": {"pct": pct, "resets_at": resets, "minutes": 10080}}})


def _ease(org, pct=22):
    """A tenth of the week has passed: the line is at 14%."""
    _read(org, pct, time.time() + 6.3 * DAY)
    assert gpt_pace.eased(org) == (pct >= 14)


def _claude_full(org, hours=2):
    gpt_backup.note_limit(org, "You've hit your 5-hour limit", time.time() + hours * 3600)


def _hire(org, boss, tier="gpt_coder", title="Engineer", **more):
    org.cfg["detected_agents"]["claude_code"] = True
    kind = more.pop("kind", "worker")
    return org.hire(kind=kind, tier=tier, title=title, specialty="", parent_id=boss.id, by="system", **more)


def _waits(org, a, t):
    org.ledger.gpt_turns = None               # looked up anew each second
    return gpt_pace.waits(org, a, t)


def _task(org, a, tid="t_1", d="dr_1", **more):
    org.directives.setdefault(d, Directive(id=d, text="Make the page", to_id=org.top_leaders()[0].id))
    t = org.tasks[tid] = Task(id=tid, title=tid, instructions="Do it", assigned_by=a.parent_id, assignee_id=a.id,
                              directive_id=d, **{"status": "queued", **more})
    return t


def _case(tmp_path, world, check):
    async def go():
        org, ceo = await _org(tmp_path)
        try:
            await check(org, ceo)
        finally:
            await org.stop()
    run(go())


# ------------------------------------------------------------------ the line
def test_the_line_climbs_to_95_percent_and_coming_back_needs_a_gap():
    now = time.time()
    assert gpt_pace.line(now + 7 * DAY, now) == 5 and gpt_pace.line(now, now) == 95
    resets = now + 0.9 * 7 * DAY
    assert gpt_pace.line(resets, now) == pytest.approx(14)
    led = ClaudeLedger()
    led.gpt_week = {"pct": 14.5, "resets_at": resets, "seen_at": now, "eased": False, "odd": {}}
    assert gpt_pace.look(led, now) and led.gpt_week["eased"]
    hour = 90 / 168                               # what the line climbs in an hour
    assert not gpt_pace.look(led, now + 3600 * 2 / hour) and led.gpt_week["eased"], "just under the line: not yet"
    assert gpt_pace.look(led, now + 3600 * 3 / hour) and not led.gpt_week["eased"]
    assert not gpt_pace.look(led, now + 3600 * 3.1 / hour), "and it stays back"


# ------------------------------------------------------------------ an early reset
def test_an_early_reset_counts_when_a_second_reading_agrees_and_is_said_once(tmp_path, world, monkeypatch):
    monkeypatch.setattr(codex_login, "login_ready", lambda cfg: True)
    async def check(org, ceo):
        now, old = time.time(), time.time() + 6.3 * DAY
        _read(org, 22, old, now)
        assert gpt_pace.eased(org)
        _read(org, 1, now + 7 * DAY, now + 60)
        assert gpt_pace.eased(org) and not _said(org, "reset early"), "one reading is no proof"
        _read(org, 1, now + 7 * DAY, now + 60)
        assert gpt_pace.eased(org), "nor is the same one again"
        _read(org, 2, now + 7 * DAY + 1, now + 660)
        assert not gpt_pace.eased(org)
        assert _said(org, "reset early") == ["ChatGPT's weekly limit was reset early: 2% is used now, it was 22%. "
                                             "GPT is used normally again."]
        _read(org, 3, now + 7 * DAY, now + 1260)
        assert len(_said(org, "reset early")) == 1 and gpt_pace.view(org)["line"] == 5
    _case(tmp_path, world, check)


def test_a_lower_percentage_with_the_same_reset_time_is_a_reset_too(tmp_path, world):
    async def check(org, ceo):
        now, resets = time.time(), time.time() + 6.3 * DAY
        for i, pct in enumerate((22, 20.5)):
            _read(org, pct, resets, now + i)
        assert org.ledger.gpt_week["pct"] == 20.5 and not org.ledger.gpt_week["odd"], "rounding"
        _read(org, 0, resets, now + 10)
        assert gpt_pace.eased(org)
        _read(org, 0, resets, now + 20)
        assert not gpt_pace.eased(org) and len(_said(org, "reset early")) == 1
    _case(tmp_path, world, check)


def test_the_feed_says_gpt_is_back_only_when_it_is(tmp_path, world):
    async def check(org, ceo):
        now = time.time()
        _read(org, 22, now + 6.3 * DAY, now)
        for i in (1, 2):
            _read(org, 8, now + 6.95 * DAY, now + 600 * i)
        assert gpt_pace.eased(org)
        assert _said(org, "reset early") == ["ChatGPT's weekly limit was reset early: 8% is used now, it was 22%."]
        for i in (3, 4):
            _read(org, 8, now + 6.99 * DAY + 7200 * 2, now + 600 * i)
        assert len(_said(org, "ChatGPT's week has a new end: ")) == 1 and not _said(org, "normally again")
    _case(tmp_path, world, check)


def test_a_stale_or_missing_reading_changes_nothing(tmp_path, world):
    async def check(org, ceo):
        now, resets = time.time(), time.time() + 6.3 * DAY
        _read(org, 22, resets, now)
        org.note_gpt_plan({})
        org.note_gpt_plan({"seen_at": now + 5, "windows": {"five_hour": {"pct": 1, "resets_at": now + 60}}})
        _read(org, 0, now - 5, now + 6)
        _read(org, 4, resets - 7 * DAY + 8 * DAY, now + 7)          # odd once
        _read(org, 22, resets, now + 8)                              # and right again
        _read(org, 4, resets - 7 * DAY + 8 * DAY, now + 9)          # odd once more: still not two in a row
        assert gpt_pace.eased(org) and not _said(org, "reset early") and org.ledger.gpt_week["pct"] == 22
        _read(org, 1, resets, now - 100)
        assert org.ledger.gpt_week["pct"] == 22, "older than what we have"
    _case(tmp_path, world, check)


def test_the_normal_reset_and_a_week_nobody_uses_are_no_news(tmp_path, world):
    async def check(org, ceo):
        now = time.time()
        _ease(org)
        led = org.ledger
        led.gpt_week["resets_at"] = now - 1
        assert not gpt_pace.eased(org) and gpt_pace.view(org) is None, "the week is over, before the next reading"
        for i in range(4):                    # an unused week's reset time moves along with the clock
            _read(org, 0, now + 7 * DAY + i * 2 * 3600, now + i)
        assert not _said(org, "reset early") and not gpt_pace.eased(org)
    _case(tmp_path, world, check)


# ------------------------------------------------------------------ who does the work
def test_above_the_line_claude_does_new_work_of_gpt_staff(tmp_path, world):
    async def check(org, ceo):
        eng, lead = _hire(org, ceo), _hire(org, ceo, "gpt_lead", "Head", kind="leader")
        sen, mine = _hire(org, ceo, "gpt_senior", "Writer"), _hire(org, ceo, "gpt_coder", "Picked")
        mine.model_choice = "gpt_coder:"
        t = _task(org, eng)
        _ease(org, 5)
        assert gpt_pace.place(org, eng, "gpt_coder", t) == "gpt_coder"
        _ease(org)
        where = {a.title: gpt_pace.place(org, a, a.tier) for a in (eng, lead, sen, mine)}
        assert where == {"Engineer": "coder", "Head": "manager", "Writer": "senior", "Picked": "gpt_coder"}
        t.on_gpt = True
        assert gpt_pace.place(org, eng, "gpt_coder", t) == "gpt_coder", "what runs there finishes there"
        assert gpt_pace.place(org, ceo, "executive") == "executive"
        org.cfg["codex"]["pace"] = False
        assert gpt_pace.place(org, eng, "gpt_coder") == "gpt_coder" and gpt_pace.view(org) is None
    _case(tmp_path, world, check)


def test_a_task_of_a_gpt_writer_really_runs_on_claude_and_says_why(tmp_path, world):
    async def check(org, ceo):
        sen = _hire(org, ceo, "gpt_senior", "Writer")
        rt, seen = org.runtimes[sen.id], []

        async def loop(t):
            rt._loop_task_id = t.id
            await rt.llm("s", [{"role": "user", "content": "go"}])
            seen.append((sen.effective_tier, t.on_gpt))
        rt._run_tool_loop = loop
        _ease(org)
        t = _task(org, sen)
        await rt.run_task(t)
        assert world.calls == ["claude"] and seen == [("senior", False)]
        assert rt._whole_tier is None and sen.tier == "gpt_senior"
        org.ledger.gpt_week["eased"] = False
        await rt.run_task(t)
        assert world.calls == ["claude", "gpt"] and seen[1:] == [(None, True)] and not t.on_gpt
    _case(tmp_path, world, check)


def test_why_claude_is_lifted_above_the_line(tmp_path, world):
    async def check(org, ceo):
        org.cfg["hiring"]["worker_tiers"] = [*org.cfg["hiring"]["worker_tiers"], "gpt_coder"]
        dev, soon = _hire(org, ceo, "coder", "Dev"), time.time() + 3600
        org.ledger.plan = {"seen_at": time.time(), "windows": {"five_hour": {"pct": 60, "resets_at": soon}}}
        job = {"title": "Page", "instructions": "Build it", "agent_id": dev.id}
        _ease(org, 5)
        assert plan_share.block(org, ceo, "assign_task", job)
        _ease(org)
        assert not plan_share.block(org, ceo, "assign_task", job)
        assert "GPT use is eased off" in prompts.briefing(org, ceo, [])
    _case(tmp_path, world, check)


# ------------------------------------------------------------------ Claude at its limit too
def test_claude_full_above_the_line_one_task_for_each_request_goes_on(tmp_path, world):
    async def check(org, ceo):
        gpt, dev, other = _hire(org, ceo), _hire(org, ceo, "coder", "Dev"), _hire(org, ceo, "senior", "Writer")
        assert other.status == "idle"
        first, second = _task(org, gpt, created_ts=1), _task(org, dev, "t_2", created_ts=2)
        elsewhere = _task(org, other, "t_3", "dr_2", created_ts=3)
        _ease(org)
        _claude_full(org)
        assert [_waits(org, org.agents[t.assignee_id], t) for t in (first, second, elsewhere)] == [False, True, False]
        assert gpt_backup.cover(org, "coder", agent=dev, task=second) is None
        assert gpt_backup.cover(org, "senior", agent=other, task=elsewhere) == "gpt_senior"
        first.status, first.on_gpt = "in_progress", True
        assert _waits(org, dev, second), "its request moves"
        first.status, first.on_gpt = "done", False
        assert not _waits(org, dev, second), "now the request would stand still"
        org.directives["dr_1"].status = "closed"
        assert _waits(org, dev, second)
        second.bounces = 1
        assert not _waits(org, dev, second), "nearly finished: sent back for a fix"
        second.bounces, dev.current_task_id, dev.progress = 0, second.id, 85
        assert not _waits(org, dev, second)
        org.directives["dr_1"].status = "open"
        assert gpt_backup.cover(org, "manager", agent=ceo) == "gpt_lead", "the leader of an open request"
        assert gpt_backup.cover(org, "manager") == "gpt_lead", "the boss's own chat"
    _case(tmp_path, world, check)


def test_the_turn_goes_to_a_task_that_can_run(tmp_path, world):
    async def check(org, ceo):
        one, two = _hire(org, ceo, "coder", "One"), _hire(org, ceo, "coder", "Two")
        a, b = _task(org, one, created_ts=1), _task(org, two, "t_2", created_ts=2)
        _ease(org)
        _claude_full(org)
        assert not _waits(org, one, a) and _waits(org, two, b)

        def skipped(**now):
            was = {k: getattr(a, k) for k in now}
            a.__dict__.update(now)
            try:
                return not _waits(org, two, b)
            finally:
                a.__dict__.update(was)
        assert skipped(status="blocked", infra_service="claude", needs_claude=True), "GPT's sandbox stopped it before"
        assert skipped(status="blocked", infra_service="comfyui") and skipped(waiting_for="t_9")
        assert _waits(org, two, b), "and it has the turn again"
        org.pause(one.id)
        assert skipped() and skipped(status="in_progress")
        org.resume(one.id)
        one.status = "error"
        assert skipped()
        one.status = "idle"
        org.ledger.claude_limit["picks"] = {a.id: 2}
        assert skipped(status="blocked", infra_service="claude", blocked_ts=time.time()), "GPT failed at it a moment ago"
        org.directives["dr_1"].plan_state = "pending"
        assert _waits(org, two, b), "nothing of it starts before the boss's Go"
    _case(tmp_path, world, check)


def test_gpt_gets_fewer_tasks_the_further_it_is_above_the_line(tmp_path, world):
    async def check(org, ceo):
        staff = [_hire(org, ceo, "coder", f"Dev {i}") for i in range(12)]
        for i, a in enumerate(staff):
            _task(org, a, f"t_{i}", f"dr_{i}", created_ts=i, updated_ts=100 - i)
        _claude_full(org)

        def started():
            return [i for i, a in enumerate(staff) if not _waits(org, a, org.tasks[f"t_{i}"])]
        counts = []
        for pct in (14.5, 17.5, 40, 95):
            _ease(org, pct)
            counts.append(len(started()))
        assert counts == [8, 5, 2, 0]
        _ease(org, 95)
        org.ledger.gpt_week["pct"] = 40
        assert started() == [10, 11], "what stood still longest"
        org.tasks["t_0"].bounces = 1
        assert started() == [0, 11], "nearly finished comes first"
        org.tasks["t_5"].status, org.tasks["t_5"].on_gpt = "in_progress", True
        assert started() == [0, 5], "what runs on GPT takes a place"
    _case(tmp_path, world, check)


@pytest.mark.parametrize("who", ["CEO", "GPT leader", "passed on"])
def test_the_boss_always_gets_an_answer(tmp_path, world, who):
    async def check(org, ceo):
        lead = _hire(org, ceo, "gpt_lead", "Head", kind="leader") if who == "GPT leader" else ceo
        by = "human"
        if who == "passed on":
            comms = _hire(org, ceo, "manager", "Chief of Staff", kind="leader")
            comms.role_tag, comms.parent_id, by = "comms", None, comms.id
        _ease(org, 96)
        world.claude = limit_error(resets=time.time() + 7200)
        _claude_full(org)
        assert gpt_backup.cover(org, "executive", agent=ceo) is None, "no request is open"
        org.message(by, lead.id, "Is everything fine?")
        assert await wait_for(lambda: "gpt" in world.calls or lead.stuck)
        assert not lead.stuck and "claude" not in world.calls
    _case(tmp_path, world, check)


def test_the_chief_of_staff_hears_about_a_request_that_went_to_the_ceo(tmp_path, world):
    async def check(org, ceo):
        comms = _hire(org, ceo, "manager", "Chief of Staff", kind="leader")
        comms.role_tag, comms.parent_id = "comms", None
        _ease(org)
        _claude_full(org)
        assert gpt_backup.cover(org, "manager", agent=comms) is None
        org.directives["dr_1"] = Directive(id="dr_1", text="Make the page", to_id=ceo.id)
        assert gpt_backup.cover(org, "manager", agent=comms) == "gpt_lead"
    _case(tmp_path, world, check)


class Floor:
    """Staff who each have a task for a request of their own, and programs and models that only say they work. GPT has 2
    places while it's eased off and Claude is at its limit."""
    STAFF = {"E0": "gpt_coder", "E1": "gpt_coder", "E2": "gpt_coder", "C0": "coder", "W0": "gpt_senior", "W1": "gpt_senior",
             "S0": "senior"}

    def __init__(self, org, ceo, world, monkeypatch, pct=40, staff=None):
        self.org, self.ceo, self.world = org, ceo, world
        self.gpt, self.claude, self.ended, self.step, self.broken, self.most = set(), set(), set(), set(), set(), 0
        monkeypatch.setattr(gpt_pace, "LOOK_S", 0.01)
        monkeypatch.setattr(gpt_pace, "SAME_S", 0)
        monkeypatch.setattr(runtime_mod, "MEMORY_LOOK_S", 0.01)
        monkeypatch.setattr(compute, "RUN_GAP_S", 0)
        monkeypatch.setattr(codex_agent, "may_use_shell", lambda cfg: True)
        monkeypatch.setattr(runtime_mod, "make_provider", self.brain)

        async def look():
            pass
        monkeypatch.setattr(org.compute, "sample_memory", look)

        async def codex(rt, t, tier):
            await self.program(rt, t, self.gpt)
        monkeypatch.setattr(codex_agent, "_run_codex", codex)
        for tier, kind in (("gpt_coder", "codex_agent"), ("coder", "claude_code")):
            org.cfg["tiers"][tier]["provider"] = kind
        org.cfg["detected_agents"]["claude_code"] = True
        org.cfg["codex"]["agent_max_concurrent"] = 9
        self.memory(True)
        self.going = _Going()
        _ease(org, pct)
        self.staff = {name: self.hire(name, tier) for name, tier in (staff or self.STAFF).items()}

    def hire(self, name, tier, by=None):
        org, i = self.org, len(self.org.tasks)
        a = _hire(org, self.ceo, tier, name)
        t = _task(org, a, name, f"dr_{name}", created_ts=i, updated_ts=i + 1)
        t.assigned_by = by or t.assigned_by
        rt = org.runtimes[a.id]

        async def claude(t, tier):
            await self.program(rt, t, self.claude)

        async def steps(t):
            rt._loop_task_id = t.id
            try:
                for _ in range(2):
                    await rt.checkpoint()
                    await rt.llm("s", [{"role": "user", "content": "go"}])
                org.complete(t.id, by=a.id, result="Done", ok=True)
            finally:
                rt._loop_task_id = None
        rt._run_claude_code, rt._run_tool_loop = claude, steps
        a.queue.append(t.id)
        rt.wake_evt.set()
        return a, t, rt

    def brain(self, tc, cfg, rt):
        where = self.gpt if "gpt" in str(tc.get("model")) else self.claude

        async def chat(*_):
            if rt.agent.kind == "leader":
                return Reply(text="ok", tokens_in=1, tokens_out=1, subscription=True)
            name = rt.agent.current_task_id
            if where is self.claude and self.org.ledger.claude_limit:
                raise limit_error(resets=time.time() + 7200)
            await self.busy(name, where, lambda: name in self.ended or name in self.step)
            self.step.discard(name)
            return Reply(text="ok", tokens_in=1, tokens_out=1, subscription=True)
        return SimpleNamespace(chat=chat, supports_tools_well=True)

    async def program(self, rt, t, where):
        await self.busy(t.id, where, lambda: t.id in self.ended)
        self.org.complete(t.id, by=rt.agent.id, result="Done", ok=True)

    async def busy(self, name, where, over):
        where.add(name)
        try:
            self.check()
            while not over():
                if name in self.broken:
                    raise RuntimeError("broken")
                await asyncio.sleep(0.005)
        finally:
            where.discard(name)

    def check(self):
        """What holds at every moment: no more on GPT than there are places, besides what the boss gave out."""
        org = self.org
        if gpt_pace.eased(org) and org.ledger.claude_limit:
            own = {n for n in self.gpt if org.tasks[n].assigned_by == "human"}
            self.most = max(self.most, len(self.gpt - own))
        for t in org.tasks.values():
            if t.status in ("queued", "blocked"):
                assert not t.on_gpt, f"{t.id} waits, and is marked as GPT's"

    def memory(self, free):
        _memory(self.org, short=not free)

    def full(self):
        _claude_full(self.org)

    async def until(self, gpt=None, claude=None, done=None):
        """Let everyone go on until exactly these work, and see that it stays so."""
        def right():
            self.check()
            return ((gpt is None or (len(self.gpt) == gpt if isinstance(gpt, int) else self.gpt == set(gpt)))
                    and (claude is None or self.claude == set(claude))
                    and all(self.org.tasks[n].status == "done" for n in done or ()))
        same, end = 0, time.perf_counter() + 20     # by the clock: on Windows with Python 3.11 a sleep of 10 ms may take none
        while time.perf_counter() < end:
            gpt_pace.tick(self.org)
            self.org.retry_blocked()
            await asyncio.sleep(0.02)
            same = same + 1 if right() else 0
            if same == 15:
                break
        assert same == 15, (self.gpt, self.claude, [(t.id, t.status, t.on_gpt, t.result[:60], a.status, a.activity[:40]) for a, t, _ in self.staff.values()])
        for name, (a, t, rt) in self.staff.items():
            if t.open and name not in self.gpt | self.claude:
                assert not t.on_gpt and rt not in self.org.compute.engineers and not a.stuck, f"{name} waits and holds something"

    def waiting(self):
        return {n for n, (_, t, _) in self.staff.items() if t.open} - self.gpt - self.claude


class _Going:
    paused = held = queued = False


def _memory(org, short):
    org.compute.resources = {"ram_free": 1.0 if short else 40, "ram_total": 68, "commit_free": 2.0 if short else 40, "commit_total": 70}


ALL = set(Floor.STAFF)


async def new_with_room_on_claude(f, org):
    await f.until(gpt=(), claude=ALL)


async def new_below_the_line(f, org):
    org.ledger.gpt_week = {}
    _ease(org, 5)
    await f.until(gpt={"E0", "E1", "E2", "W0", "W1"}, claude={"C0", "S0"})


async def claude_full(f, org):
    f.full()
    await f.until(gpt=2, claude=())
    first = set(f.gpt)
    f.ended |= first
    await f.until(gpt=2, claude=(), done=first)          # every end gives the place to the next one
    f.ended |= ALL
    await f.until(gpt=(), claude=(), done=ALL)


async def waiting_for_memory(f, org):
    f.full()
    f.memory(False)
    org.compute.engineers[f.going] = compute.MemoryUse(.8, kind="engineer")
    await f.until(gpt=2, claude=())
    assert f.gpt <= {"W0", "W1", "S0"}, "who needs no memory works meanwhile"
    f.memory(True)
    org.compute.engineers[compute_going := _Going()] = compute.MemoryUse(.8, kind="engineer")
    await f.until(gpt=2, claude=())                      # now there's memory, but no place
    assert org.compute.may_start_run(other := _Going()), "and nobody keeps it from the others"
    for x in (compute_going, other):
        org.compute.run_over(x)
    f.ended |= (first := set(f.gpt))
    await f.until(gpt=2, claude=(), done=first)
    assert {"E0", "E1", "E2", "C0"} & f.gpt, "the next places are theirs: they waited longest"
    f.ended |= ALL
    await f.until(gpt=(), claude=(), done=ALL)


async def claude_resets(f, org):
    f.full()
    f.memory(False)
    org.compute.engineers[f.going] = compute.MemoryUse(.8, kind="engineer")
    await f.until(gpt=2, claude=())
    there = set(f.gpt)
    org.ledger.claude_limit = {}
    f.memory(True)
    await f.until(gpt=there, claude=ALL - there)         # who waited goes to Claude, as a new task would


async def gpt_resets(f, org):
    f.full()
    await f.until(gpt=2, claude=())
    now = time.time()
    for i in (1, 2):
        _read(org, 1, now + 7 * DAY, now + i)
    assert not gpt_pace.eased(org)
    await f.until(gpt=ALL, claude=())


async def paused_and_resumed(f, org):
    f.full()
    f.memory(False)
    org.compute.engineers[f.going] = compute.MemoryUse(.8, kind="engineer")
    await f.until(gpt=2, claude=())
    who = min(f.gpt)
    org.pause(f.staff[who][0].id)
    f.step.add(who)                                      # its answer comes, and there it stops
    await f.until(gpt=2, claude=())
    assert who not in f.gpt, "someone else has the place"
    org.resume(f.staff[who][0].id)
    await f.until(gpt=2, claude=())
    assert who not in f.gpt, "and keeps it"
    f.ended |= set(f.gpt)
    await f.until(gpt={who}, claude=())


async def crashed(f, org):
    f.full()
    await f.until(gpt=2, claude=())
    f.broken |= (gone := set(f.gpt))
    await f.until(gpt=2, claude=())
    assert all(org.tasks[n].status == "failed" for n in gone) and not gone & f.gpt


async def restarted(f, org):
    f.full()
    f.memory(False)
    org.compute.engineers[f.going] = compute.MemoryUse(.8, kind="engineer")
    await f.until(gpt=2, claude=())
    org.save_state()
    again = Org(org.cfg, ledger=ClaudeLedger())
    again.load_state()
    again.claude_via = "login"

    def start():
        return [t.id for t in again.tasks.values() if t.open and not gpt_pace.waits(again, again.agents[t.assignee_id], t)]
    assert not any(t.on_gpt for t in again.tasks.values()) and len(start()) == 2
    again.ledger.claude_limit = {}
    assert set(start()) == ALL
    assert {gpt_pace.place(again, again.agents[t.assignee_id], again.agents[t.assignee_id].tier, t)
            for t in again.tasks.values()} == {"coder", "senior"}, "a new choice, also for what GPT had begun"


async def the_bosss_own_task(f, org):
    f.full()
    await f.until(gpt=2, claude=())
    there = set(f.gpt)
    f.staff["Mine"] = f.hire("Mine", "coder", by="human")
    await f.until(gpt=there | {"Mine"}, claude=())
    f.ended |= {min(there)}
    await f.until(gpt=(there | {"Mine"}) - {min(there)}, claude=())      # it has the place now
    f.ended |= {"Mine"}
    await f.until(gpt=2, claude=())


@pytest.mark.parametrize("way", [new_with_room_on_claude, new_below_the_line, claude_full, waiting_for_memory, claude_resets,
                                 gpt_resets, paused_and_resumed, crashed, restarted, the_bosss_own_task], ids=lambda w: w.__name__)
def test_every_way_in_and_out(tmp_path, world, monkeypatch, way):
    async def check(org, ceo):
        f = Floor(org, ceo, world, monkeypatch)
        await way(f, org)
        assert f.most <= 2
    _case(tmp_path, world, check)


@pytest.mark.parametrize("fails", [1, 3])
def test_a_covered_step_gpt_doesnt_answer_is_tried_again(tmp_path, world, monkeypatch, fails):
    """With the real step loop. One failure: the same step again, in the same place. Three: GPT gets the task anew."""
    async def check(org, ceo):
        monkeypatch.setattr(gpt_pace, "LOOK_S", 0.01)
        make, held, n = world.make, [], [0]

        def brain(tc, cfg, rt):
            p = make(tc, cfg, rt)
            p.how_to_call = ""
            return p
        monkeypatch.setattr(runtime_mod, "make_provider", brain)
        org.pause(ceo.id)
        a = _hire(org, ceo, "senior", "Writer")
        t = _task(org, a, updated_ts=time.time())
        _ease(org, 40)
        world.claude = limit_error(resets=time.time() + 7200)
        _claude_full(org)

        def answer(who):
            n[0] += 1
            held.append(t.on_gpt)
            if 2 <= n[0] < 2 + fails:
                raise ProviderError("GPT: stream disconnected")
            last = n[0] >= 3 + fails
            return Reply(text="", tokens_in=1, tokens_out=1, subscription=True, tool_calls=[ToolCall(
                f"c{n[0]}", "finish" if last else "list_files",
                {"result": "All done.", "summary": "All done", "success": True} if last else {})])
        world.script = answer
        a.queue.append(t.id)
        org.runtimes[a.id].wake_evt.set()
        if fails == 3:
            assert await wait_for(lambda: t.status == "blocked")
            assert not t.on_gpt and a.status == "error" and gpt_backup.cover(org, "senior", agent=a, task=t) == "gpt_senior"
        assert await wait_for(lambda: t.status == "done")
        assert set(world.calls) == {"gpt"} and all(held) and not t.on_gpt and (fails == 3 or not t.attempts and not a.times_stuck)
    _case(tmp_path, world, check)


def test_a_task_the_boss_gives_a_worker_goes_ahead(tmp_path, world):
    async def check(org, ceo):
        staff = [_hire(org, ceo, tier, tier) for tier in ("coder", "gpt_coder", "senior", "gpt_senior")]
        tasks = [_task(org, a, f"t_{i}", f"dr_{i}", created_ts=i) for i, a in enumerate(staff)]
        _ease(org, 96)
        _claude_full(org)
        assert all(_waits(org, a, t) for a, t in zip(staff, tasks))
        for t in tasks:
            t.assigned_by, t.directive_id = "human", None
        assert not any(_waits(org, a, t) for a, t in zip(staff, tasks)), "also from the last 5%"
        assert gpt_backup.cover(org, "coder", agent=staff[0], task=tasks[0]) == "gpt_coder"
        _ease(org, 40)
        other = _hire(org, ceo, "coder", "Other")
        assert _waits(org, other, _task(org, other, "t_9", "dr_9")), "they take places like the rest"
    _case(tmp_path, world, check)


def test_the_last_5_percent_stay_free(tmp_path, world):
    async def check(org, ceo):
        gpt, dev = _hire(org, ceo), _hire(org, ceo, "coder", "Dev")
        a, b = _task(org, gpt), _task(org, dev, "t_2", "dr_2")
        _ease(org, 95)
        _claude_full(org)
        assert _waits(org, gpt, a) and _waits(org, dev, b)
        assert gpt_backup.cover(org, "manager", agent=ceo) is None
        lead = _hire(org, ceo, "gpt_lead", "Head", kind="leader")
        assert gpt_pace.place(org, lead, "gpt_lead") == "manager"
        assert gpt_backup.cover(org, "manager") == "gpt_lead"
    _case(tmp_path, world, check)


def test_work_that_waits_is_no_failure_and_starts_after_claudes_reset(tmp_path, world):
    async def check(org, ceo):
        gpt, dev = _hire(org, ceo), _hire(org, ceo, "coder", "Dev")
        moving = _task(org, _hire(org, ceo, "local", "Helper"), "t_0", status="in_progress")
        t, ran = _task(org, gpt), []

        async def work(t):
            ran.append(t.id)
            org.complete(t.id, by=gpt.id, result="Done", ok=True)
        rt = org.runtimes[gpt.id]
        rt.run_task = work
        _ease(org)
        _claude_full(org)
        gpt.queue.append(t.id)
        rt.wake_evt.set()
        assert await wait_for(lambda: gpt.activity == gpt_pace.WAITING)
        org.check_quiet(time.time() + 9999)
        gpt_pace.tick(org)
        assert not ran and t.status == "queued" and not t.retries and not gpt.stuck and not gpt.tasks_failed
        assert org._waiting_work(gpt) == [] and org.directive_moving(org.directives["dr_1"])
        staff = [p for p in activity_monitor.business("a", "A", org)["staff"] if p["id"] == gpt.id]
        assert activity_monitor.now(org, staff, 0) == {"state": "held", "text": gpt_pace.WAITING + ". It carries on by itself."}
        org.ledger.claude_limit = {}
        gpt_pace.tick(org)
        assert await wait_for(lambda: ran == [t.id]) and moving.open
    _case(tmp_path, world, check)


def test_work_the_claude_limit_stopped_waits_and_goes_on_when_gpt_may_be_used(tmp_path, world):
    async def check(org, ceo):
        gpt, dev = _hire(org, ceo), _hire(org, ceo, "senior", "Writer")
        _task(org, _hire(org, ceo, "local", "Helper"), "t_0", status="in_progress")
        t = _task(org, gpt, status="blocked", infra="the Claude plan's rate limit", infra_service="claude",
                  result="You've hit your 5-hour limit", blocked_ts=time.time())
        _ease(org)
        _claude_full(org)
        org._deliver = lambda t, a: setattr(t, "status", "queued")
        assert org.retry_blocked() == [] and t.status == "blocked" and not t.retries
        org.ledger.gpt_week["eased"] = False                     # back below the line: GPT does its own work again
        assert org.retry_blocked() == [t] and not t.retries
    _case(tmp_path, world, check)


def test_a_claude_step_above_the_line_waits_and_one_that_runs_on_gpt_is_finished(tmp_path, world, monkeypatch):
    async def check(org, ceo):
        sen, dev = _hire(org, ceo, "senior", "Writer"), _hire(org, ceo, "coder", "Dev")
        _task(org, _hire(org, ceo, "local", "Helper"), "t_0", status="in_progress")
        t = _task(org, sen, status="in_progress")
        rt = org.runtimes[sen.id]
        sen.current_task_id = rt._loop_task_id = t.id
        world.claude = limit_error(resets=time.time() + 3600)
        await rt.llm("s", [{"role": "user", "content": "go"}])
        assert world.calls == ["claude", "gpt"] and t.on_gpt       # below the line GPT takes over
        _ease(org)
        await rt.llm("s", [{"role": "user", "content": "go"}])
        assert world.calls[-1] == "gpt"
        t.on_gpt, org.ledger.claude_limit = False, {}
        monkeypatch.setattr(gpt_pace, "LOOK_S", 0.01)
        step = asyncio.create_task(rt.llm("s", [{"role": "user", "content": "go"}]))
        assert await wait_for(lambda: sen.activity == gpt_pace.WAITING), "the request moves, so this step waits"
        assert world.calls[3:] == ["claude"] and not t.on_gpt
        world.claude, org.ledger.claude_limit = None, {}
        await step
        assert world.calls[4:] == ["claude"]
    _case(tmp_path, world, check)


def test_a_free_local_model_takes_a_writers_task_but_not_an_engineers(tmp_path, world, monkeypatch):
    async def check(org, ceo):
        sen, eng, dev = _hire(org, ceo, "gpt_senior", "Writer"), _hire(org, ceo), _hire(org, ceo, "coder", "Dev")
        _task(org, _hire(org, ceo, "local", "Helper"), "t_0", status="in_progress")
        _ease(org)
        _claude_full(org)
        monkeypatch.setattr(gpt_backup, "local_model", lambda o, tier: "local")
        assert gpt_pace.place(org, sen, "gpt_senior", _task(org, sen, "t_1")) == "local"
        assert gpt_pace.place(org, eng, "gpt_coder", _task(org, eng, "t_2")) is None
    _case(tmp_path, world, check)


# ------------------------------------------------------------------ only GPT, and a restart
@pytest.mark.parametrize("how", ["no Claude", "GPT first", "API key", "Local mode"])
def test_without_a_claude_plan_to_take_over_gpt_is_never_slowed(tmp_path, world, how):
    async def check(org, ceo):
        gpt, dev = _hire(org, ceo), _hire(org, ceo, "coder", "Dev")
        t = _task(org, gpt)
        _task(org, _hire(org, ceo, "local", "Helper"), "t_0", status="in_progress")
        _ease(org, 97)
        if how == "no Claude":
            org.claude_via, org.claude_key_missing = None, True
        elif how == "GPT first":
            org.cfg["codex"]["primary"] = True
        elif how == "API key":
            org.claude_via = "api"
        else:
            org.brain_mode = "local"
        assert not gpt_pace.eased(org) and gpt_pace.view(org) is None and not _waits(org, gpt, t)
        assert gpt_pace.place(org, gpt, "gpt_coder", t) == "gpt_coder"
        if how == "GPT first":
            assert gpt_backup.cover(org, "coder", agent=dev) == "gpt_coder"
    _case(tmp_path, world, check)


def test_a_restart_keeps_it_eased_off_and_a_half_seen_reset(tmp_path, world, monkeypatch):
    async def check(org, ceo):
        _ease(org)
        t = _task(org, _hire(org, ceo), on_gpt=True)
        now = time.time()
        _read(org, 1, now + 7 * DAY, now + 60)
        org.save_state()
        again = Org(org.cfg, ledger=ClaudeLedger())
        again.load_state()
        again.claude_via = "login"
        assert again.ledger.gpt_week == org.ledger.gpt_week and gpt_pace.eased(again) and not again.tasks[t.id].on_gpt
        _read(again, 1, now + 7 * DAY, now + 700)
        assert not gpt_pace.eased(again) and len(_said(again, "reset early")) == 1
        for bad in (None, [], {"pct": "x"}, {"pct": 5, "resets_at": None, "seen_at": 1}, {"pct": 5, "resets_at": 9, "odd": 3}):
            assert gpt_pace.clean(bad) == {}
    _case(tmp_path, world, check)


def test_a_reading_saved_before_there_was_a_line_is_used(tmp_path, world):
    async def check(org, ceo):
        org.ledger.gpt_plan = {"seen_at": time.time(), "windows": {"seven_day": {"pct": 30, "resets_at": time.time() + 6 * DAY}}}
        gpt_pace.tick(org)
        assert gpt_pace.eased(org)
    _case(tmp_path, world, check)


# ------------------------------------------------------------------ what the owner sees
def test_the_meter_shows_used_the_line_and_eased_off():
    m = _gpt(week=(22, 9000), pace={"line": 14.4, "eased": True})
    assert "week 22% of 14% so far, eased off" in m["innerHTML"] and "GPT may have used 14% by now" in m["title"]
    m = _gpt(week=(10, 9000), pace={"line": 14.4, "eased": False})
    assert "week 10% of 14% so far<" in m["innerHTML"] and "eased off" not in m["innerHTML"] + m["title"]
    m = _gpt(week=(10, 9000), pace=None)
    assert "week 10%<" in m["innerHTML"]
