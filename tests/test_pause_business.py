"""Pausing a whole business (nobody runs, nothing is scheduled, remembered), and quitting closing Ollama and ComfyUI."""
import asyncio
import json
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for

from workforce import discover
from workforce.org import Org
from workforce.server import create_app


def _busy(org):
    return [a for a in org.agents.values() if a.alive and a.status in ("thinking", "acting")]


def _doing(org):
    """Tasks a worker is doing now (a leader's own task stays in progress while its team does the work)."""
    return [t for t in org.tasks.values() if t.status == "in_progress" and org.agents[t.assignee_id].kind == "worker"]


def _running(org):
    return [rt for rt in org.runtimes.values() if any(t and not t.done() for t in (rt.main, rt.job))]


def test_pause_stops_everyone_and_unpause_carries_on(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path, think_min_s=0.05, think_max_s=0.1))
        await org.start(load=False)
        d = org.directive("Build a landing page for the bike shop")
        assert await wait_for(lambda: _doing(org))
        await org.halt()
        assert not _running(org) and not _busy(org)
        assert not _doing(org), "interrupted work is back in line"
        turns = {a.id: (a.turns, a.tokens_out) for a in org.agents.values()}
        boss = org.comms_agent() or org.top_leaders()[0]
        org.message("human", boss.id, "One more thing: make it blue")
        new = org.hire(kind="worker", tier="local", title="Painter", specialty="paint", parent_id=org.top_leaders()[0].id,
                       by="human")
        await asyncio.sleep(0.5)
        assert not _running(org), "a message or a new hire wakes nobody while the business is paused"
        assert turns == {i: (org.agents[i].turns, org.agents[i].tokens_out) for i in turns}
        assert any("make it blue" in str(e.get("text")) for e in boss.inbox), "the message waits"
        assert "make it blue" in (org.meta / "state.json").read_text(encoding="utf-8") or await wait_for(
            lambda: "make it blue" in (org.meta / "state.json").read_text(encoding="utf-8"), 8), "and it's saved"
        org.unhalt()
        assert await wait_for(lambda: not boss.inbox)
        assert org.runtimes[new.id].main is not None
        assert await wait_for(lambda: org.directives[d.id].status == "closed", 40), "the work is finished after the pause"
        await org.stop()
    run(go())


def test_pause_keeps_what_a_leader_was_dealing_with(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path, think_min_s=30, think_max_s=30))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        org.message("human", ceo.id, "The shop is called Bucketbop")
        assert await wait_for(lambda: ceo.status == "thinking" and not ceo.inbox)
        await org.halt()
        assert any("Bucketbop" in str(e.get("text")) for e in ceo.inbox)
        await org.halt()                       # twice changes nothing
        n = len(ceo.inbox)
        org.unhalt()
        assert await wait_for(lambda: ceo.status == "thinking")
        await org.stop()                       # quitting mid-turn keeps them too
        saved = json.loads((org.meta / "state.json").read_text(encoding="utf-8"))
        box = next(a for a in saved["agents"] if a["id"] == ceo.id)["inbox"]
        assert len(box) == n and any("Bucketbop" in str(e.get("text")) for e in box)
    run(go())


def test_someone_paused_by_hand_stays_paused(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        org.pause(ceo.id)
        await org.halt()
        org.unhalt()
        await asyncio.sleep(0.1)
        assert ceo.status == "paused" and org.runtimes[ceo.id].paused
        await org.stop()
    run(go())


def test_pause_is_per_business_and_remembered(tmp_path):
    cfg = make_cfg(tmp_path)
    with TestClient(create_app(cfg)) as c:
        first = c.get("/api/companies").json()["current"]
        c.post("/api/companies", json={"name": "Bike Shop"})
        assert c.post("/api/companies/bike-shop/pause", headers={"Origin": "https://evil.example"}).status_code == 403
        assert c.post("/api/companies/nope/pause").status_code == 400
        r = c.post("/api/companies/bike-shop/pause").json()
        assert r["paused"] is True and r["working"] == 0
        by_id = {x["id"]: x for x in c.get("/api/companies").json()["companies"]}
        assert by_id["bike-shop"]["paused"] and not by_id[first]["paused"]
        orgs = c.app.state.companies.orgs
        assert orgs["bike-shop"].halted and not orgs[first].halted
        assert not _running(orgs["bike-shop"]) and _running(orgs[first])
        assert c.get("/api/state", headers={"X-Company": "bike-shop"}).status_code == 200, "you can still look at it"
    with TestClient(create_app(make_cfg(tmp_path))) as c:      # Workforce restarted
        org = c.app.state.companies.orgs["bike-shop"]
        assert org.halted and org.agents and not _running(org)
        assert c.post("/api/companies/bike-shop/unpause").json()["paused"] is False
        assert not org.halted and _running(org)
        c.post("/api/companies/bike-shop/pause")
        c.post("/api/companies/bike-shop/archive")
        assert c.post("/api/companies/bike-shop/pause").status_code == 400, "archived"
        assert c.post("/api/companies/bike-shop/restore").json()["paused"] is False


# ------------------------------------------------------------------ quitting closes Ollama and ComfyUI
COMFY = (r"C:\comfy\python.exe C:\comfy\main.py" if os.name == "nt" else "/opt/comfy/python /opt/comfy/main.py") + " --port 8188"


def _host(kind, url):
    return SimpleNamespace(kind=kind, url=url)


LOCAL = [_host("ollama", "http://localhost:11434"), _host("comfyui", "http://127.0.0.1:8188")]


@pytest.fixture
def ended(monkeypatch):
    """What would have been ended. No test touches a real process."""
    out = []
    monkeypatch.setattr(discover, "_end_ollama", lambda: out.append("ollama") or True)
    monkeypatch.setattr(discover, "_end", lambda pid: out.append(pid) or True)
    monkeypatch.setattr(discover, "_python_procs", lambda: [(11, COMFY), (12, COMFY), (13, "python train.py"),
                                                            (14, COMFY.replace("8188", "9000"))])
    return out


def _cfg(**over):
    return {"ollama": {"enabled": True, **over.get("ollama", {})}, "comfyui": {"enabled": True, **over.get("comfyui", {})}}


def test_quit_closes_this_computers_helpers(ended):
    assert discover.stop_helpers(_cfg(), LOCAL) == ["Ollama", "ComfyUI"]
    assert ended == ["ollama", 11, 12], "only the ComfyUI on Workforce's port, not other Python programs"


def test_quit_leaves_other_machines_and_opted_out_programs(ended):
    lan = [_host("ollama", "http://192.168.1.50:11434"), _host("comfyui", "http://192.168.1.50:8188")]
    assert discover.stop_helpers(_cfg(), lan) == []
    off = {"stop_on_quit": False}
    assert discover.stop_helpers(_cfg(ollama=off, comfyui=off), LOCAL) == []
    assert discover.stop_helpers({**_cfg(), "mock_mode": True}, LOCAL) == []
    assert ended == []


@pytest.mark.parametrize("line,other", [
    (r'C:\wf\.venv\Scripts\python.exe -m workforce --app', True),
    (r'python.exe "C:\wf\.venv\Scripts\workforce.exe" --app', True),
    ("python -m workforce --mock", False),
    (r'C:\Users\me\workforce\.venv\Scripts\python.exe -m pytest', False)])
def test_another_open_workforce_keeps_them(ended, monkeypatch, line, other):
    monkeypatch.setattr(discover, "_python_procs", lambda: [(11, COMFY), (21, line)])
    assert bool(discover.stop_helpers(_cfg(), LOCAL)) is not other


def test_only_the_real_app_closes_them_and_a_quick_restart_doesnt(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(discover, "stop_helpers", lambda cfg, hosts: calls.append(len(hosts)) or [])

    def session(real, body=None):
        app = create_app(make_cfg(tmp_path))
        with TestClient(app) as c:
            app.state.close_helpers = real
            app.state.request_exit = lambda: None
            if body is not None:
                assert c.post("/api/quit", json=body).json()["ok"]
    session(False, {})
    session(True, {"keep_helpers": True})
    assert calls == []
    session(True, {})
    session(True)                               # the window's X, or Ctrl+C
    assert len(calls) == 2
