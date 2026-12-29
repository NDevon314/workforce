from types import SimpleNamespace

from fastapi.testclient import TestClient

from conftest import make_cfg, run
from workforce.activity_monitor import business, steps
from workforce import parked
from workforce.models import Agent, LogEntry, Question, Task
from workforce.org import Org
from workforce.server import create_app


def test_activity_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    with TestClient(create_app(make_cfg(tmp_path))) as client:
        r = client.get("/api/activity")
        assert r.headers["cache-control"] == "no-store"
        assert r.json()["businesses"][0]["staff"]


def test_monitor_states_and_history():
    a = Agent("a", "Morgan", "worker", "Engineer", "basic", "mock", "mock",
              status="acting", current_task_id="t", queue=["next"], progress=0)
    a.log.append(LogEntry(20, "tool", "read_file private instructions"))
    left = Agent("b", "Former", "worker", "Engineer", "basic", "mock", "mock", status="fired")
    tasks = {k: Task(k, k, "private instructions", "human", "a", status=status)
             for k, status in [("t", "in_progress"), ("next", "queued"), ("past", "done"), ("wait", "blocked")]}
    org = SimpleNamespace(tasks=tasks, agents={"a": a, "b": left}, questions={}, halted=False, _busy_inbox=Org._busy_inbox)
    result = business("demo", "Demo", org)
    row, = result["staff"]
    assert row["state"] == "working" and row["task"] == "t" and row["progress"] == 0
    assert row["steps"] == [{"text": "Reading a file", "at": 20}]
    assert row["queue"] == ["next"] and row["recent"][0]["title"] == "past"
    assert result["blocked"][0]["owner"] == "Morgan"
    assert "private instructions" not in str(result)
    a.stuck = True
    assert business("demo", "Demo", org)["staff"][0]["state"] == "blocked"
    org.halted = True
    assert business("demo", "Demo", org)["staff"][0]["state"] == "paused"


def test_steps_are_in_plain_words_without_repeats():
    a = Agent("a", "Morgan", "worker", "Engineer", "basic", "mock", "mock")
    org = SimpleNamespace(tasks={}, agents={"a": a})
    long = 'write_file {"path": "shop/price-list.md", "content": "' + "x" * 600
    for i, text in enumerate([long, long, 'web_search {"query": "bike bells"}', 'Bash {"command": "dir", "description": "Look at the folder"}']):
        a.log.append(LogEntry(i, "tool", text))
    assert [x["text"] for x in steps(org, a)] == ["Look at the folder", "Searching the web: bike bells", 'Writing "price list"']


def test_a_business_says_what_it_does_or_waits_for(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        for x in list(org.agents.values()):
            org.pause(x.id)
        w = org.hire(kind="worker", tier="local", title="Painter", specialty="", parent_id=ceo.id, by="human")
        org.pause(w.id)
        say = lambda: business("b", "Bike Shop", org)["now"]
        assert say()["state"] == "quiet"
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Paint the bell", instructions="Paint")
        w.queue.remove(t.id)
        org.start_task(t, w)
        w.status = "acting"
        assert say() == {"state": "working", "text": "1 person working now."}
        w.status = "idle"
        org.complete(t.id, by=w.id, result="WAITING FOR: the go-ahead\nReady.", ok=True)
        for x in org.agents.values():
            x.inbox.clear()
        got = say()
        assert got["state"] == "standstill" and "1 job parked until the" in got["text"] and "the go-ahead" in got["text"]
        org.questions["q"] = Question("q", ceo.id, "human", "Red or blue?")
        assert say()["state"] == "you" and not parked.standstill(org)
        org.questions.clear()
        t.waiting_for, t.infra = "", "the Claude plan's rate limit"
        assert say()["state"] == "held"
        org.complete(t.id, by="human", result="Done.", ok=True)
        got = business("b", "Bike Shop", org)
        assert got["done_count"] == 1 and got["done_today"][0]["who"] == "Painter"
        await org.stop()
    run(go())
