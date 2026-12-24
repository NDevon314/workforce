"""Ultra mode (ultra.py): a switch per business that spends more tokens on faster, better work."""
import asyncio
import time

from conftest import fake_program, make_cfg, run, wait_for

from workforce import prompts, research, ultra
from workforce.org import Org, OrgError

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
        assert org.settings()["ultra"] == {"on": False, "resting": False, "why": ""}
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
        assert not ultra.active(org) and org.settings()["ultra"] == {"on": True, "resting": False, "why": ultra.LOCAL_WHY}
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
