"""Check-ins (checkins.py): staff research first, bring the boss real options, and the boss steers. The first request of a
new business starts with one, more come due as work gets finished, and what the boss chose reaches everyone."""
import json
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for

from workforce import brain, checkins, decisions, plans, prompts
from workforce.org import Org, OrgError
from workforce.server import create_app
from workforce.tools import ToolError

SHORT = "Sell wooden planters for small balconies."


def choice(question="Which planter do we make first?", topic="direction", **over):
    return {"topic": topic, "question": question, "found": "Rail planters sell most; the top ten cost $25 to $40.",
            "options": [{"choice": "Rail planter", "leads_to": "Fits most balconies, needs a strong clip"},
                        {"choice": "Corner planter", "leads_to": "Rare in shops, takes more floor"},
                        {"choice": "Stacking set", "leads_to": "Highest price, slowest to make"}], **over}


LOOK = choice("Which look?", "look", options=[{"choice": "Bare oak", "leads_to": "Warm, needs oiling"},
                                              {"choice": "Painted", "leads_to": "Colourful, chips over time"}])


async def _org(tmp_path, new=True, **limits):
    cfg = make_cfg(tmp_path)
    cfg["limits"].update(limits)
    org = Org(cfg)
    await org.start(load=False)
    ceo, cos = org.top_leaders()[0], org.comms_agent()
    w = org.hire(kind="worker", tier="junior", title="Maker", specialty="", parent_id=ceo.id, by="human")
    for a in org.agents.values():
        _still(org, a)
    org.kickoff_next = new
    return org, ceo, cos, w


def _still(org, a):
    org.runtimes[a.id].pause()        # nobody takes turns during the test
    a.status = "idle"                 # ...but they count as at work


async def _call(org, a, tool, args):
    return await org.runtimes[a.id].tools[tool].handler(org.runtimes[a.id], args)


def _events(a, kind):
    return [e["text"] for e in a.inbox if e.get("kind") == kind]


def _finish(org, w, d, n=1, **over):
    for i in range(n):
        t = org.assign(by=over.pop("by", "human"), assignee_id=w.id, title=f"Part {i}", instructions="x", directive_id=d.id, **over)
        org.start_task(t, w)
        org.complete(t.id, by=w.id, result="Found out plenty.", ok=True)
    return t


async def _brief(org, cos):
    d = org.directive(SHORT)
    await _call(org, cos, "forward_directive", {"brief": "Objective: planters.", "origin_directive_id": d.id})
    return d, next(b for b in org.directives.values() if b.origin_id == d.id)


def test_a_new_business_starts_with_research_and_real_options(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        assert d.checkin["first"] and not d.kickoff and b.plan_state == "needed"
        assert "check_in" in _events(ceo, "directive")[-1] and "Research first" in prompts.briefing(org, ceo, [])
        job = {"agent_id": w.id, "title": "Build", "instructions": "Build it.", "directive_id": b.id}
        with pytest.raises(ToolError, match=r"choos\w+ the direction"):
            await _call(org, ceo, "assign_task", job)
        with pytest.raises(ToolError, match=r"choos\w+ the direction"):
            await _call(org, ceo, "submit_plan", {"steps": ["a: b", "c: d", "e: f"]})
        with pytest.raises(ToolError, match="hasn't chosen a direction"):
            await _call(org, ceo, "report_to_boss", {"message": "All done.", "directive_id": b.id, "close_directive": True})
        with pytest.raises(ToolError, match="come from research"):
            await _call(org, ceo, "check_in", {"choices": [choice()], "news": "Ready.", "based_on": []})
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        assert t.instructions.startswith("Research only")
        await _call(org, ceo, "check_in", {"choices": [choice(), LOOK], "news": "We looked at 40 shops.", "based_on": [t.id]})
        q = org.open_questions_from(ceo.id)[0]
        form = decisions.parse(q.text)
        assert q.to_id == "human" and [len(x["options"]) for x in form["items"]] == [3, 2] and "What we found: Rail" in q.text
        assert form["items"][0]["options"][0]["recommended"] and org.directive_moving(b)
        assert ["sell most" in x["found"] for x in decisions.inbox([org])["questions"][0]["items"]] == [True, True], "shown next to each choice"
        with pytest.raises(ToolError, match="is choosing the direction"):
            await _call(org, ceo, "assign_task", job)
        with pytest.raises(ToolError, match="still with the boss"):
            await _call(org, ceo, "check_in", {"choices": [choice()], "news": "Again.", "based_on": [t.id]})

        entry = decisions.inbox([org])["questions"][0]
        assert entry["checkin_cards"][1]["options"] == [dict(o, image="") for o in LOOK["options"]]
        for item in q.checkin["items"]:
            item.pop("cards")  # previously saved questions
        assert decisions.inbox([org])["questions"][0]["checkin_cards"][0]["options"] == []
        org.answer(q.id, by="human", answer="1B")
        assert b.plan_state == "" and d.plan_state == "" and d.checkin["decided"] == 1
        told = _events(ceo, "checkin")[-1]
        assert "Corner planter" in told and "Left open" in told and "Bare oak" in told
        facts = [c["text"] for c in brain.active(org)]
        assert len(facts) == 1 and "Corner planter" in facts[0], "a choice they didn't make isn't written down as theirs"
        await _call(org, ceo, "assign_task", job)
        with pytest.raises(ToolError, match="already decided"):
            await _call(org, ceo, "check_in", {"choices": [choice()], "news": "Again.", "based_on": [t.id]})
        await org.stop()
    run(go())


@pytest.mark.parametrize("said,pick", [("A", "Rail planter"), ("b", "Corner planter"), ("B: Corner planter: Rare in shops, takes more floor", "Corner planter"),
                                       ("go with your picks", "Rail planter"), ("yes", "Rail planter")])
def test_a_plain_pick_starts_the_work(tmp_path, said, pick):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        q = checkins.ask(org, ceo.id, [choice()], news="Ready.", based_on=[t.id])
        assert len(decisions.parse(q.text)["options"]) == 3
        org.answer(q.id, by="human", answer=said)
        assert "First reply to the boss" in _events(ceo, "checkin")[-1]
        assert b.plan_state == "" and pick in _events(ceo, "checkin")[-1] and pick in brain.active(org)[0]["text"]
        await org.stop()
    run(go())


@pytest.mark.parametrize("said,note", [("no", ""), ("not yet", ""), ("D", ""), ("1B 2D", ""), ("1B 2 painted but matte", ""), ("option B", ""),
                                       ("none of these, show me something else", ""), ("skip these", ""), ("go with others", ""), ("ok?", ""), ("what is a stacking set?", ""),
                                       ("1B", "wait with everything until Monday"), ("a rail planter in the corner planter's shape", "")])
def test_the_boss_own_words_are_read_and_never_guessed(tmp_path, said, note):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        q = checkins.ask(org, ceo.id, [choice(), LOOK], based_on=[t.id])
        org.answer(q.id, by="human", answer=said, note=note)
        assert checkins.first_due(org, b) and not brain.active(org), "nothing starts, and nothing is written down as theirs"
        told = _events(ceo, "checkin")[-1]
        assert f"explain_question (question_id={q.id})" in told and "First reply" not in told
        assert (note or said) in told and "settle_check_in" in told and (note or said) in prompts.briefing(org, ceo, [])
        assert "settle_check_in" in [x["name"] for x in org.runtimes[ceo.id].tool_specs()]
        with pytest.raises(ToolError, match=r"choos\w+ the direction"):
            await _call(org, ceo, "assign_task", {"agent_id": w.id, "title": "Build", "instructions": "x", "directive_id": b.id})
        if said == "no":
            await _call(org, ceo, "settle_check_in", {"question_id": q.id, "hold": True})
            assert org.directive_moving(b) and checkins.first_due(org, b), "it's the boss's move: no nagging and no work"
        elif "none" in said:
            checkins.ask(org, ceo.id, [choice(), LOOK], based_on=[t.id])
            assert not checkins.reading(org)
        else:
            out = await _call(org, ceo, "settle_check_in", {"question_id": q.id, "decided": [
                {"choice": 1, "decided": "A corner planter"}, {"choice": 0, "decided": "Matte paint only"}]})
            assert "Matte paint only" in out and b.plan_state == "" and not checkins.first_due(org, b)
            assert {"A corner planter" in c["text"] or "Matte paint only" in c["text"] for c in brain.active(org)} == {True}
            assert "how we understood your answer" in org.feed[-1].text, "the boss can correct it"
        await org.stop()
    run(go())


def test_a_hold_stops_that_request_and_the_boss_can_ask_for_something_else(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        org.answer(checkins.ask(org, ceo.id, [choice()], based_on=[t.id]).id, by="human", answer="no")
        await _call(org, ceo, "settle_check_in", {"hold": True})
        assert "On hold" in org.feed[-1].text and "ON HOLD" in prompts.briefing(org, ceo, [])
        new = org.directive("Make bird houses instead.", to_id=ceo.id)
        assert not new.checkin and not org.kickoff_next, "an ordinary request, which the hold doesn't touch"
        new.plan_state = ""
        job = {"agent_id": w.id, "title": "Build", "instructions": "x"}
        await _call(org, ceo, "assign_task", {**job, "directive_id": new.id})
        with pytest.raises(ToolError, match="nothing new starts"):
            await _call(org, ceo, "assign_task", {**job, "directive_id": b.id})
        await org.stop()

        org, ceo, _, w = await _org(tmp_path / "2", new=False)
        job = {"agent_id": w.id, "title": "Build", "instructions": "x"}
        d = org.directive("Make the shop.", to_id=ceo.id)
        t = _finish(org, w, d)
        q = checkins.ask(org, ceo.id, [choice()], based_on=[t.id])
        org.answer(q.id, by="human", answer="stop, wait with everything")
        with pytest.raises(ToolError, match="Work out what they decided"):
            await _call(org, ceo, "assign_task", {**job, "directive_id": d.id})
        await _call(org, ceo, "settle_check_in", {"question_id": q.id, "hold": True})
        with pytest.raises(ToolError, match="nothing new starts"):
            await _call(org, ceo, "assign_task", {**job, "directive_id": d.id})
        await _call(org, ceo, "settle_check_in", {"question_id": q.id, "decided": [{"choice": 1, "decided": "Rail planter after all"}]})
        await _call(org, ceo, "assign_task", {**job, "directive_id": d.id})
        await org.stop()
    run(go())


def test_reading_an_answer_survives_a_new_leader_and_can_be_put_right(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        q = checkins.ask(org, ceo.id, [choice(), LOOK], based_on=[t.id])
        org.answer(q.id, by="human", answer="1B", note="show me other options for the look")
        org.fire(ceo.id, by="human", reason="test", replace=True)
        boss = org.agents[b.to_id]
        _still(org, boss)
        assert boss.id != ceo.id and checkins.reading(org, boss.id) == [q]
        for bad in ({"choice": 0, "decided": "not yet"}, {"choice": "two", "decided": "Red"}, {"choice": float("inf"), "decided": "Red"}):
            with pytest.raises(ToolError):
                await _call(org, boss, "settle_check_in", {"question_id": q.id, "decided": [bad]})
        with pytest.raises(ToolError, match="Give question_id"):
            await _call(org, boss, "settle_check_in", {"question_id": "q_nope", "decided": [{"choice": 1, "decided": "Red"}]})
        other = [choice("Which look?", "look", options=[{"choice": "Slate", "leads_to": "Dark"}, {"choice": "Moss", "leads_to": "Green"}])]
        with pytest.raises(OrgError, match="Give stands"):
            checkins.ask(org, boss.id, other, based_on=[t.id])
        q2 = checkins.ask(org, boss.id, other, based_on=[t.id], stands=[1])
        assert not checkins.reading(org) and "Corner planter" in brain.active(org)[0]["text"], "what they picked stands"
        with pytest.raises(OrgError, match="still with the boss"):
            checkins.ask(org, boss.id, [choice()], based_on=[t.id])
        org.answer(q2.id, by="human", answer="mossy, with a bit of slate")
        await _call(org, boss, "settle_check_in", {"question_id": q2.id, "decided": [{"choice": 1, "decided": "Slate"}]})
        await _call(org, boss, "settle_check_in", {"question_id": q2.id, "decided": [{"choice": 1, "decided": "Moss with slate accents"}]})
        looks = [c["text"] for c in brain.active(org) if "Which look?" in c["text"]]
        assert len(looks) == 1 and "Moss with slate" in looks[0]
        await _call(org, boss, "report_to_boss", {"message": "Done.", "directive_id": b.id, "close_directive": True})
        await org.stop()
    run(go())


def test_the_first_options_come_after_a_little_research_not_round_after_round(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        look = {"agent_id": w.id, "title": "Look up", "instructions": "x", "research_only": True}
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        _finish(org, w, b, by=ceo.id, research_only=True)
        _finish(org, w, b, by=ceo.id, research_only=True)
        for extra in ({"directive_id": b.id}, {}):
            with pytest.raises(ToolError, match="enough research.*whichever option"):
                await _call(org, ceo, "assign_task", {**look, **extra})
        q = checkins.ask(org, ceo.id, [choice()], based_on=[t.id])
        await _call(org, ceo, "assign_task", {**look, "directive_id": b.id})      # while they choose
        org.answer(q.id, by="human", answer="none of these, show me something else")
        await _call(org, ceo, "assign_task", {**look, "title": "Look up more", "directive_id": b.id})
        await org.stop()
    run(go())


def test_correcting_one_decision_keeps_the_others_and_taken_back_picks_are_not_facts(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        q = checkins.ask(org, ceo.id, [choice(), LOOK], based_on=[t.id])
        org.answer(q.id, by="human", answer="go with your picks", note="none of these really, try again")
        q = checkins.ask(org, ceo.id, [choice("What kind of planter then?"), LOOK], based_on=[t.id], stands=[])
        assert not brain.active(org) and not d.checkin.get("decided")
        org.answer(q.id, by="human", answer="corner one, painted, and keep it cheap")
        await _call(org, ceo, "settle_check_in", {"question_id": q.id, "decided": [
            {"choice": 1, "decided": "Corner"}, {"choice": 2, "decided": "Bare"}, {"choice": 0, "decided": "Keep it cheap"}]})
        ts = d.checkin["ts"]
        await _call(org, ceo, "settle_check_in", {"question_id": q.id, "decided": [{"choice": 2, "decided": "Painted"}]})
        facts = " ".join(c["text"] for c in brain.active(org))
        assert "Corner" in facts and "Painted" in facts and "Keep it cheap" in facts and "Bare" not in facts and d.checkin["ts"] == ts
        await org.stop()
    run(go())


def test_the_first_options_only_go_out_as_a_check_in(tmp_path):
    """Seen with real staff: the Chief of Staff wrote its own card, so the boss's answer released nothing."""
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        card = "Which planter first?\nA) Rail planter (recommended): small\nB) Corner planter: bigger"
        with pytest.raises(ToolError, match="send_message them to call check_in"):
            await _call(org, cos, "report_to_boss", {"message": card, "needs_reply": True, "directive_id": d.id})
        with pytest.raises(ToolError, match="with check_in"):
            await _call(org, ceo, "ask_boss", {"question": card})
        with pytest.raises(ToolError, match="send_message them to call check_in"):
            await _call(org, cos, "report_to_boss", {"message": card, "needs_reply": True, "separate_reason": "It can't wait."})
        await _call(org, ceo, "ask_boss", {"question": "Buy the market report?\nA) Yes, $40 (recommended): exact prices\nB) No: we estimate",
                                           "separate_reason": "It's about spending, not the product."})
        await _call(org, cos, "report_to_boss", {"message": "Do you mean planters for flowers?", "needs_reply": True, "directive_id": d.id})
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        long = choice()
        long["options"][0]["leads_to"] = "Small and simple to build " * 7      # a little over the limit is no reason to refuse the card
        q = checkins.ask(org, ceo.id, [long], based_on=[t.id])
        org.answer(q.id, by="human", answer="A")
        await _call(org, ceo, "ask_boss", {"question": card})
        await org.stop()
    run(go())


def test_a_long_answer_reaches_the_leader_whole(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        q = checkins.ask(org, ceo.id, [choice()], based_on=[t.id])
        org.answer(q.id, by="human", answer="Make them deep. " * 260 + "NEVER USE PLASTIC")
        ev = [e for e in ceo.inbox if e["kind"] == "checkin"][-1]
        shown = prompts.render_events([ev])
        assert "NEVER USE PLASTIC" in shown and "hold=true" in shown
        await org.stop()
    run(go())


def test_several_leaders_and_requests_dont_block_each_other(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        web = org.hire(kind="leader", tier="manager", title="Head of web", specialty="", parent_id=None, by="human")
        _still(org, web)
        await _call(org, cos, "forward_directive", {"brief": "Objective: the site.", "origin_directive_id": d.id, "to_id": web.id})
        b2 = next(x for x in org.directives.values() if x.origin_id == d.id and x.to_id == web.id)
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        q = checkins.ask(org, ceo.id, [choice()], based_on=[t.id])
        assert org.directive_moving(b2), "waiting for the boss isn't stalling"
        side = org.directive("Also a bird house.", to_id=web.id)
        with pytest.raises(OrgError, match=r"choos\w+ the direction"):
            hand = org.hire(kind="worker", tier="junior", title="Hand", specialty="", parent_id=web.id, by="human")
            _still(org, hand)
            org.assign(by=web.id, assignee_id=hand.id, title="Bird house", instructions="x", directive_id=side.id)
        org.answer(q.id, by="human", answer="A")
        assert b2.plan_state == "" and "can go out now" in _events(web, "checkin")[-1]
        assert not [e for e in web.inbox if e["kind"] == "checkin"][-1].get("quiet"), "they were waiting for it"
        await org.stop()

        org, ceo, cos, w = await _org(tmp_path / "2", new=False, check_in_every=2)
        one, two = org.directive("Make the shop.", to_id=ceo.id), org.directive("Make the mugs.", to_id=ceo.id)
        for x in (one, two):
            t = _finish(org, w, x, 2)
        job = {"agent_id": w.id, "title": "More", "instructions": "x"}
        with pytest.raises(ToolError, match="Which directive"):
            await _call(org, ceo, "assign_task", job)
        lead = org.hire(kind="leader", tier="manager", title="Shop lead", specialty="", parent_id=ceo.id, by="human")
        _still(org, lead)
        hand = org.hire(kind="worker", tier="junior", title="Hand", specialty="", parent_id=lead.id, by="human")
        own = org.assign(by="human", assignee_id=lead.id, title="Run the shop part", instructions="x", directive_id=one.id)
        with pytest.raises(OrgError, match="you'll hear when"):
            org.assign(by=lead.id, assignee_id=hand.id, title="Shelf", instructions="x", directive_id=one.id, parent_task_id=own.id)
        q1 = checkins.ask(org, ceo.id, [choice("What do we build next?", "next")], based_on=[t.id], directive_id=one.id)
        assert "hand out work again" in _events(lead, "checkin")[-1]
        assert checkins.due(org, two), "a card about one request doesn't settle the other"
        checkins.ask(org, ceo.id, [choice("What do we build next?", "next")], based_on=[t.id], directive_id=two.id)
        await _call(org, ceo, "withdraw_question", {"question_ids": [q1.id], "reason": "out of date"})
        assert checkins.due(org, one), "taking it back isn't a way around it"
        q1 = checkins.ask(org, ceo.id, [choice("What do we build next?", "next")], based_on=[t.id], directive_id=one.id)
        org.answer(q1.id, by="human", answer="B")
        fresh = [{"choice": c, "leads_to": "Something new"} for c in ("Gift boxes", "A video")]
        assert checkins.ask(org, ceo.id, [choice("What do we build next?", "next", options=fresh)], based_on=[t.id], directive_id=one.id)
        await org.stop()
    run(go())


def test_the_direction_is_the_boss_choice_with_plans_off_or_questions_on(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path / "a", plan_approval="off")
        d, b = await _brief(org, cos)
        assert b.plan_state == ""
        with pytest.raises(ToolError, match=r"choos\w+ the direction"):
            await _call(org, ceo, "assign_task", {"agent_id": w.id, "title": "Build", "instructions": "x", "directive_id": b.id})
        assert _finish(org, w, b, by=ceo.id, research_only=True).instructions.startswith("Research only")
        await org.stop()
        org, *_ = await _org(tmp_path / "b", check_in_every="off")
        assert not checkins.on(org) and not org.directive(SHORT).checkin
        await org.stop()
    run(go())


def test_a_check_in_comes_due_as_work_gets_finished(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path, new=False, check_in_every=6)
        d = org.directive("Make the planter shop.", to_id=ceo.id)
        job = {"agent_id": w.id, "title": "More", "instructions": "x", "directive_id": d.id}
        _finish(org, w, d, 3)
        _finish(org, w, d, 3, research_only=True)
        assert not _events(ceo, "checkin"), "research isn't building"
        _finish(org, w, d)
        assert "coming up" in _events(ceo, "checkin")[-1]
        await _call(org, ceo, "assign_task", job)
        _finish(org, w, d, 2)
        assert "DUE" in _events(ceo, "checkin")[-1] and len(_events(ceo, "checkin")) == 2
        with pytest.raises(ToolError, match="gets to choose first"):
            await _call(org, ceo, "assign_task", job)
        await _call(org, ceo, "assign_task", {**job, "research_only": True})
        assert org.assign(by="human", assignee_id=w.id, title="Mine", instructions="x", directive_id=d.id)
        t = next(t for t in org.tasks.values() if t.status == "done")
        out = await _call(org, ceo, "check_in", {"choices": [choice("What do we build next?", "next")], "news": "It works.", "based_on": [t.id]})
        assert "carry on with the rest" in out
        await _call(org, ceo, "assign_task", job)       # what doesn't depend on it goes on before the answer
        q = org.open_questions_from(ceo.id)[0]
        org.answer(q.id, by="human", answer="B")
        assert checkins.finished(org, d) == 0
        await org.stop()
    run(go())


def test_options_have_to_be_real(tmp_path):
    async def go():
        org, ceo, _, w = await _org(tmp_path, new=False)
        d = org.directive("Make the shop.", to_id=ceo.id)
        t = _finish(org, w, d)
        yes = [{"choice": "Yes", "leads_to": "we go on"}, {"choice": "No", "leads_to": "we stop"}]
        for bad, why in ((choice(options=yes), "isn't an option"), (choice(options=yes[:1]), "2-4 different"),
                         (choice(found="Trust me."), "what the research found"),
                         (choice(options=[{"choice": "Red"}, {"choice": "Blue"}]), "leads to")):
            with pytest.raises(OrgError, match=why):
                checkins.ask(org, ceo.id, [bad], based_on=[t.id])
        for bad in (["nope.md"], ["../outside.md"], ["tk_nope"], None):
            with pytest.raises(OrgError):
                checkins.ask(org, ceo.id, [choice()], based_on=bad)
        with pytest.raises(OrgError, match="1 to 4"):
            checkins.ask(org, ceo.id, [choice(f"Which one, {i}?") for i in "abcde"], based_on=[t.id])
        assert not org.open_questions_from(ceo.id)
        await org.stop()
    run(go())


def test_plan_first_still_gets_its_plan_and_a_dismissed_card_goes_on(tmp_path):
    async def go():
        for ticked in (True, False):
            org, ceo, cos, w = await _org(tmp_path / str(ticked))
            d = org.directive(SHORT, plan=ticked)
            await _call(org, cos, "forward_directive", {"brief": "Objective: planters."})
            b = next(x for x in org.directives.values() if x.origin_id == d.id)
            t = _finish(org, w, b, by=ceo.id, research_only=True)
            q = checkins.ask(org, ceo.id, [choice()], based_on=[t.id])
            decisions.dismiss(org, q.id)
            assert "your own picks" in _events(ceo, "checkin")[-1]
            assert plans.state(org, b) == ("needed" if ticked else "") and ("submit_plan" in _events(ceo, "checkin")[-1]) is ticked
            assert not brain.active(org), "they didn't choose it"
            await org.stop()
    run(go())


def test_it_survives_a_restart_and_the_loss_of_the_asker(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        q = checkins.ask(org, ceo.id, [choice(), LOOK], based_on=[t.id])
        org.save_state()
        cfg = org.cfg
        await org.stop()
        org = Org(cfg)
        await org.start(load=True)
        for a in org.agents.values():
            org.runtimes[a.id].pause()
        d, b = org.directives[d.id], org.directives[b.id]
        assert checkins.with_boss(org, b) and checkins.first_due(org, b)
        org.answer(q.id, by="human", answer="1A 2B")
        assert not checkins.first_due(org, b) and b.plan_state == ""
        await org.stop()
    run(go())


def test_the_boss_can_drop_a_request_they_havent_chosen_for(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        q = checkins.ask(org, ceo.id, [choice()], based_on=[t.id])
        org._close_directive(d, "human")
        assert q.status == "cancelled" and org.kickoff_next, "the next request starts the business instead"
        assert org.directive("Sell wooden bird houses.").checkin == {"first": True}
        await org.stop()
    run(go())


def test_a_greeting_isnt_the_first_request_and_the_setting_turns_it_off(tmp_path):
    async def go():
        org, ceo, cos, _ = await _org(tmp_path / "a")
        assert not org.directive("hi").checkin and org.kickoff_next
        assert org.directive(SHORT).checkin == {"first": True} and not org.kickoff_next
        org.fire(cos.id, by="human", reason="not needed", replace=False)
        d = next(x for x in org.directives.values() if x.text == SHORT)
        assert d.to_id == ceo.id and plans.waiting(org, d) and checkins.first_due(org, d)
        await org.stop()
        org, ceo, *_ = await _org(tmp_path / "b", check_in_every=0)
        assert not org.directive(SHORT).checkin
        assert "check_in" not in [t["name"] for t in org.runtimes[ceo.id].tool_specs()]
        await org.stop()
    run(go())


def test_the_demo_goes_from_one_sentence_through_three_check_ins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = make_cfg(tmp_path)
    cfg["limits"]["check_in_every"] = 2
    with TestClient(create_app(cfg)) as c:
        cid = c.post("/api/companies", json={"name": "Planters", "brief": SHORT}).json()["id"]
        h, seen = {"X-Company": cid}, []
        end = time.time() + 40
        while len(seen) < 3 and time.time() < end:
            for q in c.get("/api/decisions", headers=h).json()["questions"]:
                if q["id"] not in seen and "What we found" in q["text"]:
                    seen.append(q["id"])
                    assert c.post(f"/api/questions/{q['id']}/answer", json={"answer": "go with your picks"}, headers=h).status_code == 200
            time.sleep(0.1)
        assert len(seen) == 3
        org = c.app.state.companies.orgs[cid]
        assert next(t for t in org.tasks.values()).research_only, "research comes before anything is built"
        assert sum(x["source"] == checkins.SOURCE for x in org.brain) == 4


def test_sketch_is_display_only_and_bad_input_never_stops_a_choice():
    raw = [dict(o) for o in LOOK["options"]]
    raw[0]["sketch"] = "rect 5 10 50 20 | circle 40 30 5 | line 0 0 100 60 | text 20 30 Oak"
    wanted = checkins.clean([LOOK])[0][0]["options"]
    for bad in ("rect 0 0 200 2", "circle 0 0 4", "<svg>", [], "text 5 5", "line 1 1 1 1",
                "|".join(["line 1 2 3 4"] * 25)):
        raw[1]["sketch"] = bad
        notes = []
        items, images = checkins.clean([dict(LOOK, options=raw)], notes)
        assert not images and items[0]["options"] == wanted
        assert items[0]["cards"][0]["sketch"][-1] == ["text", 20, 30, "Oak"]
        assert "sketch" not in items[0]["cards"][1] and "Skipped sketch 1B" in notes[0]
    raw[0]["image"] = "oak.png"
    assert "sketch" not in checkins.clean([dict(LOOK, options=raw)])[0][0]["cards"][0]


def test_sketch_tones_polys_and_arrows_are_kept_and_old_sketches_still_read():
    def read(sketch):
        return checkins._sketch(sketch)

    assert read("rect 5 10 50 20 | circle 40 30 5 | line 0 0 100 60 | text 20 30 Oak soft") == [
        ["rect", 5, 10, 50, 20], ["circle", 40, 30, 5], ["line", 0, 0, 100, 60], ["text", 20, 30, "Oak soft"]]
    assert read("rect 0 40 100 20 ground | circle 80 12 8 accent | poly 10 20 30 5 50 20 main | line 0 1 9 1 dash | "
                "arrow 5 5 40 5 warn | arrow 5 9 40 9") == [
        ["rect", 0, 40, 100, 20, "ground"], ["circle", 80, 12, 8, "accent"], ["poly", 10, 20, 30, 5, 50, 20, "main"],
        ["line", 0, 1, 9, 1, "dash"], ["arrow", 5, 5, 40, 5, "warn"], ["arrow", 5, 9, 40, 9]]
    assert len(read("|".join(["line 1 2 3 4"] * 24))) == 24
    assert len(read("poly " + " ".join(f"{n * 9} {n * n}" for n in range(8)))[0]) == 17
    for bad in ("rect 1 1 5 5 red", "rect 1 1 5 5 #fff", "rect 1 1 5 5 dash", "rect 1 1 5 5 main soft", "rect 1 1 main",
                "circle 9 9 3 url(x)", "poly 1 1 9 9", "poly 1 1 9 9 5", "poly 1 1 9 9 1 1", "poly 1 1 101 9 5 5",
                "poly 1 1 9 61 5 5", "poly " + "1 2 " * 9, "arrow 1 1 1 1", "arrow 1 1 101 1", "line 1 1 1 61",
                "rect -1 1 5 5", "rect 1.5 1 5 5", "text 1 1 " + "a" * 25, "path 1 1 2 2", "rect 1 1 5 5 |"):
        with pytest.raises(ValueError):
            read(bad)


def test_the_page_draws_only_checked_sketch_shapes():
    """The page checks each shape again before it becomes SVG."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node isn't installed")
    app = (Path(__file__).parents[1] / "static" / "app.js").read_text(encoding="utf-8")
    esc = next(line for line in app.splitlines() if line.startswith("const esc ="))
    code = app[app.index("const IBX_SHAPES"):app.index("function ibxCheckin")]
    good = [["rect", 0, 0, 100, 60], ["circle", 50, 30, 5], ["line", 0, 0, 9, 9], ["text", 0, 0, "<b>\"Oak"],
            ["rect", 1, 1, 8, 8, "main"], ["poly", 1, 1, 9, 1, 5, 9, "sky"], ["arrow", 1, 1, 30, 1, "dash"]]
    bad = [[["rect", 1, 1, 5, 5, '"><script>']], [["rect", 1, 1, 5, 5, "dash"]], [["rect", "1", 1, 5, 5]],
           [["rect", 1, 1, 5]], [["rect", 99, 1, 5, 5]], [["circle", 1, 1, 5]], [["line", 1, 61, 5, 5]],
           [["arrow", 1, 1, 1, 1]], [["poly", 1, 1, 9, 9]], [["constructor", 1, 1]], [["svg", 1, 1]], [["text", 1, 1]],
           [["text", 1, 1, 5]], ["rect"], [["line", 1, 1, 5, 5]] * 25, []]
    script = f"{esc}\n{code}\nprocess.stdout.write(JSON.stringify([{json.dumps([good, *bad])}].flat(1).map(ibxSketch)))"
    drawn, *refused = json.loads(subprocess.run([node, "-"], input=script, capture_output=True, text=True,
                                                encoding="utf-8", check=True).stdout)
    assert refused == [""] * len(bad)
    assert "<polygon" in drawn and 'class="arrow t-dash"' in drawn and "&lt;b&gt;&quot;Oak</text>" in drawn
    assert "<b>" not in drawn


def test_leaders_are_told_every_option_keeps_what_the_boss_asked_for(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        assert "Every option is fully the thing the boss asked for" in prompts.leader_system(org, org.top_leaders()[0])
        await org.stop()
    run(go())


def test_settling_removes_outdated_facts_but_never_the_bosss_own(tmp_path):
    async def go():
        org, ceo, cos, w = await _org(tmp_path)
        d, b = await _brief(org, cos)
        t = _finish(org, w, b, by=ceo.id, research_only=True)
        earlier = brain.add(org, "We make hanging baskets.", "product", source=checkins.SOURCE)
        suggested = brain.add(org, "Baskets are wicker.", "product", source="CEO", by=ceo.id)
        typed = brain.add(org, "We sell at markets.", "other")
        pinned = brain.add(org, "No plastic.", "rules", source=checkins.SOURCE, pinned=True)
        q = checkins.ask(org, ceo.id, [choice()], based_on=[t.id])
        org.answer(q.id, by="human", answer="planters only from now on")
        args = {"question_id": q.id, "decided": [{"choice": 0, "decided": "Planters only"}]}
        for bad in (typed["id"], pinned["id"], "bf_nope"):
            with pytest.raises(ToolError, match="replace"):
                await _call(org, ceo, "settle_check_in", {**args, "replaces": [earlier["id"], bad]})
        assert earlier in org.brain and q.checkin["reading"], "a refused call changes nothing"
        await _call(org, ceo, "settle_check_in", {**args, "replaces": [earlier["id"], suggested["id"]]})
        assert earlier not in org.brain and suggested not in org.brain and typed in org.brain and pinned in org.brain
        said = org.feed[-1].text
        assert "This is how we understood" in said and "- We make hanging baskets." in said and "- Baskets are wicker." in said
        await org.stop()
    run(go())
