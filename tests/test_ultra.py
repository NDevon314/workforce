"""Ultra mode (ultra.py): a switch per business that spends more tokens on faster, better work."""
import asyncio
import time
from types import SimpleNamespace

import pytest
from conftest import fake_program, make_cfg, run, wait_for
from fastapi.testclient import TestClient

from workforce import prompts, research, ultra
from workforce.org import Org, OrgError
from workforce.server import create_app

ASK_FIRST = "otherwise ask them"


async def _org(tmp_path, **kw):
    org = Org(make_cfg(tmp_path), **kw)
    await org.start(load=False)
    for rt in org.runtimes.values():      # nobody acts on their own during these tests
        rt.pause()
    ceo = org.top_leaders()[0]
    return org, ceo


def _hire(org, ceo, title="Engineer", tier="coder", by="human"):
    a = org.hire(kind="worker", tier=tier, title=title, specialty="", parent_id=ceo.id, by=by)
    org.pause(a.id)
    return a


def _used(org, pct, resets_in=3600):
    org.note_plan({"unifiedWindows": {"five_hour": {"utilization": pct / 100, "resetsAt": time.time() + resets_in}}})


def _feed(org, start):
    return [f.text for f in org.feed if f.text.startswith(start)]


def test_off_by_default_then_on_for_one_business_and_kept(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path / "a")
        other, _ = await _org(tmp_path / "b", ledger=org.ledger)
        assert org.settings()["ultra"] == {"on": False, "auto": False, "resting": False, "why": ""}
        before = prompts.leader_system(org, ceo)
        assert "Smallest team" in before and ASK_FIRST in before and "ULTRA" not in before

        org.set_ultra(True)
        on = prompts.leader_system(org, ceo)
        assert "ULTRA MODE" in on and "Smallest team" not in on and ASK_FIRST not in on
        assert ultra.active(org) and not ultra.active(other)
        org.save_state()
        again = Org(org.cfg)
        assert again.load_state() and again.ultra

        org.set_ultra(False)
        assert prompts.leader_system(org, ceo) == before and org.cfg["hiring"]["max_reports"] == 6
        await org.stop()
        await other.stop()
    run(go())


def test_more_reports_while_on_and_nobody_is_fired_after(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        org.cfg["hiring"].update(max_reports=2, ultra_max_reports=3)
        def staff():
            return [r for r in org.reports(ceo.id) if r.role_tag != "comms"]
        room = 2 - len(org.reports(ceo.id))
        for i in range(room):
            _hire(org, ceo, f"Engineer {i}", by=ceo.id)
        try:
            _hire(org, ceo, "One more", by=ceo.id)
            assert False
        except OrgError:
            pass
        org.set_ultra(True)
        _hire(org, ceo, "One more", by=ceo.id)
        kept = len(staff())
        org.set_ultra(False)
        assert len(staff()) == kept
        try:
            _hire(org, ceo, "Too many", by=ceo.id)
            assert False
        except OrgError:
            pass
        await org.stop()
    run(go())


def test_rests_at_the_limit_and_comes_back(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        org.set_ultra(True)
        _used(org, 89)
        assert ultra.active(org)
        _used(org, 93)
        _used(org, 95)
        org.check_ultra()
        assert not ultra.active(org) and org.settings()["ultra"]["resting"]
        assert "95%" in org.settings()["ultra"]["why"] and "ULTRA" not in prompts.leader_system(org, ceo)
        org.ledger.plan["windows"]["five_hour"]["resets_at"] = time.time() - 1
        org.check_ultra()
        org.check_ultra()
        assert ultra.active(org)
        assert len(_feed(org, "Ultra mode is resting")) == 1 and len(_feed(org, "Ultra mode is back")) == 1
        org.cfg["limits"]["ultra_rest_pct"] = 0
        _used(org, 99)
        assert ultra.active(org)
        org.set_brain_mode("local")
        assert not ultra.active(org) and org.settings()["ultra"] == {"on": True, "auto": False, "resting": False, "why": ultra.LOCAL_WHY}
        await org.stop()
    run(go())


def test_a_stopped_budget_rests_it(tmp_path, monkeypatch):
    async def go():
        org, _ = await _org(tmp_path)
        org.set_ultra(True)
        monkeypatch.setattr(org, "_over_budget", lambda _id: True)
        assert not ultra.active(org) and "budget" in org.settings()["ultra"]["why"]
        await org.stop()
    run(go())


def _command(org, a, monkeypatch):
    """The Claude Code command and prompt one task would be run with (nothing is started)."""
    seen = {}

    async def fake(*cmd, **kw):
        seen["cmd"] = list(cmd)
        raise FileNotFoundError

    real = prompts.claude_code_prompt

    def prompt(*args, **kw):
        seen["prompt"] = real(*args, **kw)
        return seen["prompt"]

    async def now():
        pass

    async def go():
        with monkeypatch.context() as m:
            m.setattr(org.runtimes[a.id], "checkpoint", now)      # they are paused, so nothing else runs the task
            m.setattr(asyncio, "create_subprocess_exec", fake)
            m.setattr(prompts, "claude_code_prompt", prompt)
            t = org.assign(by=a.parent_id, assignee_id=a.id, title="Build it", instructions="Make the thing")
            await org.runtimes[a.id]._run_claude_code(t, "coder")
        return seen["cmd"], seen["prompt"]
    return go()


def _after(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def test_claude_code_runs_think_harder_and_use_subagents(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path)
        a = _hire(org, ceo)
        cmd, prompt = await _command(org, a, monkeypatch)
        assert "--effort" not in cmd and "Agent" not in _after(cmd, "--tools").split(",")
        assert _after(cmd, "--max-turns") == "80" and "Ultra mode" not in prompt

        org.set_ultra(True)
        cmd, prompt = await _command(org, a, monkeypatch)
        assert _after(cmd, "--effort") == "high" and "Agent" in _after(cmd, "--tools").split(",")
        assert _after(cmd, "--max-turns") == "120" and "fresh subagent" in prompt

        org.cfg["claude_code"]["extra_args"] = ["--effort", "low"]
        cmd, _ = await _command(org, a, monkeypatch)
        assert cmd.count("--effort") == 1 and _after(cmd, "--effort") == "low"
        org.cfg["claude_code"]["extra_args"] = []
        org.cfg["tiers"]["coder"]["effort"] = "medium"
        cmd, _ = await _command(org, a, monkeypatch)
        assert _after(cmd, "--effort") == "medium"
        await org.stop()
    run(go())


def test_codex_effort_research_and_step_limits(tmp_path):
    async def go():
        org, _ = await _org(tmp_path)
        def efforts():
            return [ultra.codex_tier(org, {"effort": e}).get("effort") for e in ("low", "medium", "high", "xhigh")]
        assert efforts() == ["low", "medium", "high", "xhigh"]
        assert research.parallel_cap(org, "junior") == 4 and ultra.more(org, 25) == 25
        org.set_ultra(True)
        assert efforts() == ["medium", "high", "high", "xhigh"]
        assert research.parallel_cap(org, "junior") == 8 and research.parallel_cap(org, "junior", 50) == 16
        assert research.parallel_cap(org, "local") == 2 and ultra.more(org, 25) == 37
        await org.stop()
    run(go())


def test_extra_calls_at_once_only_for_the_business_in_ultra(tmp_path):
    async def go():
        org, _ = await _org(tmp_path / "a")
        other, _ = await _org(tmp_path / "b", ledger=org.ledger)
        org.set_ultra(True)
        main, going, let_go = asyncio.Semaphore(1), [], {}

        def call(name, o):
            let_go[name] = asyncio.Event()

            async def one():
                async with ultra.slot(main, 1, next(iter(o.runtimes.values()))):
                    going.append(name)
                    await let_go[name].wait()
                going.remove(name)
            return asyncio.create_task(one())

        async def settle():
            for _ in range(10):
                await asyncio.sleep(0)

        jobs = []
        for name, o in (("first", other), ("normal", other), ("ultra", org), ("ultra waits", org)):
            jobs.append(call(name, o))
            await settle()
        assert going == ["first", "ultra"], "the other business gets no extra place"
        org.set_ultra(False)                 # while one still waits for an extra place
        let_go["ultra"].set()
        await settle()
        assert going == ["first"], "it goes back to the normal line"
        for e in let_go.values():
            e.set()
        await asyncio.gather(*jobs)
        assert not going and not main.locked()
        await org.stop()
        await other.stop()
    run(go())


def test_the_plan_still_waits_for_the_boss(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        a = _hire(org, ceo, tier="junior")
        d = org.directive("Build the shop", ceo.id, plan=True)
        org.set_ultra(True)
        try:
            org.assign(by=ceo.id, assignee_id=a.id, title="Build", instructions="Build it", directive_id=d.id)
            assert False
        except OrgError as e:
            assert "plan" in str(e).lower()
        await org.stop()
    run(go())


def test_piled_up_work_hires_without_asking_and_sooner(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        a = _hire(org, ceo, tier="junior")
        org.runtimes[a.id].resume()
        org.runtimes[a.id].main.cancel()     # it takes nothing off its own queue
        for i in range(4):
            org.assign(by=ceo.id, assignee_id=a.id, title=f"Page {i}", instructions="Write it")
        def told():
            return [e["text"] for e in ceo.inbox if "piling up" in e.get("text", "")]
        org.check_waiting_work(1_000_000)
        org.check_waiting_work(1_000_500)         # 500s: past half the usual 900, not past all of it
        assert not told()
        org.set_ultra(True)
        org.check_waiting_work(1_000_500)
        assert len(told()) == 1 and "don't ask the boss first" in told()[0]
        await org.stop()
    run(go())


# What a real run with a subagent sends: its messages are marked, and there are two results, each with the total so far.
FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json
say = lambda **e: print(json.dumps(e), flush=True)
use = lambda i, o: {"input_tokens": i, "output_tokens": o}
say(type="assistant", message={"id": "m1", "usage": use(1000, 10), "content": []})
say(type="assistant", parent_tool_use_id="t1", message={"id": "s1", "usage": use(90000, 20), "content": []})
total = {"sonnet": {"inputTokens": 95000, "outputTokens": 50, "cacheReadInputTokens": 0, "cacheCreationInputTokens": 0}}
for text in ("A subagent is still writing.", "All done."):
    say(type="result", subtype="success", is_error=False, result=text, usage=use(1000, 10), modelUsage=total, total_cost_usd=0.5)
'''


def test_a_run_with_subagents_is_counted_once_and_ends_with_its_last_word(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["tiers"]["coder"]["provider"] = "claude_code"
        cfg["claude_code"]["bin"] = fake_program(tmp_path / "claude", FAKE_CLAUDE)
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        org.pause(ceo.id)
        w = _hire(org, ceo)
        org.set_ultra(True)
        spent, contexts = [], []
        rt = org.runtimes[w.id]
        real = rt.add_usage
        rt.add_usage = lambda i, o, cost=0.0, **kw: (spent.append((i, o, cost)), real(i, o, cost=cost, **kw))[1]
        note = org.note_model_call
        org.note_model_call = lambda a, ctx, tier: (contexts.append(ctx), note(a, ctx, tier))[1]
        t = org.assign(by="human", assignee_id=w.id, title="Fix it", instructions="Fix it.")
        org.resume(w.id)
        assert await wait_for(lambda: not t.open, timeout=20), t.status
        assert t.status == "done" and t.result == "All done."
        assert [sum(x) for x in zip(*spent)] == [95000, 50, 0.5]
        assert contexts == [1000], "a subagent's context isn't theirs"
        await org.stop()
    run(go())


def test_staff_run_one_model_stronger_while_on(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        staff = {tier: _hire(org, ceo, tier.title(), tier) for tier in ("junior", "senior", "coder")}
        picked = _hire(org, ceo, "Picked", "junior")
        picked.model_choice = "junior:claude-haiku-5-5"
        def models():
            got = {k: ultra.settings(org, a, a.tier)["model"] for k, a in {**staff, "ceo": ceo, "picked": picked}.items()}
            return {**got, "gpt": ultra.settings(org, ceo, "gpt_senior")["model"]}
        usual = models()
        org.set_ultra(True)
        now = models()
        assert "haiku" in usual["junior"] and "sonnet" in now["junior"] and "opus" in now["senior"] and now["coder"] == "opus"
        assert now["ceo"] == usual["ceo"] and now["picked"] == usual["picked"]
        assert now["gpt"] == org.cfg["tiers"]["gpt_lead"]["model"] != usual["gpt"]
        assert "Opus" in staff["senior"].model_label and "Sonnet" in staff["junior"].model_label      # the cards say so
        rt = org.runtimes[staff["senior"].id]
        assert rt.provider_for("senior") is not rt.provider_for("senior", usual=True)
        _used(org, 95)                          # resting: the usual models
        org.check_ultra()
        assert models() == usual and "Sonnet" in staff["senior"].model_label
        org.ledger.plan["windows"]["five_hour"]["resets_at"] = time.time() - 1
        assert models() == now
        org.set_ultra(False)
        assert models() == usual and "Haiku" in staff["junior"].model_label
        await org.stop()
    run(go())


def test_the_stronger_models_own_limit_puts_staff_back_on_their_usual_one(tmp_path):
    async def go():
        from workforce import gpt_backup
        org, ceo = await _org(tmp_path)
        w, eng = _hire(org, ceo, "Writer", "senior"), _hire(org, ceo)
        org.set_ultra(True)
        t = org.assign(by=ceo.id, assignee_id=eng.id, title="Kiosk map", instructions="Build it.")
        t.status, t.infra, t.infra_service, t.result = "blocked", "the Claude limit", "claude", "limit reached"
        t.blocked_ts = time.time()
        org._service_back = lambda *a: False          # Opus is out for days
        gpt_backup.note_limit(org, "Opus limit reached", time.time() + 90000, "opus")
        assert "sonnet" in ultra.settings(org, w, "senior")["model"] and "sonnet" in ultra.settings(org, eng, "coder")["model"]
        assert t not in org.retry_blocked()
        org.ultra_limited.add(t.id)
        assert t in org.retry_blocked() and "usual model" in t.handoff_notes and not org.ultra_limited
        await org.stop()
    run(go())


def test_a_step_the_stronger_model_fails_is_done_by_the_usual_one(tmp_path, monkeypatch):
    async def go():
        from workforce import runtime
        from workforce.providers import ProviderError
        from workforce.providers.base import Reply
        org, ceo = await _org(tmp_path)
        w = _hire(org, ceo, "Writer", "senior")
        org.set_ultra(True)
        asked = []

        class Brain:
            def __init__(self, model):
                self.model = model

            async def chat(self, *a):
                asked.append(self.model)
                if "opus" in self.model:
                    raise ProviderError("overloaded")
                return Reply(text="ok")
        monkeypatch.setattr(runtime, "make_provider", lambda tc, cfg, rt: Brain(tc["model"]))
        real = asyncio.sleep
        monkeypatch.setattr(runtime.asyncio, "sleep", lambda s: real(0))
        assert (await org.runtimes[w.id].llm("s", [])).text == "ok"
        assert ["opus" in m for m in asked] == [True, False]
        await org.stop()
    run(go())


def test_local_staff_move_to_claude_while_on(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        rt = org.runtimes[_hire(org, ceo, "Drafter", "local").id]
        org.claude_via = "login"
        assert rt.spill_tier("local") == "local"
        org.set_ultra(True)
        assert rt.spill_tier("local") == "junior"
        org.claude_via = "api"                 # billed per token: only where the owner allowed it
        assert rt.spill_tier("local") == "local"
        await org.stop()
    run(go())


def test_the_card_says_who_waits_for_a_turn_on_claude(tmp_path):
    async def go():
        org, _ = await _org(tmp_path)
        rt, main, let_go = next(iter(org.runtimes.values())), asyncio.Semaphore(1), asyncio.Event()

        async def one():
            async with ultra.slot(main, 1, rt):
                await let_go.wait()
        await main.acquire()
        first, second = asyncio.create_task(one()), asyncio.create_task(one())
        await asyncio.sleep(0.05)
        assert rt.agent.activity == "Waiting for a turn on Claude"
        second.cancel()                       # stopped while in line: its place isn't lost
        main.release()
        await asyncio.sleep(0.05)
        assert rt.agent.activity == "Thinking (Claude)"
        let_go.set()
        await first
        assert not main.locked()
        await org.stop()
    run(go())


def test_on_automatic_it_follows_the_pace_of_the_plan(tmp_path, monkeypatch):
    async def go():
        org, _ = await _org(tmp_path)
        clock = [1_800_000_000.0]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        resets, week_resets = clock[0] + 5 * 3600, clock[0] + 3 * 86400

        def reads(pct, after_min=0, week=40):
            clock[0] += after_min * 60
            org.note_plan({"unifiedWindows": {"five_hour": {"utilization": pct / 100, "resetsAt": resets},
                                              "seven_day": {"utilization": week / 100, "resetsAt": week_resets}}})
            return ultra.active(org)
        org.set_ultra(True)
        assert reads(50), "switched on by hand, only the 90% rest counts"
        org.set_ultra(True, auto=True)
        assert org.settings()["ultra"]["auto"] and not ultra.active(org)      # half of it at the very start
        assert "lasts until" in org.settings()["ultra"]["why"]
        assert not reads(50, 120), "at the line, 50% after 2 hours, it isn't back yet"
        assert reads(50, 25), "more than 5 below the line"
        assert reads(53, 1) and len(_feed(org, "Ultra mode is back")) == 1
        assert not reads(53, 1, week=75), "the week would run out"
        assert not reads(1, 60, week=75), "an empty session changes nothing about that"
        clock[0] = resets + 60                                                # a new session, and the week has room
        resets += 5 * 3600
        assert reads(1, 0, week=50)
        org.save_state()
        again = Org(org.cfg)
        assert again.load_state() and again.ultra and again.ultra_auto
        org.set_ultra(False)
        assert org.settings()["ultra"] == {"on": False, "auto": False, "resting": False, "why": ""} and not org.ultra_auto
        await org.stop()
    run(go())


NOW, H = 1_800_000_000.0, 3600


def _ledger(five=None, left_h=2.5, week=None, left_days=3.5):
    """A plan that has used this much, with this long until its resets."""
    windows = {}
    if five is not None:
        windows["five_hour"] = {"pct": five, "resets_at": NOW + left_h * H}
    if week is not None:
        windows["seven_day"] = {"pct": week, "resets_at": NOW + left_days * 24 * H}
    return SimpleNamespace(pace=[], pace_rest=set(), plan={"windows": windows})


def test_automatic_keeps_going_when_little_of_the_session_is_used():
    assert not ultra.too_fast(_ledger(18, 4.75), NOW), "a quick start is no reason to rest"
    assert ultra.too_fast(_ledger(40, 4.5), NOW), "it would leave too little for the normal work"
    assert not ultra.too_fast(_ledger(70, 1), NOW) and ultra.too_fast(_ledger(81, 1), NOW)


def test_automatic_goes_a_little_further_just_before_the_reset(tmp_path):
    async def go():
        org, _ = await _org(tmp_path)
        org.set_ultra(True, auto=True)
        _used(org, 92, resets_in=300)
        assert ultra.active(org)
        _used(org, 95, resets_in=300)
        assert not ultra.active(org), "the last 5% stays free"
        org.ledger.pace_rest.clear()
        _used(org, 91, resets_in=3600)
        assert not ultra.active(org)
        org.set_ultra(True)
        _used(org, 92, resets_in=300)
        assert not ultra.active(org), "switched on by hand it rests at 90%"
        await org.stop()
    run(go())


def test_automatic_rests_when_the_week_is_nearly_gone(tmp_path):
    async def go():
        org, _ = await _org(tmp_path)
        org.set_ultra(True, auto=True)
        week = {"utilization": 0.91, "resetsAt": time.time() + 3600}          # also close to the weekly reset
        org.note_plan({"unifiedWindows": {"five_hour": {"utilization": 0.01, "resetsAt": time.time() + 600}, "seven_day": week}})
        assert not ultra.active(org) and "weekly" in org.settings()["ultra"]["why"]
        await org.stop()
    run(go())
    assert "weekly" in ultra.too_fast(_ledger(0, 5, week=60), NOW), "the week comes before an empty session"
    assert not ultra.too_fast(_ledger(0, 5, week=50), NOW)
    assert not ultra.too_fast(_ledger(0, 5, week=11, left_days=6.99), NOW), "a new week starts with room for one full session"


def test_automatic_listens_to_a_lower_rest_limit():
    assert not ultra.too_fast(_ledger(0, 5), NOW, most=40), "it can always start"
    assert ultra.too_fast(_ledger(45, 0.01), NOW, most=40) and not ultra.too_fast(_ledger(45, 0.01), NOW)


@pytest.mark.parametrize("normal, in_ultra", [(3, 12), (10, 30), (14, 45)])
def test_automatic_fills_a_session_without_switching_back_and_forth(normal, in_ultra):
    """Percent an hour, in both ways of working, in readings of whole percents as Claude Code gives them."""
    ledger, used, switched, on = _ledger(0, 5), 0.0, [], True
    for minute in range(300):
        ledger.plan["windows"]["five_hour"]["pct"] = int(used)
        now_on = not ultra.too_fast(ledger, NOW + minute * 60)
        if now_on != on:
            switched.append(minute)
        on = now_on
        used += (in_ultra if on else normal) / 60
    assert min(60, in_ultra * 5 - 1) <= used <= 96
    assert normal == 3 or used >= 89
    assert all(b - a >= 9 for a, b in zip(switched, switched[1:])) and len(switched) <= 10


def test_off_in_every_business_at_once(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        for name in ("Bike Shop", "Kite Shop"):
            c.post("/api/companies", json={"name": name})
        orgs = c.app.state.companies.orgs
        orgs["bike-shop"].set_ultra(True, auto=True)
        orgs["kite-shop"].set_ultra(True)
        c.post("/api/companies/kite-shop/pause")
        assert c.post("/api/ultra-off-all", headers={"Origin": "https://evil.example"}).status_code == 403
        r = c.post("/api/ultra-off-all").json()
        assert r["changed"] == 2 and not any(x["ultra"] for x in r["companies"])
        assert not any(o.ultra or o.ultra_auto for o in orgs.values())


def test_automatic_looks_at_the_pace_soon_after_a_reset():
    def ahead(minutes, pct, name="five_hour"):
        span = ultra.SPANS[name][0]
        ledger = SimpleNamespace(pace=[], plan={"windows": {name: {"pct": pct, "resets_at": 1e9 + span}}})
        return ultra.forecast(ledger, name, 1e9 + minutes * 60)
    assert ahead(12, 14) > ultra.TOO_FAST, "a third of it would go in half an hour"
    assert ahead(5, 14) is None and ahead(12, 4) is None, "too little to go by"
    assert ahead(12, 11, "seven_day") is None
