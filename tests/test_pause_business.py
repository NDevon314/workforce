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
        told = next(str(e["text"]) for e in box if "Bucketbop" in str(e.get("text")))
        assert told.count("check your open tasks before you repeat") == 1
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


def test_messages_and_questions_survive_a_pause(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path, think_min_s=30, think_max_s=30)
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="local", title="Painter", specialty="paint", parent_id=ceo.id, by="human")
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Paint", instructions="Paint it")
        assert await wait_for(lambda: w.status == "thinking")
        org.notify(w.id, {"kind": "message", "text": "Use blue"})
        rt = org.runtimes[w.id]
        assert rt.take_notes() == ["Use blue"]              # read, then the task is cut short
        q = org.ask(w.id, "Matt or gloss?", to_id="human", blocking=True)
        gate = org.ask(w.id, "Run this?", to_id="human", blocking=True, approval=True, gated_tool="run_command")
        org._question_waits = {"q_x": [0.0, 1.0]}
        org._idle_since = org._capacity_idle_since = 1.0
        stopping = asyncio.ensure_future(org.halt())
        await asyncio.sleep(0)
        org.notify(w.id, {"kind": "message", "text": "Second coat too"})      # sent while everyone is being stopped
        await stopping
        assert w.notes == ["Use blue", "Second coat too"]
        assert q.status == "open" and gate.status == "expired"
        assert q.id in org.tasks[t.id].handoff_notes and t.status == "queued"
        org.answer(q.id, by="human", answer="Gloss")
        await org.stop()
        org = Org(cfg)                                      # Workforce closed and opened again, still paused
        await org.start(halted=True)
        notes = org.runtimes[w.id].pending_notes
        assert notes[:2] == ["Use blue", "Second coat too"] and "Gloss" in notes[2]
        org.unhalt()
        assert org._idle_since is None and org._capacity_idle_since is None and not org.__dict__.get("_question_waits")
        await org.stop()
    run(go())


def test_a_question_kept_by_a_pause_survives_later_restarts(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path, think_min_s=30, think_max_s=30)
        org = Org(cfg)
        await org.start(load=False)
        w = org.hire(kind="worker", tier="local", title="Painter", specialty="paint", parent_id=org.top_leaders()[0].id,
                     by="human")
        q = org.ask(w.id, "Matt or gloss?", to_id="human", blocking=True)
        other = org.ask(w.id, "Which brush?", to_id="human", blocking=True)
        org.answer(other.id, by="human", answer="The wide one")
        await org.halt()
        org.unhalt()
        await org.stop()
        org = Org(cfg)
        await org.start()
        assert org.questions[q.id].status == "open", "the worker was told not to ask it again"
        org.answer(q.id, by="human", answer="Gloss")
        assert "Gloss" in org.runtimes[w.id].pending_notes[-1]
        await org.stop()
    run(go())


def test_one_business_that_cant_save_doesnt_stop_the_others(tmp_path):
    app = create_app(make_cfg(tmp_path))
    with TestClient(app) as c:
        c.post("/api/companies", json={"name": "Bike Shop"})
        orgs = dict(app.state.companies.orgs)
        first = next(o for k, o in orgs.items() if k != "bike-shop")
        first.save_state = lambda: (_ for _ in ()).throw(OSError("disk full"))
    assert orgs["bike-shop"].started is False


def test_an_email_draft_stays_open_while_paused(tmp_path):
    from workforce import inbox

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        w = org.hire(kind="worker", tier="local", title="Writer", specialty="w", parent_id=org.top_leaders()[0].id, by="human")
        q, sending = inbox._ask_boss(org, w.id, "Send this email reply?"), inbox._ask_boss(org, w.id, "And this one?")
        sending.status = "answered"          # approved just now: it's on its way out in its own thread
        data = inbox.load(org)
        data["drafts"].update({q.id: {"status": "waiting"}, sending.id: {"status": "sending"}})
        inbox.save(org, data)
        await org.halt()
        assert q.status == "open"
        assert sending.status == "answered", "asking again would send it twice"
        await org.stop()
    run(go())


# ------------------------------------------------------------------ quitting closes Ollama and ComfyUI
OTHER = (r"C:\bots\python.exe C:\bots\main.py" if os.name == "nt" else "/opt/bots/python /opt/bots/main.py")


def _host(kind, url):
    return SimpleNamespace(kind=kind, url=url)


LOCAL = [_host("ollama", "http://localhost:11434"), _host("comfyui", "http://127.0.0.1:8188")]


@pytest.fixture
def comfy(tmp_path):
    """The command line of a ComfyUI install on port 8188."""
    d = tmp_path / "ComfyUI"
    (d / "comfy").mkdir(parents=True)
    (d / "main.py").write_text("")
    return f"python \"{(d / 'main.py').as_posix()}\" --port 8188"


@pytest.fixture
def ended(monkeypatch, comfy):
    """What would have been ended. No test touches a real process."""
    out = []
    monkeypatch.setattr(discover, "_end_ollama", lambda: out.append("ollama") or True)
    monkeypatch.setattr(discover, "_end", lambda pid: out.append(pid) or True)
    monkeypatch.setattr(discover, "_python_procs", lambda: [
        (11, comfy), (12, comfy), (13, "python train.py"), (14, comfy.replace("8188", "9000")),
        (18, comfy.replace("--port 8188", "--port=9000")), (15, OTHER), (16, OTHER + " --port 8188"),                          # someone else's main.py
        (17, r".\python_embeded\python.exe -s ComfyUI\main.py --windows-standalone-build")])
    return out


def _cfg(**over):
    return {"ollama": {"enabled": True, **over.get("ollama", {})}, "comfyui": {"enabled": True, **over.get("comfyui", {})}}


def test_quit_closes_this_computers_helpers(ended):
    assert discover.stop_helpers(_cfg(), LOCAL) == ["Ollama", "ComfyUI"]
    portable = [17] if os.name == "nt" else []      # the portable ComfyUI is Windows only, with its backslashes
    assert ended == ["ollama", 11, 12, *portable], "only the ComfyUI on Workforce's port, not other Python programs"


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
def test_another_open_workforce_keeps_them(ended, comfy, monkeypatch, line, other):
    monkeypatch.setattr(discover, "_python_procs", lambda: [(11, comfy), (21, line)])
    assert bool(discover.stop_helpers(_cfg(), LOCAL)) is not other


def test_only_the_real_app_closes_them_and_a_quick_restart_doesnt(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(discover, "stop_helpers", lambda cfg, hosts: calls.append(len(hosts)) or [])

    def session(real, body=None, serving=True):
        app = create_app(make_cfg(tmp_path))
        app.state.serving = lambda: serving
        with TestClient(app) as c:
            app.state.close_helpers = real
            app.state.request_exit = lambda: None
            if body is not None:
                assert c.post("/api/quit", json=body).json()["ok"]
    session(False, {})
    session(True, {"keep_helpers": True})
    session(True, serving=False)                # its port was taken: it never really ran
    assert calls == []
    session(True, {})
    session(True)                               # the window's X, or Ctrl+C
    assert len(calls) == 2
    log = discover._log_file("quit").read_text("utf8")
    assert "quick restart requested" in log and "never started listening" in log
    assert "Dashboard Quit requested. keep_helpers=False" in log and "Shutdown finished." in log


def test_quit_log_explains_why_ollama_was_skipped(ended, monkeypatch):
    discover.stop_helpers(_cfg(ollama={"enabled": False}), LOCAL)
    discover.stop_helpers(_cfg(ollama={"stop_on_quit": False}), LOCAL)
    discover.stop_helpers(_cfg(), [_host("ollama", "http://other.invalid:11434")])
    monkeypatch.setattr(discover, "_python_procs", lambda: [(999999, "python -m workforce --app --private=test-only")])
    assert discover.stop_helpers(_cfg(), LOCAL) == []
    log = discover._log_file("quit").read_text("utf8")
    for reason in ("Ollama is disabled", "stop_on_quit is off", "no local Ollama", "Another Workforce matched pid=999999"):
        assert reason in log
    assert "test-only" not in log and "ollama" not in ended


def test_ollama_stop_failures_are_logged_without_raw_output(monkeypatch):
    def fake(argv, **kwargs):
        if argv[-1] == "ollama app.exe":
            return SimpleNamespace(returncode=1, stderr=b"Access is denied private-output")
        raise discover.subprocess.TimeoutExpired(argv, 10)
    monkeypatch.setattr(discover, "IS_WINDOWS", True)
    monkeypatch.setattr(discover, "_python_procs", lambda: [])
    monkeypatch.setattr(discover.subprocess, "run", fake)
    assert discover.stop_helpers(_cfg(), LOCAL[:1]) == []
    log = discover._log_file("quit").read_text("utf8")
    assert "ollama app.exe returned 1 (access denied)" in log and "ollama.exe failed (TimeoutExpired)" in log
    assert "No Ollama stop command succeeded" in log and "private-output" not in log


def test_quit_log_disk_failure_does_not_stop_shutdown(monkeypatch, ended):
    def unavailable(name):
        raise OSError("full")
    monkeypatch.setattr(discover, "_log_file", unavailable)
    assert discover.stop_helpers(_cfg(), LOCAL[:1]) == ["Ollama"]
    assert ended == ["ollama"]


def test_starting_up_doesnt_start_ollama_twice(tmp_path, monkeypatch):
    """Staff ask for Ollama while Workforce is still starting it: no second start, no "had stopped" alert."""
    started = []
    monkeypatch.setattr(discover, "find_ollama", lambda: {"bin": "ollama", "app": None})
    monkeypatch.setattr(discover, "start_ollama", lambda found=None, env=None: started.append(1) or "Ollama")
    monkeypatch.setattr("workforce.setup_api._listening", lambda *a: False)
    cfg = make_cfg(tmp_path, mock=False)
    cfg["ollama"]["autostart"] = True

    async def go():
        app = create_app(cfg)
        pool = app.state.companies.compute

        async def down():
            for h in pool.hosts:
                h.up = False
        monkeypatch.setattr(pool, "refresh", down)
        monkeypatch.setattr(pool, "_shared_refresh", down)
        alerts = []
        pool.on_alert = alerts.append
        app.state.on_start()
        assert await wait_for(lambda: started)
        await pool.wait_until_up("ollama", 0)
        assert started == [1] and alerts == []
    run(go())


def test_a_failed_startup_check_still_lets_staff_start_ollama(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, mock=False)

    async def go():
        app = create_app(cfg)
        pool = app.state.companies.compute

        async def broken():
            raise RuntimeError("no network")
        monkeypatch.setattr(pool, "refresh", broken)
        app.state.on_start()
        assert await wait_for(lambda: any("Startup check" in n for n in pool.notes))
        assert not pool._autostart_ts
    run(go())


def test_a_page_that_is_closing_does_not_skip_the_rest_of_the_shutdown():
    """Closing the window closes its live connection, which made uvicorn stop before the app's own shutdown ran."""
    import uvicorn
    from workforce.app import Server, free_port
    done, closed = [], []

    async def app(scope, receive, send):
        assert scope["type"] == "lifespan"
        await receive()
        await send({"type": "lifespan.startup.complete"})
        await receive()
        done.append("saved and closed")
        await send({"type": "lifespan.shutdown.complete"})

    class Closing:
        transport = SimpleNamespace(close=lambda: closed.append(1))

        def shutdown(self):
            server.server_state.connections.discard(self)
            raise RuntimeError("connection is closing")
    server = Server(uvicorn.Config(app, host="127.0.0.1", port=free_port("127.0.0.1"), log_level="critical", lifespan="on"))

    async def go():
        job = asyncio.create_task(server.serve())
        await wait_for(lambda: server.started)
        server.server_state.connections.add(Closing())
        server.should_exit = True
        await asyncio.wait_for(job, 5)
    run(go())
    assert done == ["saved and closed"] and closed == [1]


def test_a_paused_businesss_questions_are_kept_but_not_shown(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path, think_min_s=30, think_max_s=30))) as c:
        companies = c.app.state.companies
        cid = companies.default_id
        org, h = companies.orgs[cid], {"x-company": cid}
        q = org.ask(org.top_leaders()[0].id, "Sell the Bucketbop mugs in blue?", to_id="human")

        def shown():
            box = c.get("/api/decisions").json()
            group = next(b for b in box["businesses"] if b["id"] == cid)
            bell = c.get("/api/notifications").json()
            assert c.get("/api/notifications?count=true").json()["unread"] == bell["unread"]
            return (box["count"], group["held"], companies.summary(cid)["questions"],
                    sum(n["kind"] == "question" for n in bell["items"]))

        assert shown() == (1, 0, 1, 1)
        assert c.post(f"/api/companies/{cid}/pause", headers=h).status_code == 200
        assert shown() == (0, 1, 0, 0)
        # Reading the bell meanwhile doesn't mark the hidden one as read.
        assert c.post("/api/notifications/read", json={"through": 10**9}).status_code == 200
        assert q.status == "open"
        assert c.post(f"/api/companies/{cid}/unpause", headers=h).status_code == 200
        assert shown() == (1, 0, 1, 1)
        assert c.get("/api/notifications").json()["unread"] >= 1


def test_pause_all_and_resume_all_leave_the_ones_paused_by_hand(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        first = c.get("/api/companies").json()["current"]
        for name in ("Bike Shop", "Kite Shop"):
            c.post("/api/companies", json={"name": name})
        c.post("/api/companies/kite-shop/pause")
        assert c.post("/api/pause-all", headers={"Origin": "https://evil.example"}).status_code == 403
        r = c.post("/api/pause-all").json()
        assert r["changed"] == 2 and not r["failed"] and all(x["paused"] for x in r["companies"])
        assert not any(_running(o) for o in c.app.state.companies.orgs.values())
        assert c.post("/api/pause-all").json()["changed"] == 0
    with TestClient(create_app(make_cfg(tmp_path))) as c:      # Workforce restarted
        orgs = c.app.state.companies.orgs
        assert all(o.halted for o in orgs.values())
        c.post("/api/companies/bike-shop/unpause")
        c.post("/api/companies/bike-shop/pause")
        assert c.post("/api/resume-all").json()["changed"] == 1
        assert _running(orgs[first]) and orgs["kite-shop"].halted
        assert orgs["bike-shop"].halted, "paused again by hand since"


def test_one_business_that_fails_to_pause_does_not_keep_the_others_going(tmp_path, monkeypatch):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        first = c.get("/api/companies").json()["current"]
        c.post("/api/companies", json={"name": "Bike Shop"})
        orgs = c.app.state.companies.orgs

        async def broken():
            raise OSError("disk")
        monkeypatch.setattr(orgs[first], "halt", broken)
        r = c.post("/api/pause-all").json()
        assert r["changed"] == 1 and len(r["failed"]) == 1 and orgs["bike-shop"].halted
        assert {x["id"]: x["paused"] for x in r["companies"]} == {first: False, "bike-shop": True}


def test_a_business_that_fails_to_resume_can_be_resumed_again(tmp_path, monkeypatch):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        first = c.get("/api/companies").json()["current"]
        c.post("/api/companies", json={"name": "Bike Shop"})
        orgs = c.app.state.companies.orgs
        c.post("/api/pause-all")

        def broken():
            raise OSError("disk")
        with monkeypatch.context() as m:
            m.setattr(orgs[first], "unhalt", broken)
            r = c.post("/api/resume-all").json()
        assert r["changed"] == 1 and len(r["failed"]) == 1
        assert {x["id"]: x["paused"] for x in r["companies"]} == {first: True, "bike-shop": False}
        assert c.post("/api/resume-all").json()["changed"] == 1 and _running(orgs[first])


def test_pause_all_again_after_one_was_started_by_itself(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        c.post("/api/companies", json={"name": "Bike Shop"})
        c.post("/api/pause-all")
        c.post("/api/companies/bike-shop/unpause")
        assert c.post("/api/pause-all").json()["changed"] == 1
        assert c.post("/api/resume-all").json()["changed"] == 2, "both were stopped by Pause all"
