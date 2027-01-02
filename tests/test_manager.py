"""The manager over all businesses (manager.py)."""
import json
import time

import pytest
from conftest import make_cfg, run
from fastapi.testclient import TestClient

from workforce import evals, ultra
from workforce.models import OrgError, Task
from workforce.providers.base import Reply
from workforce.server import create_app


@pytest.fixture
def app(tmp_path, monkeypatch):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        for name in ("Bike Shop", "Kite Shop"):
            c.post("/api/companies", json={"name": name})
        c.m, c.orgs, c.asked, c.says = c.app.state.manager, c.app.state.companies.orgs, [], {}

        async def call(org, tier, system, user, label, **kw):
            c.asked.append(user)
            return Reply(text=json.dumps(c.says)), None
        monkeypatch.setattr(evals, "_call", call)
        yield c


def _task(org, tid, title, instructions="secret instructions", **kw):
    lead = org.top_leaders()[0]
    org.tasks[tid] = Task(tid, title, instructions, lead.id, **kw)
    return org.tasks[tid]


def _asked(org):
    """What the boss asked for. The staff may already be at work on it and add directives of their own."""
    return sum(d.from_id == "human" for d in org.directives.values())


def _plan(org, pct, hours=4.0):
    org.ledger.plan = {"windows": {"five_hour": {"pct": pct, "resets_at": time.time() + hours * 3600}}}


def test_off_until_the_boss_turns_it_on_and_kept(app):
    assert app.get("/api/manager").json()["on"] is False
    assert app.post("/api/manager", json={"on": True}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert app.post("/api/manager", json={"on": True}).json()["on"] is True
    from workforce.manager import Manager
    assert Manager(app.app.state.companies).s["on"] is True


def test_a_report_uses_only_kinds_and_businesses_that_exist(app):
    _task(app.orgs["bike-shop"], "tk_a", "Paint the red bike")
    app.says = {"report": "The Bike Shop is busy.", "suggestions": [
        {"kind": "pause", "business": "kite-shop", "text": "Pause the Kite Shop", "why": "Nothing to do."},
        {"kind": "delete", "business": "kite-shop", "text": "Delete it"},
        {"kind": "pause", "business": "nope", "text": "Pause it"},
        {"kind": "tell", "business": "bike-shop", "text": "Tell them"}]}
    v = app.post("/api/manager/run").json()
    assert v["report"] == "The Bike Shop is busy." and [s["text"] for s in v["suggestions"]] == ["Pause the Kite Shop"]
    assert "Paint the red bike" in app.asked[0] and "secret instructions" not in app.asked[0]
    assert not app.orgs["kite-shop"].halted, "pausing waits for the click"
    assert app.post(f"/api/manager/{v['suggestions'][0]['id']}/do").json()["suggestions"] == []
    assert app.orgs["kite-shop"].halted


def test_an_answer_that_cannot_be_read_changes_nothing(app, monkeypatch):
    async def call(*a, **kw):
        return Reply(text="no idea"), None
    monkeypatch.setattr(evals, "_call", call)
    assert app.post("/api/manager/run").status_code == 400
    assert app.get("/api/manager").json()["busy"] is False


def test_it_stops_only_a_real_repeat_that_nobody_started(app):
    org = app.orgs["bike-shop"]
    app.m.set_on(True)
    _task(org, "tk_keep", "Draw the spring poster", status="in_progress", first_started_ts=1.0)
    _task(org, "tk_same", "Draw the  spring poster", status="queued")
    _task(org, "tk_begun", "Draw the spring poster again", status="queued", first_started_ts=1.0)
    _task(org, "tk_other", "Answer the supplier", status="queued")
    _task(org, "tk_old", "Oil the chains", status="done")
    _task(org, "tk_redo", "Oil the chains", status="queued")
    app.says = {"report": "", "repeats": [{"business": "bike-shop", "stop": t, "keep": "tk_keep"} for t in ("tk_same", "tk_begun", "tk_other")]
                + [{"business": "bike-shop", "stop": "tk_redo", "keep": "tk_old"}]}
    did = app.post("/api/manager/run").json()["did"]
    assert org.tasks["tk_same"].status == "cancelled" and org.tasks["tk_begun"].open and org.tasks["tk_other"].open
    assert org.tasks["tk_redo"].open, "asked for again on purpose"
    assert len(did) == 1 and did[0]["undo"] and "before it started" in did[0]["text"]
    before = _asked(org)
    assert app.post(f"/api/manager/{did[0]['id']}/undo").json()["did"][0]["undo"] is False
    assert _asked(org) == before + 1
    assert app.post(f"/api/manager/{did[0]['id']}/undo").status_code == 400


def test_ultra_goes_off_only_when_the_limit_runs_low(app):
    bike, kite = app.orgs["bike-shop"], app.orgs["kite-shop"]
    bike.set_ultra(True, auto=True)
    kite.set_ultra(True)
    _plan(bike, 40)
    assert not app.m.ease_off(time.time()) and bike.ultra
    _plan(bike, 80)
    assert app.m.ease_off(time.time()) and not kite.ultra
    assert bike.ultra and bike.ultra_auto and ultra.why_resting(bike), "Automatic rests by itself"
    assert not app.m.ease_off(time.time()), "only Automatic is left"
    did = app.get("/api/manager").json()["did"]
    app.post(f"/api/manager/{did[0]['id']}/undo")
    assert bike.ultra and bike.ultra_auto and kite.ultra and not kite.ultra_auto


def test_it_looks_by_itself_only_when_due_changed_and_there_is_room(app):
    async def go():
        m, org = app.m, app.orgs["bike-shop"]
        app.says = {"report": "Fine."}
        _plan(org, 90)
        assert not await m.run() and not app.asked
        _plan(org, 10)
        assert await m.run() and len(app.asked) == 1
        assert not await m.run(), "not due yet"
        m.s.update(at=0, tried=0)
        assert not await m.run(), "nothing changed"
        org.ultra = True
        assert await m.run() and len(app.asked) == 2
        m.busy = True
        with pytest.raises(OrgError):
            await m.run(force=True)
    run(go())


def test_much_alike_is_only_a_suggestion_and_so_is_everything_while_off(app):
    org = app.orgs["bike-shop"]
    _task(org, "tk_keep", "Translate the leaflet", "Into Dutch", status="queued")
    _task(org, "tk_like", "Translate the leaflet", "Into Danish", status="queued")
    _task(org, "tk_same", "Translate the leaflet", "Into  Dutch", status="queued")
    app.says = {"report": "", "repeats": [{"business": "bike-shop", "stop": "tk_same", "keep": "tk_keep"}]}
    v = app.post("/api/manager/run").json()
    assert org.tasks["tk_same"].open and not v["did"] and [s["kind"] for s in v["suggestions"]] == ["stop"], "it's off"
    app.m.set_on(True)
    _task(org, "tk_one", "Translate chapter 1", "Translate the named chapter", status="queued")
    _task(org, "tk_two", "Translate chapter 2", "Translate the named chapter", status="queued")
    app.says["repeats"] = [{"business": "bike-shop", "stop": "tk_two", "keep": "tk_one"}]
    assert not app.post("/api/manager/run").json()["did"] and org.tasks["tk_two"].open
    app.says["repeats"] = [{"business": "bike-shop", "stop": "tk_like", "keep": "tk_keep"}]
    v = app.post("/api/manager/run").json()
    assert org.tasks["tk_like"].open and v["suggestions"][0]["button"] == "Stop the repeat"
    v = app.post(f"/api/manager/{v['suggestions'][0]['id']}/do").json()
    assert not org.tasks["tk_like"].open and v["did"] and not v["suggestions"]


def test_a_business_kept_to_local_models_stays_out(app):
    bike = app.orgs["bike-shop"]
    _task(bike, "tk_a", "Private recipe", status="queued")
    _task(bike, "tk_b", "Private recipe", status="queued")
    bike.set_local_only(True, reason="test")
    app.m.set_on(True)
    app.says = {"report": "", "repeats": [{"business": "bike-shop", "stop": "tk_a", "keep": "tk_b"}],
                "suggestions": [{"kind": "pause", "business": "bike-shop", "text": "Pause it"}]}
    v = app.post("/api/manager/run").json()
    assert "Private recipe" not in app.asked[0] and "Bike Shop" not in app.asked[0]
    assert not v["suggestions"] and not v["did"] and bike.tasks["tk_a"].open


def test_the_demo_gives_a_sample_report(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        assert c.post("/api/manager/run").json()["report"].startswith("Demo report")


def test_the_summary_says_which_big_tasks_are_finished(app):
    from workforce import daily_tokens
    from workforce.manager import SYSTEM, facts
    org = app.orgs["bike-shop"]
    t = _task(org, "tk_big", "Refit the shop page (not live yet)", status="done")
    daily_tokens.record(org, 5000, t, org.top_leaders()[0])
    row = next(b for b in facts(app.app.state.companies, time.time())["businesses"] if b["id"] == "bike-shop")
    assert row["most_tokens"] == ["Refit the shop page (not live yet) (done): 5000"] and "not how things stand now" in SYSTEM


def _say(app, text, **says):
    app.says = says
    return app.post("/api/manager/say", json={"text": text})


def test_the_boss_can_talk_to_it_and_only_a_click_does_something(app):
    _task(app.orgs["bike-shop"], "tk_a", "Paint the red bike", status="in_progress")
    tell = {"kind": "tell", "business": "bike-shop", "text": "Tell them to hurry", "message": "Please finish the red bike first."}
    v = _say(app, "How is the red bike?", reply="It's being painted.\n\nShall I hurry them?", suggestions=[tell, {"kind": "delete", "business": "bike-shop", "text": "Delete it"}]).json()
    assert [(x["who"], x["text"]) for x in v["chat"]] == [("you", "How is the red bike?"), ("manager", "It's being painted.\n\nShall I hurry them?")]
    assert [(x["kind"], x["chat"]) for x in v["suggestions"]] == [("tell", True)] and not v["on"] and not v["talking"]
    asked = json.loads(app.asked[0])
    assert asked["message"] == "How is the red bike?" and "Paint the red bike" in app.asked[0] and "secret instructions" not in app.asked[0]
    before = _asked(app.orgs["bike-shop"])
    v = _say(app, "Yes", reply="Press the button.", suggestions=[tell]).json()
    assert [x["text"] for x in json.loads(app.asked[1])["conversation"]] == ["How is the red bike?", "It's being painted.\n\nShall I hurry them?"]
    assert len(v["suggestions"]) == 1 and _asked(app.orgs["bike-shop"]) == before, "asked twice is one button"
    app.says = {"report": "Fine."}
    v = app.post("/api/manager/run").json()
    assert len(v["suggestions"]) == 1, "a report leaves the chat's buttons"
    app.post(f"/api/manager/{v['suggestions'][0]['id']}/do")
    assert _asked(app.orgs["bike-shop"]) == before + 1
    from workforce.manager import Manager
    assert len(Manager(app.app.state.companies).s["chat"]) == 4, "kept over a restart"
    assert app.post("/api/manager/forget").json()["chat"] == []


def test_a_message_without_an_answer_is_not_kept(app):
    assert _say(app, "Hello?", report="no reply in it").status_code == 400
    v = app.get("/api/manager").json()
    assert v["chat"] == [] and v["talking"] == ""
    assert _say(app, "   ", reply="x").status_code == 400 and len(app.asked) == 1
    assert app.post("/api/manager/say", json={"text": "Hi"}, headers={"Origin": "https://evil.example"}).status_code == 403
    app.m.talking = "one"
    assert _say(app, "two", reply="x").status_code == 400


def test_what_was_said_about_a_business_stays_here_once_it_is_local(app):
    bike = app.orgs["bike-shop"]
    _task(bike, "tk_a", "Private recipe", status="in_progress")
    app.says = {"report": "The private recipe is late.", "suggestions": [
        {"kind": "tell", "business": "bike-shop", "text": "Ask about the private recipe", "message": "How is it?"}]}
    app.post("/api/manager/run")
    _say(app, "What is late?", reply="The private recipe.")
    bike.set_local_only(True, reason="test")
    _say(app, "And now?", reply="Nothing.")
    assert "rivate recipe" in app.asked[1] and "rivate recipe" not in app.asked[2] and "Bike Shop" not in app.asked[2]


def test_the_demo_answers_in_the_chat(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        assert c.post("/api/manager/say", json={"text": "Hi"}).json()["chat"][1]["text"].startswith("Demo answer")


def test_a_question_brings_up_the_tasks_it_is_about(app):
    org = app.orgs["bike-shop"]
    _task(org, "tk_plan", "Refit the price page (not live yet)", status="done", result="Ready.", updated_ts=1.0)
    _task(org, "tk_live", "Put the price page live", status="done", result="It is on the website now.", updated_ts=2.0)
    _task(org, "tk_else", "Oil the chains", status="done", result="Oiled.")
    _say(app, "Is the price page live?", reply="Yes.")
    about = json.loads(app.asked[0])["tasks_about_this"]
    assert [x["result"] for x in about] == ["It is on the website now.", "Ready."] and "secret instructions" not in app.asked[0]


def test_a_paused_business_or_one_only_mentioned_stays_here_too_once_it_is_local(app):
    bike, kite = app.orgs["bike-shop"], app.orgs["kite-shop"]
    bike.halted = True
    hint = {"kind": "tell", "business": "kite-shop", "text": "Borrow the Bike Shop idea", "message": "Ask the Bike Shop."}
    app.says = {"report": "The Bike Shop is paused.", "suggestions": [hint]}
    app.post("/api/manager/run")
    _say(app, "Who is paused?", reply="The Bike Shop.", suggestions=[hint | {"message": "Look at the Bike Shop."}])
    _say(app, "Sure?", reply="Yes, the Bike Shop.")
    assert app.asked[2].count("Bike Shop") >= 4, "paused isn't private"
    bike.set_local_only(True, reason="test")
    _say(app, "And now?", reply="Nobody.")
    asked = json.loads(app.asked[3])
    assert "Bike" not in app.asked[3] and not asked["conversation"] and not asked["buttons_now"] and "last_report" not in asked
    _say(app, "Still nobody?", reply="Nobody.")
    assert "Bike" not in app.asked[4] and len(json.loads(app.asked[4])["conversation"]) == 2, "what came after goes along again"
    app.orgs.pop("kite-shop")
    assert not app.m._may_go({"saw": ["kite-shop"]}) and not app.m._may_go({}), "gone or unknown stays here"
    app.orgs["kite-shop"] = kite
