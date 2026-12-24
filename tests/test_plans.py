"""Plan approval: a big directive's leader sends the boss a short plan (submit_plan) and no work goes out until the boss
says A) Go. B) Change it sends a note back for a revision, C) Stop closes the directive. Plans survive a restart, and a
directive waiting on the boss's answer is never chased as a stall."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import decisions, plans, prompts
from workforce.models import Agent
from workforce.org import Org, OrgError
from workforce.tools import ToolError

LONG = "Build the shop: " + "a product page, a checkout and an order email for each of our colouring books. " * 6
STEPS = ["Designer: 3 product page mockups in shop/mockups/", "Engineer: build shop/index.html from the chosen mockup",
         "Writer: order email copy in shop/email.md"]


async def _org(tmp_path, **limits):
    cfg = make_cfg(tmp_path)
    cfg["limits"].update(limits)
    org = Org(cfg)
    await org.start(load=False)
    ceo, cos = org.top_leaders()[0], org.comms_agent()
    worker = org.hire(kind="worker", tier="junior", title="Designer", specialty="", parent_id=ceo.id, by="human")
    for a in (ceo, cos, worker):
        org.runtimes[a.id].pause()        # nobody takes turns during the test
    return org, ceo, cos, worker


async def _call(org, agent, tool, args):
    rt = org.runtimes[agent.id]
    return await rt.tools[tool].handler(rt, args)


def _assign(worker, d, **extra):
    return {"agent_id": worker.id, "title": "Mockups", "instructions": "Make 3 mockups.", "directive_id": d.id, **extra}


def _audit(org):
    path = org.meta / "audit.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_which_directives_need_a_plan(tmp_path):
    async def go():
        org, ceo, cos, _ = await _org(tmp_path)
        assert len(LONG) > 400
        assert org.directive("Fix the typo on the about page.", to_id=ceo.id).plan_state == ""
        big = org.directive(LONG, to_id=ceo.id)
        assert big.plan_state == "needed"
        assert org.directive("Small, but plan it first.", to_id=ceo.id, plan=True).plan_state == "needed"
        note = next(ev["text"] for ev in ceo.inbox if ev.get("ref") == big.id)
        assert "Plan first: submit_plan" in note
        brief = prompts.briefing(org, ceo, [])
        assert f"- {big.id}:" in brief and "Plan first: submit_plan, then wait for the boss's Go." in brief
        assert "submit_plan" in org.runtimes[ceo.id].tools and "submit_plan" not in org.runtimes[cos.id].tools

        # Through the Chief of Staff: the brief it writes from a big directive needs the plan; a small one's doesn't.
        raw = org.directive(LONG)
        assert raw.to_id == cos.id and raw.plan_state == "brief"
        b = org.forward_directive(cos.id, "Objective: the shop.", origin_id=raw.id, to_id=ceo.id)
        assert b.plan_state == "needed"
        small = org.directive("Say hi to the team.")
        assert org.forward_directive(cos.id, "Objective: say hi.", origin_id=small.id, to_id=ceo.id).plan_state == ""

        org.cfg["limits"]["plan_approval"] = "off"
        assert org.directive(LONG, to_id=ceo.id).plan_state == ""
        assert org.directive("Plan this one.", to_id=ceo.id, plan=True).plan_state == "needed", "a ticked box counts"
        org.cfg["limits"]["plan_approval"] = False   # YAML reads a bare `off` as False
        assert plans.mode(org) == "off"
        org.cfg["limits"]["plan_approval"] = "always"
        assert org.directive("Tiny.", to_id=ceo.id).plan_state == "needed"
        assert org.directive("From a leader, not the boss.", to_id=ceo.id, by=cos.id).plan_state == ""
        await org.stop()
    run(go())


def test_api_takes_plan_flag_and_bad_setting_is_refused(tmp_path):
    from workforce.config import validate
    from workforce.server import create_app
    cfg = make_cfg(tmp_path)
    with TestClient(create_app(cfg)) as c:
        c.post(f"/api/companies/{c.get('/api/companies').json()['companies'][0]['id']}/pause", json={})   # the CEO would send its plan
        ceo = next(a for a in c.get("/api/state").json()["agents"] if a["title"] == "CEO")
        d = c.post("/api/directives", json={"text": "Short one.", "to_id": ceo["id"], "plan": True}).json()
        assert d["plan_first"] is True and d["plan_state"] == "needed"
        d2 = c.post("/api/directives", json={"text": "Short one.", "to_id": ceo["id"]}).json()
        assert d2["plan_state"] == ""
        tree = c.get(f"/api/directives/{d['id']}/tree").json()
        assert tree["plan"]["state"] == "needed" and tree["plan"]["steps"] == []
    cfg["limits"]["plan_approval"] = "sometimes"
    with pytest.raises(ValueError, match="plan_approval"):
        validate(cfg)


def test_work_is_refused_while_the_plan_waits(tmp_path):
    async def go():
        org, ceo, cos, worker = await _org(tmp_path)
        d = org.directive(LONG, to_id=ceo.id)
        with pytest.raises(ToolError, match="needs a plan the boss approves first"):
            await _call(org, ceo, "assign_task", _assign(worker, d))
        with pytest.raises(ToolError, match="3-8 short steps"):
            await _call(org, ceo, "submit_plan", {"directive_id": d.id, "steps": STEPS[:2]})
        with pytest.raises(OrgError, match="isn't yours"):
            plans.submit(org, cos.id, d.id, steps=STEPS)
        out = await _call(org, ceo, "submit_plan", {"steps": ["1. " + STEPS[0], "- " + STEPS[1], STEPS[2]],
                                                    "risks": "Checkout needs a payment account", "cost_estimate": "~3h local"})
        q = org.questions[d.plan["qid"]]
        assert q.id in out and q.to_id == "human" and q.from_id == ceo.id and q.plan_for == d.id
        assert d.plan_state == "pending" and d.plan["steps"] == STEPS, "numbers and bullets are stripped"
        assert q.text.startswith("Plan for \"Build the shop") and f"- {STEPS[0]}" in q.text
        assert "A) Go" in q.text and "B) Change it: <your note>" in q.text and "C) Stop" in q.text
        assert "Risks: Checkout needs a payment account" in q.text and "Cost: ~3h local" in q.text
        with pytest.raises(ToolError, match="waiting for the boss"):
            await _call(org, ceo, "assign_task", _assign(worker, d))
        assert not any(t.directive_id == d.id for t in org.tasks.values()), "nothing went out"
        # Read-only research may go out meanwhile, a couple at a time.
        r = await _call(org, ceo, "assign_task", _assign(worker, d, title="Research", research_only=True))
        t = next(t for t in org.tasks.values() if t.directive_id == d.id)
        assert t.id in r and t.research_only and t.instructions.startswith("Research only")
        for _ in range(plans.MAX_RESEARCH - 1):
            await _call(org, ceo, "assign_task", _assign(worker, d, research_only=True))
        with pytest.raises(ToolError, match="research tasks"):
            await _call(org, ceo, "assign_task", _assign(worker, d, research_only=True))
        # The boss can still give work out directly.
        assert org.assign(by="human", assignee_id=worker.id, title="Boss's own", instructions="x", directive_id=d.id)
        # A revision before the boss answers replaces the card.
        await _call(org, ceo, "submit_plan", {"directive_id": d.id, "steps": STEPS + ["Engineer: test checkout"]})
        assert q.status == "cancelled" and d.plan["version"] == 2 and len(d.plan["steps"]) == 4
        assert [x.id for x in org.open_questions_from(ceo.id)] == [d.plan["qid"]]
        # A directive that doesn't need a plan is never gated.
        easy = org.directive("Fix the typo.", to_id=ceo.id)
        await _call(org, ceo, "assign_task", _assign(worker, easy))
        with pytest.raises(ToolError, match="doesn't need a plan"):
            await _call(org, ceo, "submit_plan", {"directive_id": easy.id, "steps": STEPS})
        acts = [e for e in _audit(org) if e["action"] == "plan_submit"]
        assert len(acts) == 2 and acts[0]["actor"]["id"] == ceo.id and acts[0]["entity"]["id"] == d.id
        await org.stop()
    run(go())


def test_a_go_unlocks_the_directive_and_keeps_the_plan(tmp_path):
    async def go():
        org, ceo, _, worker = await _org(tmp_path)
        d = org.directive(LONG, to_id=ceo.id)
        await _call(org, ceo, "submit_plan", {"steps": STEPS})
        ceo.inbox.clear()
        org.answer(d.plan["qid"], by="human", answer="A")
        assert d.plan_state == "approved" and d.plan["answered_ts"]
        ev = next(e for e in ceo.inbox if e["kind"] == "plan")
        assert ev["ref"] == d.id and "approved your plan" in ev["text"] and STEPS[1] in ev["text"]
        await _call(org, ceo, "assign_task", _assign(worker, d))
        assert any(t.directive_id == d.id and not t.research_only for t in org.tasks.values())
        assert "Approved plan: " + STEPS[0] in prompts.briefing(org, ceo, [])
        with pytest.raises(ToolError, match="already approved"):
            await _call(org, ceo, "submit_plan", {"directive_id": d.id, "steps": STEPS})
        from workforce.audit_api import directive_tree
        tree = directive_tree(org, d.id)
        assert tree["plan"]["state"] == "approved" and tree["plan"]["steps"] == STEPS
        ans = next(e for e in _audit(org) if e["action"] == "plan_answer")
        assert ans["actor"]["id"] == "human" and ans["detail"]["verdict"] == "go"
        assert plans.verdict("go ahead") == ("go", "") and plans.verdict("Yes!") == ("go", "")
        assert plans.verdict("A) Go") == ("go", "") and plans.verdict("Approve") == ("go", "")
        await org.stop()
    run(go())


def test_b_change_sends_the_note_back_for_a_revision(tmp_path):
    async def go():
        org, ceo, _, worker = await _org(tmp_path)
        d = org.directive(LONG, to_id=ceo.id)
        await _call(org, ceo, "submit_plan", {"steps": STEPS})
        ceo.inbox.clear()
        org.answer(d.plan["qid"], by="human", answer="B) Change it: use Shopify instead of a custom checkout")
        assert d.plan_state == "changes" and d.plan["note"] == "use Shopify instead of a custom checkout"
        ev = next(e for e in ceo.inbox if e["kind"] == "plan")
        assert "use Shopify" in ev["text"] and "submit_plan again" in ev["text"]
        with pytest.raises(ToolError, match="use Shopify"):
            await _call(org, ceo, "assign_task", _assign(worker, d))
        assert "Boss wants plan changes: use Shopify" in prompts.briefing(org, ceo, [])
        await _call(org, ceo, "submit_plan", {"steps": ["Engineer: set up a Shopify store", *STEPS[::2]]})
        assert d.plan_state == "pending" and d.plan["version"] == 2
        e = next(x for x in decisions.inbox([org])["questions"] if x["id"] == d.plan["qid"])
        assert (e["plan_version"], e["plan_note"]) == (2, "use Shopify instead of a custom checkout")
        org.answer(d.plan["qid"], by="human", answer="ok")
        assert d.plan_state == "approved"
        await _call(org, ceo, "assign_task", _assign(worker, d))
        assert plans.verdict("Make it cheaper") == ("change", "Make it cheaper"), "other words are a change note"
        assert plans.verdict("B: fewer steps") == ("change", "fewer steps")
        assert plans.verdict("change it: one page only") == ("change", "one page only")
        assert plans.verdict("Can we do two?")[0] == "change" and plans.verdict("cancel") == ("stop", "")
        await org.stop()
    run(go())


def test_c_stop_closes_the_directive(tmp_path):
    async def go():
        org, ceo, cos, worker = await _org(tmp_path)
        raw = org.directive(LONG)                    # via the Chief of Staff
        b = org.forward_directive(cos.id, "Objective: build the shop. " + LONG, origin_id=raw.id, to_id=ceo.id)
        await _call(org, ceo, "assign_task", _assign(worker, b, research_only=True))
        await _call(org, ceo, "submit_plan", {"steps": STEPS})
        assert plans.view(org, raw.id)["state"] == "pending", "the boss's directive shows its brief's plan"
        assert org.directive_moving(raw)
        assert "plan waiting for the boss" in prompts.comms_briefing(org, cos, [])
        ceo.inbox.clear()
        org.answer(b.plan["qid"], by="human", answer="C")
        assert b.status == "closed" and b.plan_state == "stopped"
        assert raw.status == "closed" and raw.plan_state == "stopped", "its only brief stopped: the request is closed"
        assert all(t.status == "cancelled" for t in org.tasks.values() if t.directive_id == b.id)
        assert any(e["kind"] == "plan" and "stopped" in e["text"] for e in ceo.inbox)
        assert any(e.get("kind") == "fyi" and b.id in e["text"] for e in cos.inbox)
        assert next(e for e in _audit(org) if e["action"] == "plan_answer")["detail"]["verdict"] == "stop"
        assert not org.stalled_directives(ceo)
        await org.stop()
    run(go())


def test_plans_and_answers_survive_a_restart(tmp_path):
    async def go():
        org, ceo, _, worker = await _org(tmp_path)
        d = org.directive(LONG, to_id=ceo.id)
        await _call(org, ceo, "submit_plan", {"steps": STEPS, "risks": "Payments"})
        qid = d.plan["qid"]
        await org.stop()
        org2 = Org(make_cfg(tmp_path))
        await org2.start(load=True)
        for rt in org2.runtimes.values():
            rt.pause()
        d2, q2 = org2.directives[d.id], org2.questions[qid]
        assert q2.status == "open" and q2.plan_for == d.id, "a leader's plan question stays open over a restart"
        assert d2.plan_state == "pending" and d2.plan["steps"] == STEPS and d2.plan["risks"] == "Payments"
        ceo2, worker2 = org2.agents[ceo.id], org2.agents[worker.id]
        with pytest.raises(OrgError, match="waiting for the boss"):
            org2.assign(by=ceo2.id, assignee_id=worker2.id, title="x", instructions="y", directive_id=d.id)
        org2.answer(qid, by="human", answer="A")
        assert d2.plan_state == "approved"
        await org2.stop()
        org3 = Org(make_cfg(tmp_path))
        await org3.start(load=True)
        for rt in org3.runtimes.values():
            rt.pause()
        assert org3.directives[d.id].plan_state == "approved" and org3.directives[d.id].plan["steps"] == STEPS
        assert org3.assign(by=ceo.id, assignee_id=worker.id, title="x", instructions="y", directive_id=d.id)
        await org3.stop()
    run(go())


def test_no_stall_nags_while_the_plan_waits(tmp_path):
    org = Org(make_cfg(tmp_path))
    org.cfg["limits"].update(directive_idle_after_s=300, directive_stale_after_s=0)
    ceo = Agent(id="ag_ceo", name="CEO", kind="leader", title="CEO", tier="executive", provider="mock", model="m")
    org.agents = {ceo.id: ceo}
    d = org.directive(LONG, to_id=ceo.id)
    ceo.inbox.clear()
    plans.submit(org, ceo.id, d.id, steps=STEPS)
    assert org.directive_moving(d) and not org.stalled_directives(ceo)
    org.after_turn(ceo, ["submit_plan"], False)
    org.after_turn(ceo, ["end_turn"], False)
    assert ceo.stalls == 0 and not ceo.inbox, "a turn that ends while the boss decides is not a stall"
    t0 = 10_000.0
    for dt in (0, 301, 700, 1200, 5000):
        org.check_idle_directives(t0 + dt)
    assert not ceo.inbox and not [f for f in org.feed if f.kind == "alert"], "no idle nudge or alert while it waits"

    # The plan question withdrawn (or lost): it needs a plan again, and the nudge asks for one.
    org.withdraw_question(d.plan["qid"], by=ceo.id, reason="rethinking")
    assert plans.state(org, d) == "needed" and not org.directive_moving(d)
    org.after_turn(ceo, ["end_turn"], False)
    nudge = next(e["text"] for e in ceo.inbox if e["kind"] == "nudge")
    assert "submit_plan" in nudge and "assign" not in nudge.split("\n")[0]
    ceo.inbox.clear()
    org._idle_since = None
    org.check_idle_directives(t0 + 6000)
    org.check_idle_directives(t0 + 6400)
    assert any("submit_plan" in e["text"] for e in ceo.inbox)


@pytest.mark.parametrize("answer,kind", [
    *[(a, "go") for a in ("yes please go", "Yes, go ahead", "go for it", "ok go", "yes go", "Approved, go ahead",
                          "approve it", "Looks good", "lgtm", "Option A", "cool, go", "A", "a)", "Approve", "A) Go")],
    *[(a, "stop") for a in ("No, stop", "stop please", "Cancel that", "abort", "drop it", "C", "C) Stop", "Option C")],
    *[(a, "change") for a in ("B) Change it: use Shopify", "B", "yes but change X", "go, but add a FAQ",
                              "Looks good, but remove step 3", "A) but swap steps 2 and 3", "do the copy first",
                              "replace the engineer with a contractor", "use Etsy instead", "rather keep it local",
                              "don't use Claude", "everything except the email", "revise the cost", "no",
                              "Make it cheaper", "Can we do two?", "drop the checkout step", "cancel the email step",
                              "yes stop")],
])
def test_answer_parser(answer, kind):
    assert plans.verdict(answer)[0] == kind, answer


def test_change_notes_keep_the_boss_words():
    assert plans.verdict("B) Change it: use Shopify") == ("change", "use Shopify")
    assert plans.verdict("B: fewer steps") == ("change", "fewer steps")
    assert plans.verdict("change it: one page only") == ("change", "one page only")
    assert plans.verdict("yes but change X") == ("change", "yes but change X")
    assert plans.verdict("B) Change it: <your note>") == ("change", "")


def test_work_without_the_right_directive_is_refused_while_a_plan_waits(tmp_path):
    async def go():
        org, ceo, cos, worker = await _org(tmp_path)
        d = org.directive(LONG, to_id=ceo.id)
        other = org.directive("Fix the typo on the about page.", to_id=ceo.id)
        # Two open directives: the task names none, so it can't be told apart from the big one's work.
        with pytest.raises(ToolError, match=f"give directive_id.*{d.id}|{d.id}.*directive_id"):
            await _call(org, ceo, "assign_task", {"agent_id": worker.id, "title": "Build", "instructions": "x"})
        assert not org.tasks
        # Research with no directive must say which one too (so its cap and preamble apply); with it, it goes out.
        with pytest.raises(ToolError, match="Which directive is this research for"):
            await _call(org, ceo, "assign_task", {"agent_id": worker.id, "title": "Look around", "instructions": "x",
                                                  "research_only": True})
        await _call(org, ceo, "assign_task", {"agent_id": worker.id, "title": "Look around", "instructions": "x",
                                              "research_only": True, "directive_id": d.id})
        assert [t for t in org.tasks.values() if t.title == "Look around"][0].instructions.startswith("Research only")
        # Work for the small directive the CEO owns is fine.
        await _call(org, ceo, "assign_task", _assign(worker, other))
        # A directive that isn't the CEO's own (or behind an assignment it holds) can't carry the work either.
        sales = org.hire(kind="leader", tier=None, title="Head of Sales", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[sales.id].pause()
        foreign = org.directive("Sales push for December.", to_id=sales.id)
        with pytest.raises(ToolError, match=f"{foreign.id} isn't one of your"):
            await _call(org, ceo, "assign_task", _assign(worker, foreign))
        # A closed directive of its own doesn't open a side door.
        org._close_directive(other)
        with pytest.raises(ToolError, match=f"{other.id} isn't one of your"):
            await _call(org, ceo, "assign_task", _assign(worker, other))
        # The Sales lead holds an assignment for the foreign directive: its own work for it is fine,
        # since nothing of its own waits on a plan.
        t = org.assign(by="human", assignee_id=sales.id, title="Sales", instructions="x", directive_id=foreign.id)
        rep = org.hire(kind="worker", tier="junior", title="Rep", specialty="", parent_id=sales.id, by="human")
        org.runtimes[rep.id].pause()
        assert org.assign(by=sales.id, assignee_id=rep.id, title="Calls", instructions="x", parent_task_id=t.id)
        # Once the boss says Go, work without a directive goes out again.
        await _call(org, ceo, "submit_plan", {"directive_id": d.id, "steps": STEPS})
        org.answer(d.plan["qid"], by="human", answer="Yes, go ahead")
        assert d.plan_state == "approved"
        await _call(org, ceo, "assign_task", {"agent_id": worker.id, "title": "Build", "instructions": "x",
                                              "directive_id": d.id})
        await _call(org, ceo, "assign_task", {"agent_id": worker.id, "title": "Odd job", "instructions": "x"})
        await org.stop()
    run(go())


def test_submit_plan_is_offered_only_when_a_plan_can_be_needed(tmp_path):
    async def go():
        org, ceo, _, _ = await _org(tmp_path, plan_approval="off")
        specs = {}

        class Spy:
            async def chat(self, system, messages, tools):
                specs["names"] = [t["name"] for t in tools]
                from workforce.providers.base import Reply
                return Reply()
        rt = org.runtimes[ceo.id]
        rt.provider_for = lambda tier: Spy()
        await rt.llm("sys", [{"role": "user", "content": "hi"}])
        assert "submit_plan" not in specs["names"] and "assign_task" in specs["names"]
        org.directive("Small, but plan it first.", to_id=ceo.id, plan=True)
        await rt.llm("sys", [{"role": "user", "content": "hi"}])
        assert "submit_plan" in specs["names"], "a ticked Plan first brings it back"
        org.cfg["limits"]["plan_approval"] = "big"
        assert plans.offered(org, ceo)
        await org.stop()
    run(go())


def test_an_answer_that_arrives_as_the_business_stops_isnt_lost(tmp_path):
    async def go():
        org, ceo, cos, worker = await _org(tmp_path)
        rt = org.runtimes[ceo.id]
        rt.resume()
        await asyncio.sleep(0)
        ceo.inbox.clear()
        real = rt.run_turn

        async def never(events):                 # the turn is made, and the business stops before its first step
            await asyncio.sleep(60)
        rt.run_turn = never
        org.notify(ceo.id, {"kind": "answer", "text": "Go"})
        for _ in range(20):
            if rt.job:
                break
            await asyncio.sleep(0)
        assert [e["text"] for e in rt.unfinished_events()] == ["Go"]
        rt.run_turn = real
        await org.stop()
        assert [e["text"][:3] for e in ceo.inbox] == ["Go "]        # plus a note that they were interrupted
    run(go())


def test_steps_sent_as_json_text_are_read_as_a_list():
    want = ["Lead: research", "Designer: draft in docs/plan.md", "Lead: review"]
    assert plans.clean_steps('["Lead: research", "Designer: draft in docs/plan.md", "Lead: review"]') == want
    assert plans.clean_steps("1. Lead: research\n2. Designer: draft in docs/plan.md\n3. Lead: review") == want


def test_a_team_lead_cant_get_the_work_out_by_leaving_the_directive_off(tmp_path):
    async def go():
        org, ceo, _, _ = await _org(tmp_path)
        lead = org.hire(kind="leader", tier=None, title="Design Lead", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[lead.id].pause()
        worker = org.hire(kind="worker", tier="junior", title="Designer", specialty="", parent_id=lead.id, by="human")
        org.runtimes[worker.id].pause()
        d = org.directive("Make a garden planner app.", to_id=ceo.id, plan=True)
        job = {"agent_id": worker.id, "title": "Draft the design", "instructions": "x"}
        with pytest.raises(ToolError, match="needs a plan"):
            await _call(org, lead, "assign_task", {**job, "directive_id": d.id})
        with pytest.raises(ToolError, match=f"Which directive is this for.*{d.id}"):
            await _call(org, lead, "assign_task", job)
        assert not org.tasks
        await _call(org, lead, "assign_task", {**job, "title": "Look around", "research_only": True})
        assert [t.instructions.startswith("Research only") for t in org.tasks.values()] == [True]
        # Work that belongs to something else goes out: the boss's own request to the lead, or another directive.
        mine = org.assign(by="human", assignee_id=lead.id, title="Logo", instructions="A new logo")
        await _call(org, lead, "assign_task", {**job, "title": "Sketch logos"})
        assert [t.parent_task_id for t in org.tasks.values() if t.title == "Sketch logos"] == [mine.id]
        await _call(org, lead, "create_routine", {"agent_id": worker.id, "title": "Logo check", "brief": "x",
                                                 "schedule": "daily 09:00"})
        second = org.assign(by="human", assignee_id=lead.id, title="Flyer", instructions="A flyer")
        with pytest.raises(ToolError, match="for_task_id"):
            await _call(org, lead, "assign_task", {**job, "title": "Fold flyers"})
        await _call(org, lead, "assign_task", {**job, "title": "Fold flyers", "for_task_id": second.id})
        org.complete(mine.id, by=lead.id, result="Done", ok=True)
        org.complete(second.id, by=lead.id, result="Done", ok=True)
        closed = org.directive("Tidy the files", to_id=lead.id)
        org._close_directive(closed)
        for extra in ({}, {"for_task_id": mine.id}, {"directive_id": closed.id}):    # finished things don't count
            with pytest.raises(ToolError, match="Which directive"):
                await _call(org, lead, "assign_task", {**job, **extra})
        await _call(org, ceo, "submit_plan", {"directive_id": d.id, "steps": STEPS})
        org.answer(d.plan["qid"], by="human", answer="A) Go")
        await _call(org, lead, "assign_task", job)
        assert any(t.title == "Draft the design" for t in org.tasks.values())
        await org.stop()
    run(go())


def test_a_refused_assignment_names_the_directives_that_can_go_ahead(tmp_path):
    """One request still waits on a plan (a brief that was merged into another): work that names no directive is
    refused, and the refusal says which ones it could be for, so the leader isn't left guessing."""
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        done = org.directive("Fix the two typos in the catalogue.", to_id=ceo.id)                 # small: no plan needed
        held = org.directive(LONG, to_id=ceo.id)
        assert not plans.waiting(org, done) and plans.waiting(org, held)
        with pytest.raises(OrgError, match=f"{held.id} wait on a plan.*Only if this work is really for {done.id} \\(\"Fix the two typos.*give that directive_id.*submit the plan for {held.id}"):
            plans.gate_assign(org, ceo.id, None, False)
        plans.gate_assign(org, ceo.id, done, False)                                               # named: it goes out
        await org.stop()
    run(go())


REMARK = "gamepad support isn't a priority"
ADDED = "The boss added, in their own words: "


@pytest.mark.parametrize("answer,note", [
    (f"A) GO, {REMARK}", REMARK),
    (f"a - approved. {REMARK}", REMARK),
    (f"A yes, {REMARK}", REMARK),
    (f"A\n{ADDED}{REMARK}", REMARK),
    (f"A) Go\n{ADDED}{REMARK}", REMARK),
    ("A) Go, looks good", ""),
])
def test_a_go_with_a_remark_is_a_go(answer, note):
    assert plans.verdict(answer) == ("go", note)


@pytest.mark.parametrize("answer", [
    "A, hold off until Monday", "A) but swap steps", "yes but change X", "Make it cheaper", f"Go, {REMARK}",
    f"Yes, {REMARK}", f"A, {REMARK}", f"A\n{ADDED}swap steps 1 and 2", f"A\n{ADDED}hold off for now",
    "A) Go, wait for me", "A) go once the art is in", "A) go, is that enough?", "A) go, later", "A) go, if it's cheap",
    "A) go, add a FAQ", "A) go, stop the ads", "A) Go / C) Stop", "A) don't go", "A) go over step 2 again", "A) go with blue",
    "A) Go, pending my approval", "A) Go, provided legal signs off", "A) Go, scratch that", "A) Go, never mind",
])
def test_a_go_that_asks_for_something_is_still_a_change(answer):
    assert plans.verdict(answer)[0] == "change", answer


def test_the_leader_and_the_boss_hear_what_happened_to_the_remark(tmp_path):
    async def go():
        org, ceo, _, worker = await _org(tmp_path)
        d = org.directive(LONG, to_id=ceo.id)
        await _call(org, ceo, "submit_plan", {"steps": STEPS})
        ceo.inbox.clear()
        org.answer(d.plan["qid"], by="human", answer=f"A) GO, {REMARK}")
        assert d.plan_state == "approved"
        ev = next(e for e in ceo.inbox if e["kind"] == "plan")["text"]
        assert "approved your plan" in ev and f'"{REMARK}"' in ev and "don't rewrite or resend the plan" in ev
        assert "Your remark was passed to" in org.feed[-1].text and REMARK in org.feed[-1].text
        ans = next(e for e in _audit(org) if e["action"] == "plan_answer")
        assert ans["detail"]["verdict"] == "go" and ans["detail"]["note"] == REMARK
        await _call(org, ceo, "assign_task", _assign(worker, d))
        await org.stop()
    run(go())


@pytest.mark.parametrize("answer, says", [
    ("A) Go", "Plan approved. {ceo} hands out the work."),
    ("A) Go, but use blue", "Plan sent back to {ceo} for changes. You'll see the new version before work follows it."),
    ("C) Stop", "Plan stopped. No work goes out for it.")])
def test_the_receipt_says_how_the_answer_was_taken(tmp_path, answer, says):
    async def go():
        org, ceo, _, _ = await _org(tmp_path)
        d = org.directive(LONG, to_id=ceo.id)
        await _call(org, ceo, "submit_plan", {"directive_id": d.id, "steps": STEPS})
        q = org.answer(d.plan["qid"], by="human", answer=answer)
        assert decisions.receipt(org, q) == says.format(ceo=ceo.name)
        await org.stop()
    run(go())
