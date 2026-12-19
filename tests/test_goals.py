"""Business goals: the model, the API, the leader tools (update_goal, propose_goal), the briefing block, the idle
nudge, save/load (old saves too) and templates."""
import io
import json
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import goals, prompts
from workforce.org import Org, OrgError
from workforce.tools import ToolError


async def _org(tmp_path):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False)
    ceo, cos = org.top_leaders()[0], org.comms_agent()
    for a in (ceo, cos):
        org.runtimes[a.id].pause()        # nobody takes turns during the test
    return org, ceo, cos


async def _call(org, agent, tool, args):
    rt = org.runtimes[agent.id]
    return await rt.tools[tool].handler(rt, args)


def _audit(org):
    path = org.meta / "audit.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_model_targets_progress_and_validation(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        assert goals.parse_metric("10 sales") == ("sales", 10)
        assert goals.parse_metric("$500 revenue") == ("$ revenue", 500)
        assert goals.parse_metric("1,200 visitors") == ("visitors", 1200)
        assert goals.parse_metric("Order page live") == ("Order page live", None)
        g = goals.add(org, "  10 sales   in January ", metric="10 sales", due="2027-01-31", owner_id=ceo.id)
        assert (g["text"], g["metric"], g["target"], g["current"], g["due"], g["status"], g["owner_id"]) == \
            ("10 sales in January", "sales", 10, 0, "2027-01-31", "open", ceo.id)
        assert goals.add(org, "10 SALES in january")["id"] == g["id"], "the same goal twice is one goal"
        y = goals.add(org, "Site has an order page")
        assert y["target"] is None and goals.progress_text(y) == "not yet"
        with pytest.raises(OrgError):
            goals.add(org, "Bad date", due="Jan 15")
        with pytest.raises(OrgError):
            goals.add(org, "   ")
        with pytest.raises(OrgError):
            goals.add(org, "Owned by a ghost", owner_id="ag_nobody")
        with pytest.raises(OrgError):
            goals.add(org, "Negative", target=-3)
        goals.progress(org, g["id"], by="human", current=4, note="Four sold at the fair")
        assert g["status"] == "open" and goals.progress_text(g) == "4/10 sales (40%)" and "Four sold" in g["notes"]
        goals.progress(org, g["id"], by="human", current=10)
        assert g["status"] == "met", "reaching the target marks it met"
        assert any(f.text.startswith("Goal met: 10 sales in January") for f in org.feed)
        goals.update(org, y["id"], due="2020-01-01")
        assert goals.overdue(y) and goals.most_urgent(org)["id"] == y["id"]
        goals.update(org, g["id"], target=None, metric="Sold out")
        assert g["target"] is None and g["metric"] == "Sold out"
        goals.delete(org, y["id"])
        with pytest.raises(OrgError, match="No goal"):
            goals.get(org, y["id"])
        acts = [(e["action"], e["entity"]["name"]) for e in _audit(org) if e["action"].startswith("goal_")]
        assert ("goal_add", "10 sales in January") in acts and ("goal_progress", "10 sales in January") in acts
        assert ("goal_edit", "Site has an order page") in acts and ("goal_delete", "Site has an order page") in acts
        await org.stop()
    run(go())


def test_api_crud_and_csrf(tmp_path):
    from workforce.server import create_app
    evil = {"Origin": "https://evil.example"}
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        assert c.get("/api/goals").json()["goals"] == []
        assert c.post("/api/goals", json={"text": "x"}, headers=evil).status_code == 403
        r = c.post("/api/goals", json={"text": "First Etsy listing live", "metric": "1 listing", "due": "2027-01-15"})
        assert r.status_code == 200, r.text
        gid = r.json()["id"]
        assert (r.json()["target"], r.json()["metric"], r.json()["status"]) == (1, "listing", "open")
        assert c.post("/api/goals", json={"text": "Bad", "due": "soon"}).status_code == 400
        assert c.post("/api/goals", json={"text": "  "}).status_code == 400
        p = c.patch("/api/goals", json={"id": gid, "text": "First listing live", "owner_id": org.top_leaders()[0].id})
        assert p.status_code == 200 and p.json()["text"] == "First listing live" and p.json()["target"] == 1
        assert c.patch("/api/goals", json={"id": gid, "target": None}).json()["target"] is None, "null clears the target"
        assert c.patch("/api/goals", json={"id": gid, "target": 2}).json()["target"] == 2
        assert c.patch("/api/goals", json={"id": "gl_nope", "text": "x"}).status_code == 404
        assert c.patch("/api/goals", json={"id": gid, "status": "won"}).status_code == 400
        assert c.patch("/api/goals", json={"id": gid, "text": "y"}, headers=evil).status_code == 403
        assert c.post("/api/goals/progress", json={"id": gid, "current": 1}, headers=evil).status_code == 403
        pr = c.post("/api/goals/progress", json={"id": gid, "current": 2, "note": "Two listings up"})
        assert pr.status_code == 200 and pr.json()["status"] == "met"
        listed = c.get("/api/goals").json()
        assert listed["summary"] == {"met": 1, "total": 1, "overdue": 0} and "## Business goals" in listed["in_prompts"]
        assert c.get("/api/state").json()["goals"][0]["id"] == gid
        assert c.delete(f"/api/goals?id={gid}", headers=evil).status_code == 403
        assert c.delete(f"/api/goals?id={gid}").json() == {"ok": True}
        assert c.delete(f"/api/goals?id={gid}").status_code == 404
        acts = {e["action"] for e in _audit(org)}
        assert {"goal_add", "goal_edit", "goal_progress", "goal_delete"} <= acts


def test_tool_permissions(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        sales = org.hire(kind="leader", tier=None, title="Head of Sales", specialty="", parent_id=ceo.id, by="human")
        rep = org.hire(kind="worker", tier="junior", title="Seller", specialty="", parent_id=sales.id, by="human")
        art = org.hire(kind="leader", tier=None, title="Art Director", specialty="", parent_id=ceo.id, by="human")
        for a in (sales, art):
            org.runtimes[a.id].pause()
        for a in (ceo, cos, sales):
            tools = org.runtimes[a.id].tools
            assert "update_goal" in tools and "propose_goal" in tools, a.title
            assert not any(n in tools for n in ("add_goal", "delete_goal")), "leaders can't add or delete goals"
        assert "update_goal" not in org.runtimes[rep.id].tools and "propose_goal" not in org.runtimes[rep.id].tools
        team = goals.add(org, "10 sales in January", metric="10 sales", owner_id=rep.id)
        other = goals.add(org, "Cover art for book 2", owner_id=art.id)
        out = await _call(org, sales, "update_goal", {"goal_id": team["id"], "current": 3, "note": "3 sold"})
        assert "3/10 sales" in out and team["current"] == 3
        with pytest.raises(ToolError, match="another team"):
            await _call(org, sales, "update_goal", {"goal_id": other["id"], "status": "met", "note": "done?"})
        with pytest.raises(ToolError, match="Only the boss drops"):
            await _call(org, ceo, "update_goal", {"goal_id": other["id"], "status": "dropped", "note": "meh"})
        out = await _call(org, cos, "update_goal", {"goal_id": other["id"], "status": "met", "note": "Art approved"})
        assert other["status"] == "met" and "Art approved" in other["notes"]
        assert any(e["action"] == "goal_progress" and e["actor"]["id"] == cos.id for e in _audit(org))
        await org.stop()
    run(go())


def test_propose_goal_asks_the_boss_a_or_b(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        out = await _call(org, ceo, "propose_goal", {"text": "10 sales in January", "metric": "10 sales",
                                                     "due": "2027-01-31", "why": "Proves people buy"})
        q = next(q for q in org.questions.values() if q.text.startswith(goals.PROPOSAL_HEAD))
        assert q.id in out and q.to_id == "human" and q.from_id == ceo.id
        assert "A) Add" in q.text and "B) Don't" in q.text and "Target: 10 sales · due 2027-01-31" in q.text
        assert org.goals == [], "nothing is added before the boss says so"
        with pytest.raises(ToolError, match="already waiting"):
            await _call(org, ceo, "propose_goal", {"text": "10 sales in january"})
        ceo.inbox.clear()
        org.answer(q.id, by="human", answer="A")
        assert [g["text"] for g in org.goals] == ["10 sales in January"] and org.goals[0]["target"] == 10
        assert any("added your proposed goal" in e["text"] for e in ceo.inbox)
        add = next(e for e in _audit(org) if e["action"] == "goal_add")
        assert add["actor"]["id"] == "human" and "proposed by" in add["detail"]["source"]
        with pytest.raises(ToolError, match="already exists"):
            await _call(org, ceo, "propose_goal", {"text": "10 sales in January"})
        await _call(org, ceo, "propose_goal", {"text": "Launch a podcast"})
        q2 = org.open_questions_from(ceo.id)[-1]
        org.answer(q2.id, by="human", answer="B) Don't add it")
        await _call(org, ceo, "propose_goal", {"text": "Ship to Canada"})
        q3 = org.open_questions_from(ceo.id)[-1]
        ceo.inbox.clear()
        org.answer(q3.id, by="human", answer="Yes but only by March")
        assert [g["text"] for g in org.goals] == ["10 sales in January"], "only a plain A or yes adds a goal"
        assert any("only by March" in e["text"] for e in ceo.inbox), "other answers go back to the proposer"
        assert not org.goal_proposals
        assert goals.verdict("Don’t") == "skip" and goals.verdict("yes!") == "add" and goals.verdict("a") == "add"
        assert goals.verdict("A - not yet") == "other" and goals.verdict("B) Don't add it") == "skip"
        await org.stop()
    run(go())


def test_briefing_block_top_and_team_leaders(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        sales = org.hire(kind="leader", tier=None, title="Head of Sales", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[sales.id].pause()
        assert "Business goals" not in prompts.briefing(org, ceo, []), "no section without goals"
        goals.add(org, "First Etsy listing live", metric="1 listing", due="2020-01-15")
        goals.add(org, "10 sales in January", metric="10 sales", owner_id=sales.id, due="2099-01-31")
        for i in range(10):
            goals.add(org, f"Side goal {i}")
        block = goals.prompt_block(org)
        assert len(block.splitlines()) <= 8 and "(+7 more open goals)" in block
        assert block.splitlines()[2].endswith("OVERDUE") and "First Etsy listing live" in block.splitlines()[2]
        for text in (prompts.briefing(org, ceo, []), prompts.comms_briefing(org, cos, [])):
            assert "## Business goals (0/12 met)" in text and "OVERDUE" in text
        mine = prompts.briefing(org, sales, [])
        assert "## Business goals your team owns (0/1 met)" in mine and "10 sales in January" in mine
        assert "First Etsy listing" not in mine and "Side goal" not in mine
        assert "update_goal" in prompts.leader_system(org, ceo)
        await org.stop()
    run(go())


def test_idle_nudge_names_the_most_urgent_goal(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        org.cfg["mock_mode"] = False
        org.claude_via = "login"
        for rt in org.runtimes.values():
            rt.pause()
        for a in org.agents.values():
            a.status = "idle"
        for t in ("A", "B"):
            org.hire(kind="worker", tier="local", title=t, specialty="", parent_id=ceo.id, by="human").status = "idle"
        goals.add(org, "Newsletter list of 100", metric="100 subscribers")
        goals.add(org, "Order page live", due="2020-02-01")
        ceo.inbox.clear()
        t0 = time.time()
        org.check_idle_capacity(t0)
        org.check_idle_capacity(t0 + 1900)
        nudge = next(e["text"] for e in ceo.inbox if "SYSTEM CHECK" in e.get("text", ""))
        assert "Most urgent business goal:" in nudge and "Order page live" in nudge and "OVERDUE" in nudge
        org.cfg["mock_mode"] = True
        await org.stop()
    run(go())


def test_goals_and_proposals_survive_a_restart_and_old_saves_load(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        g = goals.add(org, "10 sales in January", metric="10 sales", due="2027-01-31", owner_id=ceo.id)
        goals.progress(org, g["id"], by="human", current=3, note="3 sold")
        q = goals.propose(org, ceo.id, "Order page live")
        await org.stop()
        org2 = Org(make_cfg(tmp_path))
        await org2.start(load=True)
        g2 = org2.goals[0]
        assert (g2["id"], g2["current"], g2["target"], g2["due"], g2["owner_id"]) == (g["id"], 3, 10, "2027-01-31", ceo.id)
        assert org2.snapshot()["goals"][0]["text"] == "10 sales in January"
        assert q.id in org2.goal_proposals and org2.questions[q.id].status == "open"
        org2.answer(q.id, by="human", answer="a")
        assert any(x["text"] == "Order page live" for x in org2.goals), "a proposal answered after a restart still adds"
        await org2.stop()
        path = org2.meta / "state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("goals")                          # a save from before goals existed
        data.pop("goal_proposals")
        path.write_text(json.dumps(data), encoding="utf-8")
        org3 = Org(make_cfg(tmp_path))
        await org3.start(load=True)
        assert org3.goals == [] and org3.goal_proposals == {} and goals.prompt_block(org3) == ""
        assert "Business goals" not in prompts.briefing(org3, org3.top_leaders()[0], [])
        await org3.stop()
        data["goals"] = [{"text": "Old shape", "target": "abc", "due": "nope"}, {"no": "text"}, "junk"]
        path.write_text(json.dumps(data), encoding="utf-8")
        org4 = Org(make_cfg(tmp_path))
        await org4.start(load=True)
        assert [(x["text"], x["target"], x["due"], x["status"], x["current"]) for x in org4.goals] == \
            [("Old shape", None, "", "open", 0)]
        await org4.stop()
    run(go())


def test_templates_carry_goals_as_targets(tmp_path, monkeypatch):
    from workforce.server import create_app
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    with TestClient(create_app(cfg)) as c:
        companies = c.app.state.companies
        src = companies.orgs[companies.default_id]
        for a in list(src.agents.values()):
            c.post(f"/api/agents/{a.id}/pause")
        ceo = next(a for a in src.agents.values() if a.title == "CEO")
        g = c.post("/api/goals", json={"text": "10 sales in January", "metric": "10 sales", "due": "2027-01-31",
                                       "owner_id": ceo.id}).json()
        c.post("/api/goals/progress", json={"id": g["id"], "current": 7})
        met = c.post("/api/goals", json={"text": "Order page live"}).json()
        c.post("/api/goals/progress", json={"id": met["id"], "status": "met"})
        gone = c.post("/api/goals", json={"text": "Podcast"}).json()
        c.patch("/api/goals", json={"id": gone["id"], "status": "dropped"})
        data = c.get(f"/api/companies/{src.company_id}/export").content
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            cj = json.loads(z.read("company.json"))
        assert [x["text"] for x in cj["goals"]] == ["10 sales in January", "Order page live"], "dropped goals stay behind"
        assert "current" not in cj["goals"][0] and "status" not in cj["goals"][0]
        r = c.post("/api/companies/import", files={"file": ("t.zip", data, "application/zip")})
        assert r.status_code == 200, r.text
        dst = companies.orgs[r.json()["id"]]
        got = {x["text"]: x for x in dst.goals}
        assert set(got) == {"10 sales in January", "Order page live"}
        assert all(x["current"] == 0 and x["status"] == "open" for x in got.values()), "targets, not results"
        sale = got["10 sales in January"]
        assert (sale["target"], sale["metric"], sale["due"]) == (10, "sales", "2027-01-31")
        assert dst.agents[sale["owner_id"]].title == "CEO" and sale["owner_id"] != ceo.id
        assert sale["id"] != g["id"]
