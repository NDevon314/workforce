"""The audit log (who did what) and directive task trees (every task done for a directive, as it was delegated)."""
import json

from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce.audit_api import directive_tree, read_audit
from workforce.org import Org
from workforce.server import create_app


async def _org(tmp_path):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False)
    for rt in org.runtimes.values():      # nobody acts on their own during these tests
        rt.pause()
    return org, org.top_leaders()[0]


def _hire(org, **kw):
    a = org.hire(by="human", **kw)
    org.runtimes[a.id].pause()
    return a


def _lines(org):
    return [json.loads(x) for x in (org.meta / "audit.jsonl").read_text(encoding="utf-8").splitlines()]


def test_hr_actions_and_answers_are_audited(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        w = _hire(org, kind="worker", tier=None, title="Illustrator", specialty="Line art", parent_id=ceo.id)
        org.coach("human", w.id, "Thick outlines.")
        org.coach(ceo.id, w.id, "Thick outlines, no shading.")
        org.set_tier("human", w.id, "junior", "simple pages")
        q_ids = org.report_to_boss(ceo.id, "Matte or gloss cover?", needs_reply=True)
        assert q_ids == []
        q = next(q for q in org.questions.values() if q.to_id == "human")
        org.answer(q.id, by="human", answer="Matte")
        org.fire(w.id, by="human", reason="Project finished")

        lines = _lines(org)
        acts = [(e["action"], e["actor"]["id"], e["entity"]["id"]) for e in lines]
        assert ("hire", "human", w.id) in acts
        assert ("fire", "human", w.id) in acts
        assert ("answer", "human", q.id) in acts
        coach = [e for e in lines if e["action"] == "coach"]
        assert coach[0]["detail"] == {"before": "", "after": "Thick outlines."}
        assert coach[1]["actor"] == {"id": ceo.id, "name": f"{ceo.name} (CEO)"}
        assert coach[1]["detail"]["before"] == "Thick outlines." and "no shading" in coach[1]["detail"]["after"]
        tier = next(e for e in lines if e["action"] == "tier")
        assert tier["detail"] == {"before": "senior", "after": "junior", "reason": "simple pages"}
        ans = next(e for e in lines if e["action"] == "answer")
        assert ans["detail"]["answer"] == "Matte" and "Matte or gloss" in ans["detail"]["question"]
        assert next(e for e in lines if e["action"] == "fire")["detail"]["reason"] == "Project finished"
        assert all({"ts", "actor", "action", "entity", "detail", "task_id"} <= set(e) for e in lines)

        newest = read_audit(org, agent=w.id)
        assert newest[0]["action"] == "fire" and newest[-1]["action"] == "hire", "newest first"
        assert [e["action"] for e in read_audit(org, action="coach,tier")] == ["tier", "coach", "coach"]
        assert len(read_audit(org, limit=2)) == 2
        assert read_audit(org, since=lines[-1]["ts"] + 1) == []
        await org.stop()
    run(go())


def test_audit_never_holds_secrets(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        fake = "sk-" + "ant-" + "abc123DEF456ghi789JKL0mno"
        org.coach("human", ceo.id, f"Use the key {fake} for the API.")
        text = (org.meta / "audit.jsonl").read_text(encoding="utf-8")
        assert fake not in text and "[REDACTED]" in text
        await org.stop()
    run(go())


def test_audit_endpoints_and_csv(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        ceo = c.app.state.org.top_leaders()[0]
        w = c.post("/api/hire", json={"kind": "worker", "title": "Tester", "parent_id": ceo.id}).json()
        assert c.post(f"/api/agents/{w['id']}/guidance", json={"text": "Be thorough"}).status_code == 200
        assert c.post(f"/api/agents/{w['id']}/fire", json={"reason": "done"}).status_code == 200
        r = c.get("/api/audit", params={"agent": w["id"]}).json()["entries"]
        assert [e["action"] for e in r] == ["fire", "coach", "hire"]
        r = c.get("/api/audit", params={"action": "coach"}).json()["entries"]
        assert len(r) == 1 and r[0]["detail"]["after"] == "Be thorough"
        csv = c.get("/api/audit.csv", params={"agent": w["id"]})
        assert csv.status_code == 200 and csv.headers["content-type"].startswith("text/csv")
        assert "attachment" in csv.headers["content-disposition"]
        rows = csv.text.strip().splitlines()
        assert rows[0].startswith("time,actor_id,actor,action,entity_id,entity,task_id,detail")
        assert len(rows) == 4 and ",fire," in rows[1] and "Tester" in rows[1]


def test_directive_id_follows_delegation(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        d = org.directive("Make a coloring book", to_id=ceo.id)
        vp = _hire(org, kind="leader", tier="manager", title="Head of Art", specialty="", parent_id=ceo.id)
        w = _hire(org, kind="worker", tier=None, title="Illustrator", specialty="", parent_id=vp.id)
        t1 = org.assign(by=ceo.id, assignee_id=vp.id, title="Run the art", instructions="All 20 pages")
        assert t1.directive_id == d.id, "the CEO's only open directive"
        t2 = org.assign(by=vp.id, assignee_id=w.id, title="Page 1", instructions="Draw a cat")
        assert t2.parent_task_id == t1.id and t2.directive_id == d.id, "inherited from the parent task"

        d2 = org.directive("Make a poster", to_id=ceo.id)
        t3 = org.assign(by=ceo.id, assignee_id=vp.id, title="Poster art", instructions="One poster", directive_id=d2.id)
        t4 = org.assign(by=vp.id, assignee_id=w.id, title="Poster", instructions="Draw it", parent_task_id=t3.id)
        assert t4.directive_id == d2.id
        org.cancel_task(t3.id, by="human", reason="Poster dropped")
        assert org.tasks[t4.id].status == "cancelled"
        t5 = org.assign(by=ceo.id, assignee_id=vp.id, title="Cover", instructions="The cover", directive_id=d.id)
        t6 = org.assign(by=vp.id, assignee_id=w.id, title="Cover sketch", instructions="Sketch")
        assert t6.parent_task_id is None and t6.directive_id == d.id, "all of the VP's open work serves d"

        tree = directive_tree(org, d.id)
        assert tree["directive"]["text"] == "Make a coloring book"
        roots = {n["id"]: n for n in tree["tasks"]}
        assert set(roots) == {t1.id, t5.id, t6.id}
        assert [c["id"] for c in roots[t1.id]["children"]] == [t2.id]
        assert roots[t1.id]["assignee"] == vp.name and roots[t1.id]["children"][0]["assignee"] == w.name
        assert tree["totals"]["tasks"] == 4
        poster = directive_tree(org, d2.id)
        assert [n["id"] for n in poster["tasks"]] == [t3.id] and poster["tasks"][0]["status"] == "cancelled"
        assert poster["tasks"][0]["children"][0]["id"] == t4.id
        audit = [e for e in _lines(org) if e["action"] == "cancel_task"]
        assert {e["entity"]["id"] for e in audit} == {t3.id, t4.id}
        assert next(e for e in audit if e["entity"]["id"] == t4.id)["actor"]["id"] == "system"
        await org.stop()
    run(go())


def test_chief_of_staff_briefs_are_in_the_boss_directive_tree(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        zoe = org.comms_agent()
        raw = org.directive("coloring book pls")
        assert raw.to_id == zoe.id
        brief = org.forward_directive(zoe.id, "Brief: a 20-page coloring book", origin_id=raw.id, to_id=ceo.id)
        vp = _hire(org, kind="leader", tier="manager", title="Head of Art", specialty="", parent_id=ceo.id)
        t = org.assign(by=ceo.id, assignee_id=vp.id, title="Art", instructions="Pages")
        assert t.directive_id == brief.id
        tree = directive_tree(org, raw.id)
        assert [n["id"] for n in tree["tasks"]] == [t.id] and tree["directive"]["briefs"] == [brief.id]
        assert directive_tree(org, brief.id)["directive"]["origin_text"] == "coloring book pls"
        acts = [e["action"] for e in _lines(org)]
        assert "directive" in acts and "brief" in acts
        await org.stop()
    run(go())


def test_old_state_without_directive_id_loads(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        w = _hire(org, kind="worker", tier=None, title="Writer", specialty="", parent_id=ceo.id)
        t = org.assign(by="human", assignee_id=w.id, title="Write", instructions="Words")
        await org.stop()
        path = org.meta / "state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for x in data["tasks"]:
            x.pop("directive_id", None)
        path.write_text(json.dumps(data), encoding="utf-8")
        org2 = Org(make_cfg(tmp_path))
        assert org2.load_state()
        assert org2.tasks[t.id].directive_id is None
    run(go())


def test_tree_endpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        ceo = c.app.state.org.top_leaders()[0]
        d = c.post("/api/directives", json={"text": "Plan a launch", "to_id": ceo.id}).json()
        r = c.get(f"/api/directives/{d['id']}/tree")
        assert r.status_code == 200
        body = r.json()
        assert body["directive"]["id"] == d["id"] and isinstance(body["tasks"], list)
        assert {"tasks", "done", "open", "failed", "tokens"} <= set(body["totals"])
        assert c.get("/api/directives/dr_nope/tree").status_code == 404
