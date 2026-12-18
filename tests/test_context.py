"""Context watch: how full each agent's context is, restarts with a fresh context, runaways, and the Chief of Staff."""
import asyncio

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for

from workforce import prompts
from workforce.config import context_window
from workforce.org import Org, OrgError
from workforce.server import create_app


async def _org(tmp_path, **limits):
    cfg = make_cfg(tmp_path)
    cfg["limits"].update(limits)
    org = Org(cfg)
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    w = org.hire(kind="worker", tier="local", title="Writer", specialty="", parent_id=ceo.id, by="human")
    org.pause(w.id)          # the test drives its task by hand
    t = org.assign(by=ceo.id, assignee_id=w.id, title="Write chapter 3", instructions="x")
    org.start_task(t, w)
    return org, ceo, w, t


def _alerts(org):
    """Context-watch alerts sent so far (the Chief of Staff's mock brain empties its inbox as it works)."""
    if not hasattr(org, "_sent"):
        org._sent = []
        real = org.notify

        def spy(target, ev, wake=True):
            org._sent.append((target, ev))
            return real(target, ev, wake)
        org.notify = spy
    return [ev for target, ev in org._sent if "CONTEXT WATCH" in ev.get("text", "")]


def test_context_windows():
    cfg = make_cfg(__import__("pathlib").Path("."), mock=False)
    assert context_window(cfg, "local") == 16384
    assert context_window(cfg, "senior") == 200_000
    cfg["tiers"]["local"]["num_ctx"] = 32768
    assert context_window(cfg, "local") == 32768
    cfg["tiers"]["senior"]["context_window"] = 1_000_000
    assert context_window(cfg, "senior") == 1_000_000
    assert context_window(cfg, "openclaw") == 0, "unknown: OpenClaw manages its own"


def test_context_is_tracked_and_the_chief_of_staff_is_warned_once(tmp_path):
    async def go():
        org, ceo, w, t = await _org(tmp_path, ctx_restart_pct=0)
        cos = org.comms_agent()
        _alerts(org)
        org.note_model_call(w, 8000, "local")
        assert (w.ctx_tokens, w.ctx_window, w.ctx_pct) == (8000, 16384, 48.8)
        assert w.to_dict()["ctx_pct"] == 48.8 and not _alerts(org)
        org.note_model_call(w, 12000, "local")
        org.note_model_call(w, 12500, "local")
        assert len(_alerts(org)) == 1 and "73% full" in _alerts(org)[0]["text"]
        watch = prompts.context_watch(org)
        assert w.name in watch and "context 76%" in watch and t.id in watch
        assert w.name in prompts.comms_briefing(org, cos, [])
        org.note_model_call(w, 4000, "local")     # back under: the next crossing alerts again
        org.note_model_call(w, 13000, "local")
        assert len(_alerts(org)) == 2
        await org.stop()
    run(go())


def test_restart_gives_the_same_task_back_with_handoff_notes(tmp_path):
    async def go():
        org, ceo, w, t = await _org(tmp_path)
        w.progress = 40
        org.log(w, "tool", "write_file {\"path\": \"book/ch3.md\"}")
        org.note_model_call(w, 12000, "local")
        msg = org.restart_agent(w.id, by=ceo.id, reason="context nearly full")
        assert "fresh context" in msg and w.alive and t.assignee_id == w.id
        assert t.status == "queued" and w.queue[0] == t.id and w.current_task_id is None
        assert t.restarts == 1 and w.restarts == 1 and w.ctx_pct == 0
        notes = t.handoff_notes
        assert "fresh context" in notes and "Write chapter 3" in notes and "40%" in notes and "book/ch3.md" in notes
        assert any("restarted Writer" in f.text or f"restarted {w.name}" in f.text for f in org.feed)
        await org.stop()
    run(go())


def test_who_may_restart(tmp_path):
    async def go():
        org, ceo, w, t = await _org(tmp_path)
        other = org.hire(kind="leader", tier="manager", title="VP", specialty="", parent_id=None, by="human")
        with pytest.raises(OrgError, match="not in your organization"):
            org.restart_agent(w.id, by=other.id)
        org.restart_agent(w.id, by=org.comms_agent().id, reason="runaway")     # the Chief of Staff watches everyone
        w.stuck, w.stuck_infra = True, "Ollama being unreachable"
        with pytest.raises(OrgError, match="won't fix"):
            org.restart_agent(w.id, by=ceo.id)
        assert "leader" in org.restart_agent(ceo.id, by="human")
        await org.stop()
    run(go())


def test_automatic_restart_at_90_percent_then_left_to_the_chief_of_staff(tmp_path):
    async def go():
        org, ceo, w, t = await _org(tmp_path, max_ctx_restarts=1)
        _alerts(org)
        org.note_model_call(w, 15500, "local")       # 95%
        assert await wait_for(lambda: t.restarts == 1, timeout=2)
        assert t.status == "queued" and any("restarted" in f.text and "95%" in f.text for f in org.feed)
        org.start_task(t, w)
        org.note_model_call(w, 15500, "local")
        await asyncio.sleep(0.05)
        assert t.restarts == 1, "no more automatic restarts than max_ctx_restarts"
        assert any("after 1 automatic restarts" in e["text"] for e in _alerts(org))
        await org.stop()
    run(go())


def test_runaways_are_flagged(tmp_path):
    async def go():
        org, ceo, w, t = await _org(tmp_path, runaway_steps=5, ctx_warn_pct=0, ctx_restart_pct=0)
        _alerts(org)
        for _ in range(4):
            org.note_model_call(w, 100, "local")
        w.progress = 20                                # reporting progress resets the count
        for _ in range(5):
            org.note_model_call(w, 100, "local")
        assert not w.runaway
        org.note_model_call(w, 100, "local")
        assert "5 model calls without reporting progress" in w.runaway
        assert len(_alerts(org)) == 1 and "runaway" in _alerts(org)[0]["text"]

        # Far above the median task's tokens.
        for i in range(5):
            done = org.assign(by=ceo.id, assignee_id=w.id, title=f"small {i}", instructions="x")
            done.status, done.tokens = "done", 10_000
        w.runaway, w.progress_step = "", w.task_steps
        t.tokens = 80_000
        org.note_model_call(w, 100, "local")
        assert "8x the median" in w.runaway
        org.start_task(t, w)
        assert w.runaway == "", "a new run starts clean"
        await org.stop()
    run(go())


def test_restart_mid_run_finishes_the_same_task(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path, think_min_s=0.3, think_max_s=0.4))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=ceo.id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="Write", instructions="Write a poem")
        assert await wait_for(lambda: t.status == "in_progress", timeout=5)
        org.restart_agent(w.id, by="human", reason="testing")
        assert await wait_for(lambda: t.status == "done", timeout=20), t.status
        assert t.assignee_id == w.id and t.restarts == 1 and w.alive
        assert any("RESTARTED" in e.text for e in w.log)
        await org.stop()
    run(go())


def test_restart_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        ceo = c.app.state.org.top_leaders()[0]
        r = c.post(f"/api/agents/{ceo.id}/restart", json={"reason": "testing"}).json()
        assert r["ok"] and "fresh briefing" in r["text"]
        agent = next(a for a in c.get("/api/state").json()["agents"] if a["id"] == ceo.id)
        assert {"ctx_tokens", "ctx_pct", "ctx_window", "restarts", "runaway"} <= set(agent)
        assert c.post("/api/agents/nobody/restart", json={}).status_code >= 400
