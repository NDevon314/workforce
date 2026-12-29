"""The Claude plan is at its limit: GPT covers until it resets, and everything else works as it did."""
import asyncio
import json
import time
from datetime import datetime

import pytest
from conftest import make_cfg, run, wait_for

from workforce import gpt_backup, infra
from workforce import runtime as runtime_mod
from workforce.config import real_provider
from workforce.models import ERROR
from workforce.org import ClaudeLedger, Org
from workforce.providers import ProviderError, Reply, ToolCall, codex_login
from workforce.providers import claude_login
from workforce.providers.claude_login import ClaudeLoginProvider

LIMIT = ("Claude Code (subscription) failed: You've hit your 5-hour limit · resets 3:40pm (America/Vancouver) · "
         "out of usage credits")


def limit_error(text=LIMIT, resets=0.0):
    e = ProviderError(text)
    e.limit, e.resets_at = "claude", resets
    return e


class World:
    """Fake brains and a fake clock. `claude` and `gpt` are None (works) or the error each call raises."""

    def __init__(self, monkeypatch):
        self.claude = self.gpt = None
        self.ready, self.calls, self.offset = True, [], 0.0
        self.script = lambda who: Reply(text="ok", tokens_in=100, tokens_out=10, subscription=True)
        real_sleep = asyncio.sleep
        monkeypatch.setattr(gpt_backup, "clock", lambda: time.time() + self.offset)
        monkeypatch.setattr(codex_login, "gpt_ready", lambda cfg: self.ready and not codex_login.limited_until())
        monkeypatch.setattr(codex_login, "_limited_until", 0.0)
        monkeypatch.setattr(runtime_mod, "make_provider", self.make)
        monkeypatch.setattr(runtime_mod.asyncio, "sleep", lambda s, *a: real_sleep(0.01 if s in (3, 12) else s))

    @property
    def now(self):
        return time.time() + self.offset

    def make(self, tc, cfg, rt):
        world, who = self, "gpt" if real_provider(tc) in ("codex", "codex_agent") else "claude"

        class P:
            supports_tools_well = True

            async def chat(self, system, messages, tools):
                world.calls.append(who)
                err = getattr(world, who)
                if err:
                    if err.limit == "gpt":
                        codex_login.note_limit()                        # as the real one does
                    raise err
                return world.script(who)
        return P()


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


async def _org(tmp_path, ledger=None, name="a"):
    (tmp_path / name).mkdir(exist_ok=True)
    org = Org(make_cfg(tmp_path / name), ledger=ledger)
    await org.start(load=False)
    org.claude_via = "login"
    org.cfg["limits"].update(auto_recover=False, fallback_on_error=False)
    return org, org.top_leaders()[0]


def _said(org, text):
    return [f.text for f in org.feed if text in f.text]


def _step(org, a):
    return org.runtimes[a.id].llm("s", [{"role": "user", "content": "go"}])


def test_a_step_that_hits_the_limit_carries_on_with_gpt_and_returns_to_claude(tmp_path, world):
    async def go():
        org, ceo = await _org(tmp_path)
        rt = org.runtimes[ceo.id]
        rt._pinned_tier = "executive"                                   # in the middle of a turn
        world.claude = limit_error(resets=world.now + 3600)
        assert (await _step(org, ceo)).text == "ok"
        assert world.calls == ["claude", "gpt"]                         # the same step, at once
        assert ceo.tier == "executive" and ceo.effective_tier == "gpt_lead"
        await _step(org, ceo)
        assert world.calls == ["claude", "gpt", "gpt"]                  # Claude isn't asked again
        assert org.ledger.usage["tokens"] == 0 and not org.ledger.sub_log     # none of it is Claude's
        assert len(_said(org, "GPT is covering for it")) == 1
        assert "until " in _said(org, "GPT is covering for it")[0]

        world.offset, world.claude = 3700, None                         # it has reset: same turn, next step
        await _step(org, ceo)
        gpt_backup.tick(org)
        assert world.calls[-1] == "claude" and ceo.effective_tier is None
        await _step(org, ceo)
        assert len(_said(org, "Claude is back")) == 1 and len(_said(org, "covering for it.")) == 2
        assert org.ledger.usage["tokens"] == 220
        await org.stop()
    run(go())


def test_still_limited_after_the_reset_says_nothing_twice(tmp_path, world):
    async def go():
        org, ceo = await _org(tmp_path)
        world.claude = limit_error("You've hit your limit")             # no time given: half an hour at a time
        await _step(org, ceo)
        for _ in range(3):
            world.offset += 1900
            await _step(org, ceo)
        assert world.calls == ["claude", "gpt"] * 4
        assert len(_said(org, "GPT is covering")) == 1 and not _said(org, "Claude is back")
        await org.stop()
    run(go())


def test_gpt_limited_failing_or_not_ready_gives_the_claude_error(tmp_path, world):
    async def go():
        org, ceo = await _org(tmp_path)
        world.claude, world.gpt = limit_error(resets=world.now + 3600), codex_login.GPTLimit("GPT's limit")
        with pytest.raises(ProviderError, match="5-hour limit"):
            await _step(org, ceo)
        assert world.calls == ["claude", "gpt"] and codex_login.limited_until()
        world.calls.clear()
        with pytest.raises(ProviderError, match="5-hour limit"):
            await _step(org, ceo)
        assert world.calls == ["claude"] * 3                            # as without a backup
        codex_login._limited_until, world.gpt = 0.0, ProviderError("codex broke")
        with pytest.raises(ProviderError, match="5-hour limit"):        # not "codex broke": that's not the agent's fault
            await _step(org, ceo)
        codex_login._limited_until, world.claude = 0.0, None
        ceo.tier = "gpt_lead"                                           # someone hired on GPT: one try, its own error
        world.gpt = codex_login.GPTLimit("GPT's limit")
        world.calls.clear()
        with pytest.raises(ProviderError, match="GPT's limit"):
            await _step(org, ceo)
        assert world.calls == ["gpt"]
        await org.stop()
    run(go())


def test_switch_off_local_mode_api_key_and_ordinary_errors_never_use_gpt(tmp_path, world):
    async def go():
        org, ceo = await _org(tmp_path)
        world.claude = ProviderError("Claude Code (subscription) failed: overloaded_error 529")
        with pytest.raises(ProviderError):
            await _step(org, ceo)
        assert not org.ledger.claude_limit
        world.claude = limit_error(resets=world.now + 3600)
        org.cfg["codex"]["backup"] = False
        with pytest.raises(ProviderError):
            await _step(org, ceo)
        org.cfg["codex"]["backup"] = True
        assert gpt_backup.cover(org, "coder") == "gpt_coder" and gpt_backup.cover(org, "local") is None
        org.claude_via = "api"
        assert gpt_backup.cover(org, "executive") is None
        org.claude_via = "login"
        org.set_brain_mode("local")
        assert gpt_backup.cover(org, "executive") is None and ceo.effective_tier == "local_lead"
        assert "gpt" not in world.calls and not _said(org, "GPT is covering")
        await org.stop()
    run(go())


def test_two_businesses_share_the_limit_and_each_is_told_once(tmp_path, world):
    async def go():
        led = ClaudeLedger()
        a, ceo_a = await _org(tmp_path, led, "a")
        b, ceo_b = await _org(tmp_path, led, "b")
        world.claude = limit_error(resets=world.now + 3600)
        await _step(a, ceo_a)
        await _step(b, ceo_b)
        assert world.calls == ["claude", "gpt", "gpt"]                  # b didn't have to find out for itself
        assert ceo_b.effective_tier == "gpt_lead"
        world.offset, world.claude = 3700, None
        await _step(b, ceo_b)
        for o in (a, b):
            gpt_backup.tick(o)
            assert len(_said(o, "so GPT is covering")) == 1 and len(_said(o, "Claude is back")) == 1
        await a.stop()
        await b.stop()
    run(go())


def test_stopped_people_and_tasks_are_picked_up_when_gpt_can_run(tmp_path, world):
    async def go():
        org, ceo = await _org(tmp_path)
        w = org.hire(kind="worker", tier="senior", title="Writer", specialty="", parent_id=ceo.id, by="human")
        world.ready, world.claude = False, limit_error(resets=world.now + 3600)
        t = org.assign(by="human", assignee_id=w.id, title="Write", instructions="Write it")
        org.message("human", ceo.id, "hello")
        assert await wait_for(lambda: t.status == "blocked" and ceo.status == ERROR and ceo.stuck)
        assert not org.retry_blocked() and not org.resume_held()        # no GPT: they wait, as today
        world.script = lambda who: Reply(tool_calls=[ToolCall("1", "finish", {"result": "done"})])
        world.ready = True
        assert org.retry_blocked() == [t] and org.resume_held() == [ceo.id]
        assert t.retries == 0 and "GPT is covering" in t.handoff_notes
        assert await wait_for(lambda: t.status == "done" and ceo.status != ERROR)
        assert world.calls[-1] == "gpt"
        await org.stop()
    run(go())


def test_work_gpt_cannot_do_isnt_sent_round_and_round(tmp_path, world):
    async def go():
        org, ceo = await _org(tmp_path)
        gpt_backup.note_limit(org, LIMIT, world.now + 9 * 3600)
        now = world.now
        pick = lambda at, why=LIMIT: gpt_backup.picks_up(org, ceo, "executive", "t1", why, now, at)  # noqa: E731
        assert pick(now) and not pick(now + 100) and pick(now + 130) and not pick(now + 400) and pick(now + 500)
        assert not gpt_backup.picks_up(org, ceo, "executive", "t2", "the site answered 429", now, now)
        await org.stop()
    run(go())


def test_budget_pause_stays_and_the_limit_survives_a_restart(tmp_path, world):
    async def go():
        org, ceo = await _org(tmp_path)
        world.ready, world.claude = False, limit_error(resets=world.now + 3600)
        org.message("human", ceo.id, "hello")
        assert await wait_for(lambda: ceo.status == ERROR and ceo.stuck)
        org.pause(ceo.id, by="system", reason="budget")
        world.ready = True
        assert not org.resume_held() and org.runtimes[ceo.id].paused
        gpt_backup.tick(org)
        org.save_state()
        await org.stop()
        again = Org(org.cfg)
        again.load_state()
        again.claude_via = "login"
        assert gpt_backup.cover(again, "executive") == "gpt_lead"
        gpt_backup.tick(again)
        assert len(_said(again, "so GPT is covering")) == 1
    run(go())


def test_a_claude_code_task_picks_its_brain_when_it_starts(tmp_path, world, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path)
        org.cfg["tiers"]["coder"]["provider"] = "claude_code"
        runs, w = [], org.hire(kind="worker", tier="coder", title="Engineer", specialty="", parent_id=ceo.id, by="human")

        async def claude_code(rt, t, tier):
            runs.append((tier, w.effective_tier))
            org.complete(t.id, by=w.id, result="You've hit your session limit · resets 3:40pm", ok=False)

        async def loop(rt, t):                                          # stands in for the Codex run
            runs.append((rt._whole_tier, w.effective_tier))
            org.complete(t.id, by=w.id, result="built", ok=True)
        monkeypatch.setattr(runtime_mod.WorkerRuntime, "_run_claude_code", claude_code)
        monkeypatch.setattr(runtime_mod.WorkerRuntime, "_run_tool_loop", loop)
        t = org.assign(by="human", assignee_id=w.id, title="Build", instructions="Build it")
        assert await wait_for(lambda: t.status in ("blocked", "done"))
        org.retry_blocked()
        assert await wait_for(lambda: t.status == "done")
        assert runs == [("coder", None), ("gpt_coder", "gpt_coder")]
        await org.stop()
    run(go())


def test_a_codex_run_that_cannot_cover_leaves_the_task_waiting_for_claude(tmp_path, world):
    async def go():
        org, ceo = await _org(tmp_path)
        w = org.hire(kind="worker", tier="coder", title="Engineer", specialty="", parent_id=ceo.id, by="human")
        org.cfg["tiers"]["gpt_coder"]["provider"] = "codex_agent"
        org.cfg["codex"]["extra_args"] = ["--yolo"]                     # refused before anything starts
        gpt_backup.note_limit(org, LIMIT, world.now + 3600)
        t = org.assign(by="human", assignee_id=w.id, title="Build", instructions="Build it")
        assert await wait_for(lambda: t.status == "blocked")
        assert t.infra_service == "claude" and "5-hour limit" in t.result and not w.times_stuck and not w.stuck
        await org.stop()
    run(go())


def test_one_models_limit_moves_only_the_tiers_on_that_model(tmp_path, world):
    async def go():
        org, ceo = await _org(tmp_path)                                 # executive: Opus
        w = org.hire(kind="worker", tier="senior", title="Writer", specialty="", parent_id=ceo.id, by="human")   # Sonnet
        world.claude = limit_error("You've hit your Opus limit", world.now + 4 * 86400)
        world.claude.limit_model = "opus"
        await _step(org, ceo)
        world.claude = None
        await _step(org, w)
        assert world.calls == ["claude", "gpt", "claude"] and w.effective_tier is None
        assert gpt_backup.cover(org, "executive") == "gpt_lead" and gpt_backup.cover(org, "coder") is None
        assert len(_said(org, "Claude's Opus limit is reached until")) == 1 and not _said(org, "is back")

        gpt_backup.note_limit(org, LIMIT, world.now + 3600)             # the general limit comes on top...
        assert gpt_backup.cover(org, "senior") == "gpt_senior"
        assert str(gpt_backup.claude_error(org)) == LIMIT
        world.offset = 3700                                             # ...and goes, while Opus stays out
        await _step(org, w)
        await _step(org, ceo)
        assert world.calls[-2:] == ["claude", "gpt"]
        assert _said(org, "is back") == ["Claude is back, so GPT has stopped covering for it."]
        world.offset = 4 * 86400 + 100
        await _step(org, ceo)
        assert world.calls[-1] == "claude" and not org.ledger.claude_limit
        assert len(_said(org, "Claude's Opus is back")) == 1 and len(_said(org, "Opus limit is reached")) == 1
        await org.stop()
    run(go())


def test_a_workers_own_report_about_a_limit_is_not_claude_being_out(tmp_path, world):
    for text in ("FAILED: the form hit your character limit of 500", "FAILED: PHP session limit is too low",
                 "You've hit your character limit", "You've hit your limit of 500 characters",
                 "FAILED: You've hit your limit, says the site", "The page says: You've hit your usage cap",
                 "Session limit reached in php.ini, so logins fail"):
        assert not infra.plan_limit(text), text
    for text in ("FAILED: the form hit your character limit of 500", "FAILED: PHP session limit is too low"):
        assert infra.cause(text) is None, text
    e = ClaudeLoginProvider({}, make_cfg(tmp_path))
    with pytest.raises(ProviderError) as got:
        e._parse(json.dumps({"type": "result", "is_error": True, "result": "the form hit your character limit"}), "", 1, [])
    assert got.value.limit == ""

    async def go():
        org, ceo = await _org(tmp_path)
        gpt_backup.run_failed(org, "coder", "FAILED: the form hit your character limit of 500")
        assert not org.ledger.claude_limit and gpt_backup.cover(org, "executive") is None
        gpt_backup.run_failed(org, "coder", "Weekly limit reached ∙ resets 3pm")
        assert gpt_backup.cover(org, "executive") == "gpt_lead"
        await org.stop()
    run(go())


def test_reading_the_limit(tmp_path):
    now = datetime(2026, 12, 18, 13, 0).timestamp()
    at = lambda *a: datetime(*a).timestamp()  # noqa: E731
    assert infra.reset_time(LIMIT, now) == at(2026, 12, 18, 15, 40)
    assert infra.reset_time("resets 9am", now) == at(2026, 12, 19, 9, 0)
    assert infra.reset_time("resets 12:55pm", now) == at(2026, 12, 18, 12, 55)     # only just passed
    assert infra.reset_time("resets Dec 20, 3pm", now) == at(2026, 12, 20, 15, 0)
    assert infra.reset_time("resets Jan 2 at 12am", now) == at(2027, 1, 2, 0, 0)
    assert infra.reset_time("no time here", now) == 0
    for text in (LIMIT, "You've hit your limit", "You’ve hit your session limit · resets 3pm", "5-hour limit reached ∙ resets 3pm",
                 "Weekly limit reached", "Claude AI usage limit reached|1734567890", f"Could not run: {LIMIT}",
                 f"Provider error: {LIMIT}", "Claude Code exited with code 1 without a result.\nnoise\nWeekly limit reached"):
        assert infra.service_of(text) == "claude" and infra.plan_limit(text) and not infra.limit_model(text), text
    assert infra.limit_model("You've hit your Opus limit · resets Dec 22, 3pm") == "opus"
    for said in ("You've hit your Fable limit · resets Dec 22, 3pm", "You've hit your Fable 5.2 limit · resets 3pm",
                 "You've reached your Fable limit for this week", "Fable 5 limit reached ∙ resets 3pm"):
        assert infra.plan_limit(said) and infra.limit_model(said) == "fable", said
    assert infra.limit_model("Sonnet weekly limit reached") == "sonnet"
    assert not infra.plan_limit("rate_limit_error 429") and not infra.plan_limit("overloaded_error")
    p = ClaudeLoginProvider({}, make_cfg(tmp_path))
    with pytest.raises(ProviderError) as e:
        p._parse(json.dumps({"type": "result", "is_error": True, "result": "You've hit your limit · resets 3pm"}), "", 1, [])
    assert e.value.limit == "claude" and e.value.resets_at > time.time() - 900
    info = {"type": "rate_limit_event", "rate_limit_info": {"status": "rejected", "resetsAt": 1900000000}}
    with pytest.raises(ProviderError) as e:
        p._parse(json.dumps(info), "", 1, [])
    assert (e.value.limit, e.value.resets_at, e.value.limit_model) == ("claude", 1900000000, "")
    info["rate_limit_info"]["rateLimitType"] = "seven_day_opus"
    with pytest.raises(ProviderError) as e:
        p._parse(json.dumps(info), "", 1, [])
    assert e.value.limit_model == "opus"
    with pytest.raises(ProviderError) as e:
        p._parse(json.dumps({"type": "result", "is_error": True, "result": "Opus is not on your plan"}), "", 1, [])
    assert e.value.limit == ""


# ---------------------------------------------------------------------------------------------- no Claude at all
LINE = "Claude isn't connected, so your staff run on your ChatGPT plan."


@pytest.fixture
def no_claude(world, monkeypatch):
    """No key and no Claude sign-in; `world.via` and `world.signed_in` are what's connected."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    world.via, world.signed_in = None, True
    monkeypatch.setattr(claude_login, "route", lambda cfg: world.via)
    monkeypatch.setattr(codex_login, "login_ready", lambda cfg: world.signed_in)
    monkeypatch.setattr(codex_login, "gpt_ready", lambda cfg: world.signed_in and not codex_login.limited_until())
    return world


async def _start(tmp_path, load=False, **codex):
    cfg = make_cfg(tmp_path, mock=False)
    cfg["codex"].update(codex)
    cfg["limits"].update(auto_recover=False, infra_retry_s=0)
    org = Org(cfg)
    await org.start(load=load)
    return org, org.top_leaders()[0]


def _ollama_up(org):
    hosts = [h for h in org.compute.hosts if h.kind == "ollama"]
    hosts[0].up, hosts[0].models = True, [org.cfg["tiers"]["local_lead"]["model"], org.cfg["tiers"]["local"]["model"]]


def test_with_only_chatgpt_the_claude_tiers_run_on_gpt(tmp_path, no_claude):
    async def go():
        org, ceo = await _start(tmp_path)
        assert not org.local_only and ceo.tier == "executive" and ceo.effective_tier == "gpt_lead"
        assert gpt_backup.cover(org, "coder") == "gpt_coder" and gpt_backup.cover(org, "junior") == "gpt_senior"
        assert (await _step(org, ceo)).text == "ok" and no_claude.calls == ["gpt"]
        org._watch_claude(time.time())
        assert len(_said(org, LINE)) == 1 and not _said(org, "LOCAL mode") and not _said(org, "everyone runs on free models")
        org.save_state()
        await org.stop()
        again, _ = await _start(tmp_path, load=True)
        assert again.gpt_standin and len(_said(again, LINE)) <= 1   # said before the restart, not again
        await again.stop()
    run(go())


def test_sign_ins_and_sign_outs_while_running(tmp_path, no_claude):
    async def go():
        no_claude.signed_in = False
        org, ceo = await _start(tmp_path)
        assert org.local_only and _said(org, "everyone runs on free models") and not _said(org, "ChatGPT plan")
        no_claude.signed_in = True                          # the owner signs in to ChatGPT
        org._watch_claude(time.time())
        assert not org.local_only and ceo.effective_tier == "gpt_lead" and len(_said(org, LINE)) == 1
        assert _said(org, "choose Local")
        no_claude.signed_in = False
        org._watch_claude(time.time())
        assert org.local_only and _said(org, "GPT can't stand in")
        no_claude.signed_in = True
        org._watch_claude(time.time())
        assert not org.local_only
        no_claude.via = "login"                             # ...and later signs in to Claude
        org._claude_look = 0
        org._watch_claude(time.time())
        assert await wait_for(lambda: not org.claude_key_missing)
        assert not org.local_only and ceo.effective_tier is None and _said(org, "your staff are back on it")
        no_claude.calls.clear()
        await _step(org, ceo)
        assert no_claude.calls == ["claude"]
        await org.stop()
    run(go())


def test_your_own_local_mode_and_a_budget_stay(tmp_path, no_claude):
    async def go():
        no_claude.signed_in = False
        org, ceo = await _start(tmp_path)
        org.set_local_only(True)                            # pressed while it was only forced: now it's chosen
        no_claude.signed_in = True
        org._watch_claude(time.time())
        assert org.local_only and not _said(org, "ChatGPT plan") and gpt_backup.cover(org, "executive") is None
        org.set_brain_mode("auto")
        org.set_local_only(True, reason="Daily Claude budget of 5 tokens reached")
        org._watch_claude(time.time())
        no_claude.via = "api"
        org._check_claude_access()
        assert org.local_only
        await org.stop()
    run(go())


def test_saved_forced_local_moves_to_gpt_and_says_so(tmp_path, no_claude):
    async def go():
        no_claude.signed_in = False
        org, _ = await _start(tmp_path)
        org.save_state()
        await org.stop()
        no_claude.signed_in = True
        again, _ = await _start(tmp_path, load=True)
        assert not again.local_only and len(_said(again, LINE)) == 1 and _said(again, "choose Local")
        await again.stop()
    run(go())


def test_cover_switch_off_means_local_without_claude(tmp_path, no_claude):
    async def go():
        org, ceo = await _start(tmp_path, backup=False)
        assert org.local_only and gpt_backup.cover(org, "executive") is None and not _said(org, "ChatGPT plan")
        await org.stop()
    run(go())


@pytest.mark.parametrize("answer", [True, False])
def test_start_waits_for_codex_to_say_whether_it_is_signed_in(tmp_path, no_claude, monkeypatch, answer):
    asked = []
    no_claude.signed_in = False

    def status(cfg, fresh=False):
        asked.append(1)
        no_claude.signed_in = answer
        return {"loggedIn": answer}
    monkeypatch.setattr(codex_login, "still_asking", lambda cfg: not asked)
    monkeypatch.setattr(codex_login, "login_status", status)

    async def go():
        org, _ = await _start(tmp_path)
        assert asked and org.local_only is not answer
        assert len(_said(org, LINE)) == answer and bool(_said(org, "everyone runs on free models")) is not answer
        await org.stop()
    run(go())


def test_chatgpt_at_its_limit_uses_a_ready_local_model(tmp_path, no_claude, monkeypatch):
    async def go():
        org, ceo = await _start(tmp_path)
        _ollama_up(org)

        def make(tc, cfg, rt):
            who = real_provider(tc)

            class P:
                async def chat(self, system, messages, tools):
                    no_claude.calls.append(who)
                    if who == "codex":
                        codex_login.note_limit(time.time() + 3600)
                        raise codex_login.GPTLimit("The ChatGPT plan's limit is reached.", time.time() + 3600)
                    return Reply(text="local", tokens_in=1, tokens_out=1)
            return P()
        monkeypatch.setattr(runtime_mod, "make_provider", make)
        assert (await _step(org, ceo)).text == "local" and no_claude.calls == ["codex", "ollama"]
        assert gpt_backup.cover(org, "executive") == "local_lead" and not org.local_only
        await org.stop()
    run(go())


def test_chatgpt_at_its_limit_with_no_local_model_makes_work_wait(tmp_path, no_claude):
    async def go():
        org, ceo = await _start(tmp_path)
        w = org.hire(kind="worker", tier="senior", title="Writer", specialty="", parent_id=ceo.id, by="human")
        no_claude.gpt = codex_login.GPTLimit("The ChatGPT plan's limit is reached.")
        codex_login.note_limit(time.time() + 3600)
        t = org.assign(by="human", assignee_id=w.id, title="Write", instructions="Write it")
        assert await wait_for(lambda: t.status == "blocked")
        assert t.infra_service == "gpt" and no_claude.calls == ["gpt"] and not w.times_stuck
        assert w.stuck_infra == "the ChatGPT plan's usage limit"    # held for the plan, as at a Claude limit
        assert not org.retry_blocked(time.time() + 7200)    # still at the limit: nothing goes round
        codex_login._limited_until, no_claude.gpt = 0.0, None
        no_claude.script = lambda who: Reply(tool_calls=[ToolCall("1", "finish", {"result": "done"})])
        assert org.retry_blocked(time.time() + 7200) == [t]
        assert await wait_for(lambda: t.status == "done")
        await org.stop()
    run(go())


def test_an_owner_with_claude_sees_no_change(tmp_path, no_claude):
    async def go():
        no_claude.via = "login"
        org, ceo = await _start(tmp_path)
        org._watch_claude(time.time())
        assert not org.local_only and not org.claude_key_missing and ceo.effective_tier is None
        assert gpt_backup.cover(org, "executive") is None and not org.gpt_standin
        await _step(org, ceo)
        assert no_claude.calls == ["claude"] and not _said(org, "ChatGPT") and not _said(org, "isn't connected")
        await org.stop()
    run(go())


def test_primary_skips_claude_and_does_not_build_review_queue(tmp_path, world):
    async def go():
        org, ceo = await _org(tmp_path)
        org.cfg["codex"].update(primary=True, backup=False)
        await _step(org, ceo)
        assert world.calls == ["gpt"]
        assert not org.cover_reviews
        await org.stop()
    run(go())


def test_review_preserves_newer_work(tmp_path, world):
    from workforce import cover_review

    async def go():
        org, ceo = await _org(tmp_path)
        world.claude = limit_error(resets=world.now + 3600)
        await _step(org, ceo)
        batch, prompt = cover_review.brief(org)
        assert batch and "GPT REVIEW:" in prompt
        await _step(org, ceo)
        cover_review.finish(org, batch, "GPT REVIEW: checked")
        assert org.cover_reviews
        latest, _ = cover_review.brief(org)
        cover_review.finish(org, latest, "GPT REVIEW: ")
        assert org.cover_reviews
        cover_review.finish(org, latest, "GPT REVIEW: checked")
        assert not org.cover_reviews
        await org.stop()
    run(go())


def test_returning_claude_receives_and_completes_cover_review(tmp_path, world):
    from workforce import cover_review

    async def go():
        org, ceo = await _org(tmp_path)
        try:
            world.claude = limit_error(resets=world.now + 3600)
            await _step(org, ceo)
            assert org.cover_reviews
            cover_review.due(org)
            assert not org.review_after
            world.offset, world.claude = 3700, None
            world.script = lambda who: Reply(text="GPT REVIEW: Checked the decision.", tokens_in=100,
                                            tokens_out=10, subscription=True)
            gpt_backup.tick(org)
            cover_review.due(org)
            assert await wait_for(lambda: not org.cover_reviews)
            assert world.calls[-1] == "claude"
            assert _said(org, "Claude reviewed GPT cover")
        finally:
            await org.stop()
    run(go())


def test_review_restart_limits_and_missing_acknowledgement(tmp_path, world):
    from workforce import cover_review

    async def go():
        org, ceo = await _org(tmp_path)
        rt = org.runtimes[ceo.id]
        cover_review.record(rt, tools=["read_file"])
        assert not org.cover_reviews
        for i in range(65):
            ceo.turns = i
            cover_review.record(rt, str(i))
        assert len(org.cover_reviews) == 60
        batch, _ = cover_review.brief(org)
        assert len(batch) == 6 and org.review_after > time.time() + 1700
        org.save_state()
        await org.stop()
        restored = Org(make_cfg(tmp_path / "a"))
        assert restored.load_state()
        assert restored.review_after == org.review_after
        assert restored.cover_reviews == org.cover_reviews
        cover_review.finish(restored, batch, "No verdict")
        retry, _ = cover_review.brief(restored)
        assert set(retry) == set(batch)
        cover_review.finish(restored, retry, "Still no verdict")
        assert not set(cover_review.eligible(restored)).intersection(batch)
        cover_review.eligible(restored)
        assert len(_said(restored, "Automatic reminders stopped")) == 1
    run(go())


@pytest.mark.parametrize("local", [False, True])
def test_sandbox_blocked_cover_waits_for_claude_once(tmp_path, world, monkeypatch, local):
    from workforce import codex_agent

    async def go():
        org, ceo = await _org(tmp_path)
        org.cfg["tiers"]["coder"]["provider"] = "claude_code"
        org.cfg["tiers"]["gpt_coder"]["provider"] = "codex_agent"
        org.cfg["limits"]["infra_retry_claude_s"] = 0
        worker = org.hire(kind="worker", tier="coder", title="Engineer", specialty="", parent_id=ceo.id, by="human")
        calls = []

        async def cover(rt, t, tier):
            calls.append(tier)
            report = "FAILED: ComfyUI timed out from the sandbox. Saved draft."
            assert codex_agent.cover_failures.lacks_access(report)
            assert not codex_agent.cover_failures.lacks_access("FAILED: duplicate values in CSV")
            codex_agent._access_stop(rt, t, report)

        async def claude(rt, t, tier):
            calls.append(tier)
            org.complete(t.id, by=worker.id, result="Checked draft", ok=True)

        monkeypatch.setattr(codex_agent, "run", cover)
        monkeypatch.setattr(runtime_mod.WorkerRuntime, "_run_claude_code", claude)
        try:
            gpt_backup.note_limit(org, LIMIT, world.now + 3600)
            t = org.assign(by="human", assignee_id=worker.id, title="Build", instructions="Build")
            assert await wait_for(lambda: t.status == "blocked")
            assert t.needs_claude and t.infra_service == "claude" and "Saved draft" in t.handoff_notes
            org.save_state()
            restored = Org(org.cfg)
            assert restored.load_state() and restored.tasks[t.id].needs_claude
            assert not org.retry_blocked()
            assert not gpt_backup.picks_up(org, worker, "coder", t.id, t.result, t.blocked_ts, time.time())
            if local:
                org.pause(worker.id)
                org.brain_mode = "local"
                assert t in org.retry_blocked(world.now + 3700)
                assert t.status == "queued" and calls == ["gpt_coder"]
                return
            world.offset = 3700
            org.retry_blocked(world.now)
            assert await wait_for(lambda: t.status == "done")
            org.retry_blocked(world.now)
            assert calls == ["gpt_coder", "coder"]
        finally:
            await org.stop()
    run(go())
