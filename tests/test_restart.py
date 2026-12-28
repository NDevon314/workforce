"""Restarting keeps staff's work: conversations carry on (resume.py), and a restart waits for a good moment (restart.py)."""
import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for

from workforce import app as app_module, restart, resume
from workforce.models import IDLE, PAUSED
from workforce.org import Org
from workforce.providers.base import Provider, Reply, ToolCall
from workforce.server import create_app


class Scripted(Provider):
    """Plays back steps (lists of tool calls), then waits for ever. `gate` holds the next reply back."""
    name = "scripted"

    def __init__(self, *steps):
        super().__init__({"model": "scripted"})
        self.steps, self.seen, self.n = list(steps), [], 0
        self.gate = asyncio.Event()
        self.gate.set()
        self.waiting = False

    async def chat(self, system, messages, tools):
        self.seen.append(json.loads(json.dumps(messages)))
        self.waiting = True
        await self.gate.wait()
        if not self.steps:
            await asyncio.Event().wait()
        self.waiting = False
        self.n += 1
        return Reply(text=f"step {self.n}", tool_calls=[ToolCall(f"c{self.n}_{i}", name, args)
                                                       for i, (name, args) in enumerate(self.steps.pop(0))])


def note(path):
    return ("write_file", {"path": path, "content": "x"})


ASK = ("ask_manager", {"question": "Which colour?"})
DONE = ("finish", {"result": "made it"})


def script(org, agent, brain):
    rt = org.runtimes[agent.id]
    for tier in org.cfg["tiers"]:
        rt._providers[tier] = brain
    return rt


async def setup(tmp_path, *steps, org=None):
    org = org or Org(make_cfg(tmp_path))
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    org.pause(ceo.id)
    w = org.hire(kind="worker", tier="junior", title="Builder", specialty="", parent_id=ceo.id, by="human")
    brain = Scripted(*steps)
    script(org, w, brain)
    t = org.assign(by="human", assignee_id=w.id, title="Make a kite", instructions="Two sticks and paper.")
    return org, ceo, w, t, brain


async def again(tmp_path, *steps):
    """The restarted Workforce: a new Org from the saved state, with a brain ready before anyone works."""
    org = Org(make_cfg(tmp_path))
    brain = Scripted(*steps)
    org.load_state()
    spawn = org._spawn

    def scripted(a):
        spawn(a)
        script(org, a, brain)
    org._spawn = scripted
    org.load_state = lambda: True
    await org.start(load=True)
    return org, brain


def path_of(org, t):
    return org.meta / "resume" / f"{t.id}.json"


async def stopped_after_two_steps(tmp_path):
    org, ceo, w, t, brain = await setup(tmp_path, [note("a.txt")], [note("b.txt")])
    assert await wait_for(lambda: len(brain.seen) == 3)       # waiting for the third reply
    await org.stop()
    return org, w, t


def test_a_stopped_worker_carries_on_with_the_same_conversation(tmp_path):
    async def go():
        org, w, t = await stopped_after_two_steps(tmp_path)
        kept = json.loads(path_of(org, t).read_text("utf-8"))
        assert kept["agent"] == w.id and kept["task"] == t.id and kept["steps"] == 2
        org2, brain = await again(tmp_path, [DONE])
        t2 = org2.tasks[t.id]
        assert await wait_for(lambda: t2.status == "done")
        sent = brain.seen[0]
        assert sent[:-1] == kept["messages"], "the same conversation"
        assert sent[-1]["content"].startswith("Workforce was restarted.")
        assert [m["role"] for m in sent] == ["user", "assistant", "tool", "assistant", "tool", "user"]
        assert not path_of(org2, t).exists()
        a = org2.agents[w.id]
        assert a.task_steps == 3, "the two steps before still count"
        await org2.stop()
    run(go())


def test_what_a_cut_off_step_already_did_is_kept(tmp_path):
    async def go():
        org, ceo, w, t, brain = await setup(tmp_path, [note("a.txt")], [note("effect.txt"), ASK])
        assert await wait_for(lambda: any(q.status == "open" for q in org.questions.values()))
        assert (org.root / "effect.txt").exists() and not org.runtimes[w.id].busy_with()
        await org.stop()
        kept = json.loads(path_of(org, t).read_text("utf-8"))
        assert any("effect.txt" in x for x in kept["worked"])
        org2, brain = await again(tmp_path, [DONE])
        assert await wait_for(lambda: org2.tasks[t.id].status == "done")
        step, results = brain.seen[0][-3:-1]
        assert [c["args"].get("path") for c in step["tool_calls"]] == ["effect.txt"], "done, so it stays; the question goes"
        assert [r["id"] for r in results["results"]] == [step["tool_calls"][0]["id"]]
        await org2.stop()
    run(go())


def test_a_tool_call_without_its_result_is_dropped(tmp_path):
    async def go():
        org, ceo, w, t, brain = await setup(tmp_path, [note("a.txt")], [ASK])
        assert await wait_for(lambda: any(q.status == "open" for q in org.questions.values()))
        await org.stop()
        kept = json.loads(path_of(org, t).read_text("utf-8"))
        assert [m["role"] for m in kept["messages"]] == ["user", "assistant", "tool"]
        org2, brain2 = await again(tmp_path, [DONE])
        assert await wait_for(lambda: org2.tasks[t.id].status == "done")
        sent = brain2.seen[0]
        assert [m["role"] for m in sent] == ["user", "assistant", "tool", "user"]
        # the question is still open, and they're told not to ask it again
        q = next(q for q in org2.questions.values() if q.from_id == w.id)
        assert q.status == "open" and q.detached and q.id in sent[-1]["content"]
        assert resume.consistent(sent) == sent
        await org2.stop()
    run(go())


@pytest.mark.parametrize("how", ["instructions", "handoff", "assignee", "old", "damaged", "shape", "large"])
def test_a_changed_task_or_a_bad_file_starts_over(tmp_path, how, monkeypatch):
    async def go():
        org, w, t = await stopped_after_two_steps(tmp_path)
        path = path_of(org, t)
        data = json.loads(path.read_text("utf-8"))
        if how == "instructions":
            data["instructions"] = "Something else."
        elif how == "handoff":
            t.handoff_notes = "Now do it in blue."
            org.save_state()
        elif how == "assignee":
            data["agent"] = "someone"
        elif how == "old":
            data["ts"] -= 25 * 3600
        elif how == "shape":
            data["messages"][1]["tool_calls"] = [{"name": "x"}]
        elif how == "large":
            monkeypatch.setattr(resume, "MAX_BYTES", 10)
        path.write_text("{not json" if how == "damaged" else json.dumps(data), "utf-8")
        org2, brain = await again(tmp_path, [DONE])
        assert await wait_for(lambda: org2.tasks[t.id].status == "done")
        assert len(brain.seen[0]) == 1 and "Check the workspace" in brain.seen[0][0]["content"]
        assert not path.exists()
        assert any("Starting" in e.text and "over" in e.text for e in org2.agents[w.id].log)
        await org2.stop()
    run(go())


def test_notes_are_neither_lost_nor_told_twice(tmp_path):
    async def go():
        org, ceo, w, t, brain = await setup(tmp_path)
        brain.gate.clear()
        assert await wait_for(lambda: brain.waiting)
        brain.steps = [[note("a.txt")]]
        w.notes.append("Use red paper.")           # read before the second step
        brain.gate.set()
        assert await wait_for(lambda: len(brain.seen) == 2 and brain.waiting)
        w.notes.append("Add a tail.")              # not read yet
        await org.stop()
        assert w.notes == ["Use red paper.", "Add a tail."], "kept in case the task starts over"
        org2, brain2 = await again(tmp_path, [DONE])
        assert await wait_for(lambda: org2.tasks[t.id].status == "done")
        said = json.dumps(brain2.seen[0])
        assert said.count("Use red paper.") == 1 and said.count("Add a tail.") == 1
        assert not org2.agents[w.id].notes
        await org2.stop()
    run(go())


def test_pausing_a_business_keeps_the_conversation_too(tmp_path):
    async def go():
        org, ceo, w, t, brain = await setup(tmp_path, [note("a.txt")])
        assert await wait_for(lambda: len(brain.seen) == 2)
        await org.halt()
        assert path_of(org, t).exists()
        brain.steps = [[DONE]]
        script(org, w, brain)
        org.unhalt()
        assert await wait_for(lambda: org.tasks[t.id].status == "done")
        assert brain.seen[-1][-1]["content"].startswith("Workforce was restarted.")
        await org.stop()
    run(go())


def test_closed_and_missing_tasks_are_forgotten(tmp_path):
    async def go():
        org, w, t = await stopped_after_two_steps(tmp_path)
        (path_of(org, t).parent / "t_gone.json").write_text("{}")
        t.status = "cancelled"
        resume.sweep(org)
        assert not list(path_of(org, t).parent.iterdir())
    run(go())


class Door:
    """A stand-in app for the controller: notes that it was asked to close."""

    def __init__(self):
        from types import SimpleNamespace
        self.closed = []
        self.state = SimpleNamespace(request_exit=lambda: self.closed.append(1), keep_helpers=False, close_helpers=True)


class Business:
    def __init__(self, org):
        self.ledger, self.orgs = org.ledger, [org]

    def active_orgs(self):
        return self.orgs


def test_waits_for_the_step_then_holds_and_cancel_carries_on(tmp_path):
    async def go():
        org, ceo, w, t, brain = await setup(tmp_path, [note("a.txt")])
        brain.gate.clear()
        rt = org.runtimes[w.id]
        assert await wait_for(lambda: brain.waiting)
        app, q = Door(), org.bus.subscribe()
        r = restart.Restarter(app, Business(org))
        got = r.begin(10, False)
        assert got["active"] and got["waiting"][0]["name"] == w.name and got["waiting"][0]["business"] == org.company_name
        first = got["deadline_ts"]
        assert r.begin(20, True)["deadline_ts"] > first and not r.start_again, "only the deadline changes"
        r.closing = True                      # keep it from closing while we look at who is stopped
        r._job.cancel()
        r.closing = False
        late = org.assign(by="human", assignee_id=w.id, title="Later", instructions="Not now.")
        brain.gate.set()
        assert await wait_for(lambda: rt.held)
        assert not rt.busy_with() and w.status != PAUSED and len(brain.seen) == 1
        brain.steps = [[DONE], [DONE]]
        r.cancel()
        r.begin(10, False)                    # asked again at once: it waits, and closes when it can
        assert r._job and not r._job.done()
        r.cancel()
        assert await wait_for(lambda: org.tasks[t.id].status == "done" and org.tasks[late.id].status == "done")
        assert not r.status()["active"] and not app.closed
        seen = [e["type"] for e in iter(lambda: None if q.empty() else q.get_nowait(), None)]
        assert "restart" in seen
        await org.stop()
    run(go())


def test_nobody_starts_and_a_leader_finishes_the_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(restart, "LOOK_S", 0.02)

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        brain = Scripted([("update_notebook", {"content": "a"})], [("end_turn", {"summary": "ok"})])
        brain.gate.clear()
        rt = script(org, ceo, brain)
        org.notify(ceo.id, {"kind": "nudge", "text": "Look around."})
        assert await wait_for(lambda: brain.waiting)
        app = Door()
        r = restart.Restarter(app, Business(org))
        assert [x["name"] for x in r.begin(10, False)["waiting"]] == [ceo.name]
        w = org.hire(kind="worker", tier="junior", title="Builder", specialty="", parent_id=ceo.id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="Later", instructions="Not now.")
        brain.gate.set()
        assert await wait_for(lambda: app.closed)
        assert ceo.turns == 1 and ceo.last_turn_summary == "ok" and not rt.busy_with()
        assert org.tasks[t.id].status == "queued" and r.status()["closing"]
        with pytest.raises(ValueError):
            r.cancel()
        await org.stop()
    run(go())


def test_at_the_deadline_it_closes_anyway_and_waiting_counts_as_ready(tmp_path, monkeypatch):
    monkeypatch.setattr(restart, "LOOK_S", 0.02)

    async def go():
        org, ceo, w, t, brain = await setup(tmp_path, [ASK])
        rt = org.runtimes[w.id]
        assert await wait_for(lambda: any(q.status == "open" for q in org.questions.values()))
        assert not rt.busy_with(), "only waiting for an answer"
        rt.shadow_status = "acting"
        assert rt.busy_with()
        rt.queued = True
        assert not rt.busy_with(), "only waiting for the graphics card"
        rt.queued = False
        app = Door()
        r = restart.Restarter(app, Business(org))
        r.begin(0.005, False)
        assert not app.closed
        assert await wait_for(lambda: app.closed, timeout=5)
        await org.stop()
    run(go())


def test_a_running_command_is_waited_for(tmp_path):
    async def go():
        org, ceo, w, t, brain = await setup(tmp_path)
        assert await wait_for(lambda: brain.waiting)
        rt = org.runtimes[w.id]
        rt.held = True
        assert not rt.busy_with()

        class Job:
            id = "job_1"
            def running(self):
                return True
            def end(self):
                pass
        rt.jobs["job_1"] = Job()
        assert rt.busy_with() == "Running a command"
        rt.held = False
        await org.stop()
    run(go())


def test_an_owner_paused_person_stays_paused(tmp_path):
    async def go():
        org, ceo, w, t, brain = await setup(tmp_path, [note("a.txt")])
        assert await wait_for(lambda: len(brain.seen) == 2)
        org.pause(w.id)
        app = Door()
        r = restart.Restarter(app, Business(org))
        r.begin(10, False)
        assert await wait_for(lambda: app.closed)
        await org.stop()
        org2, brain2 = await again(tmp_path, [DONE])
        a = org2.agents[w.id]
        assert a.status == PAUSED and org2.runtimes[w.id].paused and not brain2.seen
        assert org2.agents[ceo.id].status == PAUSED
        org2.resume(w.id)
        assert await wait_for(lambda: org2.tasks[t.id].status == "done")
        assert brain2.seen[0][-1]["content"].startswith("Workforce was restarted.")
        await org2.stop()
    run(go())


def test_routes(tmp_path, monkeypatch):
    monkeypatch.setattr(restart, "LOOK_S", 0.02)
    monkeypatch.delattr(app_module, "start_new_copy", raising=False)
    app = create_app(make_cfg(tmp_path))
    with TestClient(app) as c:
        assert c.get("/api/restart").json() == {"active": False, "waiting": [], "deadline_ts": None, "closing": False}
        assert c.post("/api/restart", json={"start_again": False}).status_code == 400       # can't stop itself
        closed = []
        app.state.request_exit = lambda: closed.append(1)
        r = c.post("/api/restart", json={"minutes": 0})
        assert r.status_code == 400 and "start_again" in r.json()["detail"] and not app.state.companies.ledger.restarting
        bad = {"Origin": "https://evil.example"}
        assert c.post("/api/restart", json={}, headers=bad).status_code == 403
        assert c.delete("/api/restart", headers=bad).status_code == 403
        assert c.delete("/api/restart").json()["active"] is False
        started = []
        monkeypatch.setattr(app_module, "start_new_copy", lambda: started.append(1), raising=False)
        assert c.post("/api/restart", json={"minutes": 0, "start_again": True}).json()["active"]
        for _ in range(150):
            if closed:
                break
            time.sleep(0.02)
        assert started == [1] and closed == [1] and app.state.keep_helpers
        assert c.get("/api/restart").json()["closing"]
        assert c.delete("/api/restart").status_code == 400


def test_a_new_copy_that_fails_leaves_workforce_open(tmp_path, monkeypatch):
    monkeypatch.setattr(restart, "LOOK_S", 0.02)

    def fail():
        raise OSError("no")
    monkeypatch.setattr(app_module, "start_new_copy", fail, raising=False)

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        app = Door()
        r = restart.Restarter(app, Business(org))
        r.begin(0, True)
        assert await wait_for(lambda: not r.active)
        await asyncio.sleep(0.6)
        assert not app.closed and not org.ledger.restarting and not r.closing
        assert org.agents[org.top_leaders()[0].id].status != PAUSED
        await org.stop()
    run(go())


def test_a_file_that_cannot_be_removed_is_used_once(tmp_path, monkeypatch):
    async def go():
        org, w, t = await stopped_after_two_steps(tmp_path)
        with monkeypatch.context() as m:
            m.setattr(type(tmp_path), "unlink", lambda *a, **k: (_ for _ in ()).throw(PermissionError("in use")))
            assert resume.take(org, w, t) and resume.take(org, w, t) is None
        resume.sweep(org)
        assert not list((org.meta / "resume").iterdir())
    run(go())

@pytest.mark.parametrize("mid_write", [False, True])
def test_kill_and_resume(tmp_path, mid_write):
    """Kill a live worker after a second change, optionally during its next checkpoint."""
    import subprocess
    import sys
    from pathlib import Path

    child = """
import asyncio, sys, time
from pathlib import Path
from test_restart import setup, note, path_of, wait_for, resume

async def main(root):
    org, _, w, t, brain = await setup(root, [note('first.txt')], [note('later.txt')])
    assert await wait_for(lambda: len(brain.seen) == 3 and path_of(org, t).exists())
    org.save_state()
    if sys.argv[2] == 'True':
        def interrupted(path, data):
            with path.with_suffix('.tmp').open('wb') as f:
                f.write(b'{"messages":[')
                f.flush()
                (root / 'ready').touch()
                time.sleep(60)
        resume._stage = interrupted
        rt = org.runtimes[w.id]
        rt._next_save = 0
        resume.checkpoint(org, rt)
    else:
        (root / 'ready').touch()
    await asyncio.Event().wait()
asyncio.run(main(Path(sys.argv[1])))
"""
    proc = subprocess.Popen([sys.executable, "-c", child, str(tmp_path), str(mid_write)],
                            cwd=Path(__file__).resolve().parent)
    try:
        deadline = time.monotonic() + 25
        while not (tmp_path / "ready").exists():
            assert proc.poll() is None and time.monotonic() < deadline
            time.sleep(.05)
    finally:
        proc.kill()
        proc.wait(timeout=10)

    if not mid_write:       # the later step in the same tick of the clock as the save
        state, = tmp_path.rglob("state.json")
        kept, = [p for p in tmp_path.rglob("resume/*.json")]
        d = json.loads(kept.read_text(encoding="utf-8"))
        logs = [e for x in json.loads(state.read_text(encoding="utf-8"))["agents"] if x["id"] == d["agent"] for e in x["log"]]
        d["ts"] = max(e["ts"] for e in logs if e["kind"] == "tool")
        kept.write_text(json.dumps(d), encoding="utf-8")

    async def verify():
        org, brain = await again(tmp_path, [DONE])
        try:
            assert await wait_for(lambda: brain.seen)
            sent = brain.seen[0]
            assert [m["text"] for m in sent if m["role"] == "assistant"] == ["step 1"]
            assert "Later tool attempts include: write_file" in sent[-1]["content"]
            assert not list((org.meta / "resume").glob("*.tmp"))
        finally:
            await org.stop()
    run(verify())


def test_slow_checkpoint_cannot_block_next_step_or_replace_planned_save(tmp_path, monkeypatch):
    import threading
    release = threading.Event()
    original = resume._stage

    def slow(path, data):
        if data.get("checkpoint"):
            assert release.wait(15)
        return original(path, data)

    async def go():
        monkeypatch.setattr(resume, "_stage", slow)
        org, _, w, t, brain = await setup(tmp_path, [note("first.txt")], [note("later.txt")])
        rt = org.runtimes[w.id]
        try:
            assert await wait_for(lambda: len(brain.seen) == 3)
            assert rt._saving and not rt._saving.done()
            await org.stop()
        finally:
            release.set()
        await rt._saving
        saved = json.loads(path_of(org, t).read_text("utf8"))
        assert saved["steps"] == 2 and not saved.get("checkpoint")
        assert not list(path_of(org, t).parent.glob("*.tmp"))
    run(go())


def test_an_update_can_leave_the_helpers_open(tmp_path, monkeypatch):
    monkeypatch.setattr(restart, "LOOK_S", 0.02)
    app = create_app(make_cfg(tmp_path))
    with TestClient(app) as c:
        closed = []
        app.state.request_exit = lambda: closed.append(1)
        assert c.post("/api/restart", json={"minutes": 0, "start_again": False, "keep_helpers": True}).json()["active"]
        for _ in range(150):
            if closed:
                break
            time.sleep(0.02)
        assert closed == [1] and app.state.keep_helpers
