"""New code goes to GPT engineers while the Claude plan is the fuller one."""
import time

import pytest

from conftest import run
from test_codex_login import _cfg
from workforce import plan_share, prompts
from workforce.org import Org
from workforce.providers import codex_login
from workforce.providers.base import ToolCall

JOB = dict(title="Build the bakery's price page", instructions="Make prices.html from prices.csv.")


def _plans(org, claude=46, gpt=1, week=10):
    soon = time.time() + 3600
    org.ledger.plan = {"seen_at": time.time(), "windows": {"five_hour": {"pct": claude, "resets_at": soon},
                                                           "seven_day": {"pct": week, "resets_at": soon}}}
    org.ledger.gpt_plan = {"seen_at": time.time(), "windows": {"seven_day": {"pct": gpt, "resets_at": soon}}}


def _case(tmp_path, monkeypatch, check):
    async def go():
        org = Org(_cfg(tmp_path, monkeypatch))
        org.said, log = [], org.log
        monkeypatch.setattr(org, "log", lambda a, kind, text: (org.said.append(text), log(a, kind, text)))
        org.claude_via = "login"
        monkeypatch.setitem(org.cfg["detected_agents"], "claude_code", True)
        ceo = org.hire(kind="leader", tier="executive", title="CEO", specialty="", parent_id=None, by="system")
        dev = org.hire(kind="worker", tier="coder", title="Web Engineer", specialty="", parent_id=ceo.id, by="human")
        _plans(org)
        try:
            await check(org, org.runtimes[ceo.id], ceo, dev)
        finally:
            await org.stop()
    run(go())


def _block(org, ceo, who):
    return plan_share.block(org, ceo, "assign_task", dict(JOB, agent_id=who.id))


def _tasks(org, a):
    return [t for t in org.tasks.values() if t.assignee_id == a.id]


async def _do(rt, name, **args):
    got = await rt.exec_tool(ToolCall("c1", name, args))
    return got["is_error"], got["content"]


def _kept(org):
    return [x for x in org.said if x.startswith("Kept on Claude")]


def test_a_code_task_comes_back_once_and_names_who_can_take_it(tmp_path, monkeypatch, codex_login_on):
    async def check(org, rt, ceo, dev):
        err, said = await _do(rt, "assign_task", **JOB, agent_id=dev.id)
        assert err and "Claude plan is 46% used and the ChatGPT plan 1%" in said and "hire one on tier gpt_coder" in said
        gpt = org.hire(kind="worker", tier="gpt_coder", title="Page Engineer", specialty="", parent_id=ceo.id, by="human")
        err, said = await _do(rt, "assign_task", **JOB, agent_id=dev.id, why_claude="  ")
        assert err and f"id={gpt.id}, no open tasks" in said and not org.tasks
        assert not (await _do(rt, "assign_task", **JOB, agent_id=gpt.id))[0]
        assert not (await _do(rt, "assign_task", **JOB, agent_id=dev.id, why_claude="It needs a download"))[0]
        assert len(_tasks(org, gpt)) == len(_tasks(org, dev)) == 1 and len(_kept(org)) == 1
        err, _ = await _do(rt, "assign_task", **JOB, agent_id=dev.id, why_claude="A download", done_checks=[{"nonsense": 1}])
        assert err and len(_kept(org)) == 1, "only what really went out is written down"
    _case(tmp_path, monkeypatch, check)


def test_someone_who_cannot_work_is_not_suggested(tmp_path, monkeypatch, codex_login_on):
    async def check(org, rt, ceo, dev):
        gpt = org.hire(kind="worker", tier="gpt_coder", title="Page Engineer", specialty="", parent_id=ceo.id, by="human")
        org.cfg["hiring"]["max_reports"] = 2
        assert gpt.id in _block(org, ceo, dev) and "can hire" not in _block(org, ceo, dev)
        for field, value, before in (("status", "paused", "idle"), ("status", "error", "idle"), ("stuck", True, False)):
            setattr(gpt, field, value)
            assert not _block(org, ceo, dev) and not plan_share.line(org, ceo)
            setattr(gpt, field, before)
    _case(tmp_path, monkeypatch, check)


def test_a_claude_engineer_is_hired_only_with_a_reason(tmp_path, monkeypatch, codex_login_on):
    async def check(org, rt, ceo, dev):
        job = dict(kind="worker", description="Builds pages")
        err, said = await _do(rt, "hire", **job, title="Page Engineer", tier="coder")
        assert err and "Hire on tier gpt_coder" in said
        for more in (dict(title="Page Engineer", tier="gpt_coder"), dict(title="Writer", tier="senior"),
                     dict(title="Picture Checker", tier="coder", why_claude="Looks at pictures")):
            assert not (await _do(rt, "hire", **job, **more))[0]
        assert sorted(a.tier for a in org.reports(ceo.id)) == ["coder", "coder", "gpt_coder", "senior"]
    _case(tmp_path, monkeypatch, check)


def test_moving_someone_from_gpt_to_claude_needs_a_reason_too(tmp_path, monkeypatch, codex_login_on):
    async def check(org, rt, ceo, dev):
        gpt = org.hire(kind="worker", tier="gpt_coder", title="Page Engineer", specialty="", parent_id=ceo.id, by="human")
        for name, args in (("set_tier", dict(tier="coder")), ("fire", dict(replace=True, new_tier="coder"))):
            err, said = await _do(rt, name, agent_id=gpt.id, reason="Too slow", **args)
            assert err and "Use tier gpt_coder" in said and gpt.alive and gpt.tier == "gpt_coder"
        assert not plan_share.block(org, ceo, "fire", dict(agent_id=dev.id, replace=True, new_tier="coder")), "already Claude"
        assert not plan_share.block(org, ceo, "fire", dict(agent_id=gpt.id, new_tier="coder")), "nobody comes in"
        assert not (await _do(rt, "set_tier", agent_id=gpt.id, tier="coder", reason="Too slow", why_claude="It failed twice"))[0]
        assert gpt.tier == "coder"
    _case(tmp_path, monkeypatch, check)


def test_the_boss_is_not_asked_to_approve_a_call_that_comes_back(tmp_path, monkeypatch, codex_login_on):
    async def check(org, rt, ceo, dev):
        asked = []

        async def approve(name, args):
            asked.append(name)
        monkeypatch.setattr(rt, "approve", approve)
        job = dict(kind="worker", title="Page Engineer", description="Builds pages", tier="coder")
        assert (await _do(rt, "hire", **job))[0] and not asked
        assert not (await _do(rt, "hire", **job, why_claude="Looks at pictures"))[0] and asked == ["hire"]
    _case(tmp_path, monkeypatch, check)


def test_the_briefing_says_it_and_the_system_prompt_stays_the_same(tmp_path, monkeypatch, codex_login_on):
    async def check(org, rt, ceo, dev):
        before = prompts.leader_system(org, ceo)
        assert "Claude 46%, ChatGPT 1%" in prompts.briefing(org, ceo, [])
        _plans(org, claude=5, gpt=40)
        assert "Plan use now" not in prompts.briefing(org, ceo, [])
        assert prompts.leader_system(org, ceo) == before
    _case(tmp_path, monkeypatch, check)


def _level(org, monkeypatch): _plans(org, claude=14, gpt=10)
def _gpt_week_fuller(org, monkeypatch): _plans(org, claude=46, gpt=80)
def _no_gpt_reading(org, monkeypatch): org.ledger.gpt_plan = {}
def _no_claude_reading(org, monkeypatch): org.ledger.plan = {}
def _gpt_covers(org, monkeypatch):
    org.cfg["codex"]["backup"] = True
    org.ledger.claude_limit = {"limits": {"": {"until": time.time() + 3600, "resets": time.time() + 3600, "text": "limit"}}}
def _gpt_at_limit(org, monkeypatch): codex_login.note_limit()
def _local(org, monkeypatch): org.brain_mode = "local"
def _gpt_does_it_all(org, monkeypatch): org.cfg["codex"]["primary"] = True
def _api_key(org, monkeypatch):
    org.cfg["claude_code"]["use_subscription"] = False
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")


@pytest.mark.parametrize("change", [_level, _gpt_week_fuller, _no_gpt_reading, _no_claude_reading, _gpt_covers, _gpt_at_limit, _local,
                                    _gpt_does_it_all, _api_key])
def test_nothing_is_asked_when_it_would_not_help(tmp_path, monkeypatch, codex_login_on, change):
    async def check(org, rt, ceo, dev):
        assert _block(org, ceo, dev) and plan_share.line(org, ceo)
        change(org, monkeypatch)
        assert not _block(org, ceo, dev) and not plan_share.line(org, ceo)
    _case(tmp_path, monkeypatch, check)


def test_the_weekly_window_counts_too(tmp_path, monkeypatch, codex_login_on):
    async def check(org, rt, ceo, dev):
        _plans(org, claude=2, week=70, gpt=20)
        assert plan_share.use(org) == (70, 20)
    _case(tmp_path, monkeypatch, check)


def test_a_full_team_without_a_gpt_engineer_and_a_chosen_model_are_left_alone(tmp_path, monkeypatch, codex_login_on):
    async def check(org, rt, ceo, dev):
        writer = org.hire(kind="worker", tier="senior", title="Writer", specialty="", parent_id=ceo.id, by="human")
        assert not _block(org, ceo, writer)
        org.cfg["hiring"]["max_reports"] = 2
        assert not _block(org, ceo, dev)
        org.cfg["hiring"]["max_reports"] = 6
        assert _block(org, ceo, dev)
        assert not plan_share.block(org, ceo, "assign_task", dict(JOB, agent_id=dev.id, research_only=True))
        dev.model_choice = "coder:claude-opus-5-6"
        assert not _block(org, ceo, dev)
    _case(tmp_path, monkeypatch, check)
