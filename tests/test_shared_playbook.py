"""The Playbook all businesses share (shared_playbook.py): nothing crosses over without the boss's yes, new businesses
get it, it takes a fair share of a prompt, and a damaged or locked file loses nothing."""
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce.models import OrgError
from workforce.org import Org
from workforce.server import create_app
from workforce.shared_playbook import MAX_ACTIVE, MAX_SUGGESTED, SharedPlaybook
from workforce.tools.comms import finish
from workforce.tools.improve import record_lesson

SHORT = "Keep files the boss reads on a phone under one page."
EVIL = {"Origin": "https://evil.example"}


def _texts(org, query="write a page", n=None):
    return [l["text"] for l in org.relevant_lessons(query, n)]


def _fn(tool):
    return getattr(tool, "fn", None) or getattr(tool, "handler", None) or tool


def test_a_suggestion_reaches_other_businesses_only_after_the_yes(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        cos = c.app.state.companies
        bike = c.post("/api/companies", json={"name": "Bike Shop"}).json()["id"]
        first, other = cos.orgs[cos.default_id], cos.orgs[bike]
        for o in (first, other):
            o.lessons.clear()
        boss = first.top_leaders()[0]
        rt = SimpleNamespace(org=first, agent=boss)
        said = c.portal.call(_fn(record_lesson), rt, {"topic": "boss preferences", "lesson": SHORT, "all_businesses": True})
        assert "Suggested for all businesses" in said
        assert _texts(first) == [SHORT] and _texts(other) == []
        seen = c.get("/api/playbook", headers={"X-Company": bike}).json()["shared"]
        assert [(e["text"], e["status"]) for e in seen] == [(SHORT, "suggested")], "any business's Playbook shows it"
        assert c.get("/api/state", headers={"X-Company": bike}).json()["shared_lessons"] == seen
        url = f"/api/shared-lessons/{seen[0]['id']}"
        assert c.post(url + "/approve", json={"text": SHORT}, headers=EVIL).status_code == 403
        assert c.post(url + "/approve", json={"text": SHORT}, headers={"X-Company": bike}).json()["status"] == "active"
        assert c.post(url + "/approve", json={"text": SHORT}).status_code == 200, "a second tap is harmless"
        assert _texts(other) == [SHORT] and _texts(first) == [SHORT], "once, not twice, where it was learned"
        new = c.post("/api/companies", json={"name": "Bakery"}).json()["id"]
        assert SHORT in _texts(cos.orgs[new]), "a new business starts with it"
        c.post(url + "/edit", json={"text": "One page at most for the phone."})
        assert _texts(first) == _texts(other) == ["One page at most for the phone."]
        assert c.post(url + "/retire").status_code == 200
        assert _texts(other) == [] and _texts(first) == [SHORT]
        assert c.post(url + "/approve", json={"text": SHORT}).status_code == 400
        assert c.post("/api/shared-lessons/sl_no/approve", json={"text": "x"}).status_code == 404
        assert c.post(url + "/active").status_code == 422


def test_the_boss_shares_a_lesson_and_a_declined_one_stays_away(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        l = c.post("/api/lessons", json={"topic": "tests", "text": "Run it before you say it works.", "triggers": "python"}).json()
        s = c.post(f"/api/lessons/{l['id']}/share", json={"suggest": True}).json()
        assert s["status"] == "suggested" and s["triggers"] == ["python"]
        assert c.post(f"/api/shared-lessons/{s['id']}/decline").json()["status"] == "declined"
        assert c.portal.call(org.suggest_shared_lesson, "human", "x", "run it before you  say it works") is False
        assert org.shared.visible() == []
        assert c.post(f"/api/lessons/{l['id']}/share", json={}).json()["status"] == "active"
        assert c.post("/api/lessons/ls_no/share", json={}).status_code == 404


def test_finishing_a_task_can_suggest_its_lesson(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        org.shared = SharedPlaybook(tmp_path / "shared.json")
        rt = SimpleNamespace(org=org, agent=org.top_leaders()[0], finish_task=lambda *a: None)
        await _fn(finish)(rt, {"result": "done", "lesson": "Only here."})
        assert org.shared.entries == []
        await _fn(finish)(rt, {"result": "done", "lesson": SHORT, "lesson_for_all_businesses": True})
        assert [(e["topic"], e["status"]) for e in org.shared.entries] == [("how we work", "suggested")]
        await org.stop()
    run(go())


def test_places_in_a_prompt_and_limits(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        org.lessons.clear()
        sp = org.shared = SharedPlaybook(tmp_path / "shared.json")
        for i in range(10):
            sp.add(org, "general", f"Shared rule {i}.")
        assert len(_texts(org)) == 8, "a business with no lessons of its own gets them all"
        for i in range(20):
            org.record_lesson("human", "kites", f"Fold kite {i} well.")
        got = _texts(org, "kites")
        assert len(got) == 8 and sum(t.startswith("Shared") for t in got) == 2
        assert len(_texts(org, n=1)) == 1
        for i in range(MAX_SUGGESTED + 3):
            org.suggest_shared_lesson("human", "general", f"Idea {i}.")
        assert sum(e["status"] == "suggested" for e in sp.entries) == MAX_SUGGESTED
        for i in range(10, MAX_ACTIVE):
            sp.add(org, "general", f"Shared rule {i}.")
        with pytest.raises(OrgError, match="full"):
            sp.add(org, "general", "One too many.")
        with pytest.raises(OrgError, match="full"):
            e = next(e for e in sp.entries if e["status"] == "suggested")
            sp.approve(org, e["id"], e["text"])
        assert SharedPlaybook(sp.path).entries == sp.entries, "a restart keeps it"
        await org.stop()
    run(go())


def test_a_damaged_or_locked_file_is_never_written_over(tmp_path, monkeypatch):
    p = tmp_path / "shared.json"
    p.write_text("{cut sho", encoding="utf-8")
    assert SharedPlaybook(p).entries == []
    assert [x.read_text(encoding="utf-8") for x in tmp_path.glob("shared.json.bad-*")] == ["{cut sho"]
    good = json.dumps({"version": 1, "lessons": [{"id": "sl_1", "text": SHORT, "topic": "t", "status": "active"}]})
    p.write_text(good, encoding="utf-8")
    real = type(p).read_text

    def locked(self, *a, **k):
        if self == p:
            raise PermissionError("in use")
        return real(self, *a, **k)
    monkeypatch.setattr(type(p), "read_text", locked)
    sp = SharedPlaybook(p)
    org = SimpleNamespace(clean_triggers=lambda t: [], company_id="a", company_name="A", name_of=str, audit=lambda *a: None)
    with pytest.raises(OrgError, match="Couldn't read"):
        sp.add(org, "t", "New one.")
    monkeypatch.setattr(type(p), "read_text", real)
    assert p.read_text(encoding="utf-8") == good and sp.entries == []


def test_words_changed_on_another_device_arent_approved_unseen(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        l = c.post("/api/lessons", json={"topic": "t", "text": "First draft."}).json()
        s = c.post(f"/api/lessons/{l['id']}/share", json={"suggest": True}).json()
        url = f"/api/shared-lessons/{s['id']}"
        c.post(url + "/edit", json={"text": "Second draft."})
        assert c.post(url + "/approve", json={"text": "First draft."}).status_code == 400
        assert c.post(url + "/approve", json={}).status_code == 422
        assert c.app.state.org.shared.active() == []
        assert c.post(url + "/approve", json={"text": "Second draft."}).json()["status"] == "active"


def test_a_half_damaged_file_gives_what_is_good_once(tmp_path):
    p = tmp_path / "shared.json"
    rows = [{"id": "a", "text": SHORT, "status": "active"}, {"id": "b", "text": SHORT.upper(), "status": "active", "ts": 5},
            {"id": "a", "text": "Same id.", "status": "active"}, {"id": "c", "text": "Fine.", "status": "active", "ts": "x",
             "topic": 3, "triggers": 7}, "junk", {"id": "d", "text": 4, "status": "active"}]
    p.write_text(json.dumps({"lessons": rows}), encoding="utf-8")

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        org.lessons.clear()
        org.shared = SharedPlaybook(p)
        assert sorted(_texts(org)) == ["Fine.", SHORT]
        assert all(l["topic"] == "general" for l in org.relevant_lessons("x"))
        assert [json.loads(x.read_text(encoding="utf-8"))["lessons"] for x in tmp_path.glob("shared.json.bad-*")] == [rows]
        await org.stop()
    run(go())


def test_sharing_from_the_original_keeps_the_boss_edit(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        l = c.post("/api/lessons", json={"topic": "t", "text": "Ask Pat first."}).json()
        s = c.post(f"/api/lessons/{l['id']}/share", json={"suggest": True}).json()
        c.post(f"/api/shared-lessons/{s['id']}/edit", json={"text": "Ask first."})
        assert c.post(f"/api/lessons/{l['id']}/share", json={}).json()["text"] == "Ask first."


def test_sharing_never_costs_a_business_its_best_lessons(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        org.lessons.clear()
        ls = [org.record_lesson("human", "glue", f"Glue step {i}.") for i in range(12)]
        for i, l in enumerate(ls):
            l["ts"] = i
        best = set(_texts(org, "glue"))
        sp = org.shared = SharedPlaybook(tmp_path / "shared.json")
        for l in ls[6:]:
            sp.add(org, "glue", l["text"])
        got = _texts(org, "glue")
        assert set(got) == best and len(got) == 8
        sp.edit(org, sp.active()[-1]["id"], "Glue step 11, thinly.")
        got = _texts(org, "thin glue, thinly")
        assert "Glue step 11, thinly." in got and "Glue step 11." not in got
        org.record_lesson("human", "glue", "Glue step 11, thinly.")      # its own copy of the new words as well
        for n in (1, 2, 8, 20):
            assert len(set(_texts(org, "glue", n))) == len(_texts(org, "glue", n))
        sp.add(org, "kites", "Fly high.")
        assert _texts(org, "glue", 1) != ["Fly high."], "with one place, its own comes first"
        for i in range(3):
            sp.add(org, "glaze", f"Glaze teapot {i} twice.")
        sp.add(org, "books", "Embed fonts first.", ["pdf"])
        for i in range(10):
            org.record_lesson("human", "glaze", f"Glaze teapot and kiln {i}.")
        assert "Embed fonts first." in _texts(org, "Glaze the teapot in the kiln, then make a pdf")
        await org.stop()
    run(go())


def test_the_same_words_are_shared_once(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        sp = org.shared = SharedPlaybook(tmp_path / "shared.json")
        sp.decline(org, sp.add(org, "t", "Alpha rule.", suggested=True)["id"])
        b = sp.add(org, "t", "Beta rule.")
        sp.edit(org, b["id"], "Alpha rule.")
        assert sp.add(org, "t", "Alpha rule.")["id"] == b["id"] and len(sp.active()) == 1
        rt = SimpleNamespace(org=org, agent=org.top_leaders()[0])
        await _fn(record_lesson)(rt, {"topic": "t", "lesson": "Here only.", "all_businesses": "false"})
        assert not sp.find("Here only.")
        await org.stop()
    run(go())

def test_duplicate_generated_id_keeps_both_lessons_after_restart(tmp_path, monkeypatch):
    org = Org(make_cfg(tmp_path))
    book = SharedPlaybook(tmp_path / "shared.json")
    ids = iter(["sl_aaaaaa", "sl_aaaaaa", "sl_bbbbbb"])
    monkeypatch.setattr("workforce.shared_playbook.new_id", lambda prefix: next(ids))
    first = book.add(org, "general", "Keep summaries short.")
    second = book.add(org, "general", "Include the due date.")
    assert SharedPlaybook(book.path).entries == [first, second]
    assert first["id"] != second["id"]


def test_a_fact_about_the_computer_reaches_every_business_at_once_and_the_boss_can_stop_it(tmp_path):
    from workforce import prompts
    fact = "Training a model on the graphics card crashed its driver once: ask the boss before trying it."
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        cos = c.app.state.companies
        bike = c.post("/api/companies", json={"name": "Bike Shop"}).json()["id"]
        first, other = cos.orgs[cos.default_id], cos.orgs[bike]
        rt = SimpleNamespace(org=other, agent=other.top_leaders()[0])

        def note(text):
            return c.portal.call(_fn(record_lesson), rt, {"topic": "x", "lesson": text, "about_this_computer": True})
        before = len(other.lessons)
        assert note(fact) == note(fact.upper()) == "Every business reads it now." and len(other.lessons) == before
        assert [e["text"] for e in first.shared.facts()] == [fact] and any(fact in e.text for e in other.feed)
        for org in (first, other):
            assert prompts._lessons_block(org, "anything").count(fact) == 1 and fact not in _texts(org, "graphics card driver")
        for bad in ("Bike Shop keeps its films on W:.", "x" * 300):
            with pytest.raises(Exception):
                note(bad)
        entry = first.shared.facts()[0]
        assert c.post(f"/api/shared-lessons/{entry['id']}/retire").status_code == 200
        assert "stopped" in note(fact) and not first.shared.facts(), "staff can't bring back what the boss stopped"


def test_only_a_few_facts_about_the_computer(tmp_path):
    from workforce.shared_playbook import MAX_FACTS

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        book = SharedPlaybook(tmp_path / "shared.json")
        who = org.top_leaders()[0].id
        for i in range(MAX_FACTS):
            book.add_fact(org, who, f"Fact number {i}.")
        with pytest.raises(OrgError):
            book.add_fact(org, who, "One more.")
        assert len(SharedPlaybook(book.path).facts()) == MAX_FACTS
        await org.stop()
    run(go())


def test_everyone_is_told_which_folder_and_drive_is_theirs(tmp_path):
    from workforce import prompts

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        line = prompts.place_line(org)
        assert str(org.root.resolve()) in line and "they mean in this folder" in line
        boss = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=boss.id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="Note", instructions="Write")
        assert line in prompts.worker_system(org, w) and line in prompts.claude_code_prompt(org, w, t, [])
        assert line in prompts.leader_system(org, boss)
        await org.stop()
    run(go())
