"""Fewer tokens for the same work: leaders read reports together, and workers' steps use the cheaper cache."""
import asyncio
import time

import pytest

from conftest import make_cfg, run, wait_for

from workforce import prompts, runtime
from workforce.org import Org
from workforce.providers import claude_login


async def _leader(tmp_path, monkeypatch, gather):
    cfg = make_cfg(tmp_path)
    cfg["limits"]["leader_gather_s"] = gather
    org = Org(cfg)
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    rt, turns = org.runtimes[ceo.id], []

    async def run_turn(events):
        turns.append([e["text"] for e in events])
        return True
    monkeypatch.setattr(rt, "run_turn", run_turn)
    return org, ceo, rt, turns


def _tell(org, ceo, text, kind="task_done", **ev):
    org.notify(ceo.id, {"kind": kind, "from": "system", "text": text, **ev})


def test_reports_soon_after_a_turn_are_read_together(tmp_path, monkeypatch):
    async def go():
        org, ceo, rt, turns = await _leader(tmp_path, monkeypatch, 0.6)
        _tell(org, ceo, "first")
        assert await wait_for(lambda: turns == [["first"]], timeout=2), "nothing to wait for before the first turn"
        for text in ("bell", "horn"):
            _tell(org, ceo, text)
            await asyncio.sleep(0.05)
        assert len(turns) == 1 and "together" in ceo.activity
        assert await wait_for(lambda: turns[1:] == [["bell", "horn"]], timeout=3)
        await org.stop()
    run(go())


@pytest.mark.parametrize("ev", [{"kind": "question"}, {"kind": "directive"}, {"kind": "task_failed"}, {"kind": "alert"},
                                {"kind": "message", "from": "human"}])
def test_what_cannot_wait_starts_a_turn_at_once_with_the_rest(tmp_path, monkeypatch, ev):
    async def go():
        org, ceo, rt, turns = await _leader(tmp_path, monkeypatch, 60)
        _tell(org, ceo, "first")
        assert await wait_for(lambda: len(turns) == 1, timeout=2)
        _tell(org, ceo, "bell")
        await asyncio.sleep(0.1)
        began = time.monotonic()
        _tell(org, ceo, "now", **ev)
        assert await wait_for(lambda: turns[1:] == [["bell", "now"]], timeout=3) and time.monotonic() - began < 3
        await org.stop()
    run(go())


def test_a_leader_who_gathers_can_be_stopped(tmp_path, monkeypatch):
    async def go():
        org, ceo, rt, turns = await _leader(tmp_path, monkeypatch, 60)
        _tell(org, ceo, "first")
        assert await wait_for(lambda: len(turns) == 1, timeout=2)
        _tell(org, ceo, "bell")
        await asyncio.sleep(0.1)
        async with asyncio.timeout(5):
            await org.stop()
        assert [e["text"] for e in ceo.inbox] == ["bell"], "kept for the next start"
    run(go())


@pytest.mark.parametrize("kind, short", [("worker", True), ("leader", False)])
def test_only_workers_steps_use_the_short_cache(monkeypatch, kind, short):
    seen = {}

    async def start(*cmd, env, **kw):
        seen.update(env)
        raise OSError("stop here")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.delenv("FORCE_PROMPT_CACHING_5M", raising=False)
    rt = type("RT", (), {"agent": type("A", (), {"kind": kind})()})()
    with pytest.raises(claude_login.ProviderError):
        run(claude_login.ClaudeLoginProvider({"model": "m"}, {}, rt)._run(["claude"], "", "."))
    assert ("FORCE_PROMPT_CACHING_5M" in seen) == short


def test_everyone_is_told_to_be_sparing(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="senior", title="Kite Tester", specialty="", parent_id=ceo.id, by="human")
        assert prompts.SPARING in prompts.worker_system(org, w)
        assert "Never have a check checked" in prompts.leader_system(org, ceo)
        assert "One task, one outcome" in prompts.leader_system(org, ceo)
        assert "question" not in runtime.CAN_WAIT and "task_failed" not in runtime.CAN_WAIT
        await org.stop()
    run(go())
