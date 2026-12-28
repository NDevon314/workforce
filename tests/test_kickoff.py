"""The kickoff questions of a new business (kickoff.py): nothing is briefed or assigned until the boss answers them, the
answers reach the brief and the Brain, and then the plan still needs the boss's Go."""
import json

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for

from workforce import brain, decisions, kickoff, plans, prompts, routines
from workforce.org import Org, OrgError
from workforce.server import create_app
from workforce.tools import ToolError

SHORT = "We make phone games. The first one is a word puzzle with daily hints."
QS = [{"topic": "first_result", "question": "What should we finish first?",
       "options": ["A small playable demo", "A full first level", "A) Art style samples (recommended)"]},
      {"topic": "money", "question": "How much may we spend?", "options": ["Nothing for now", "Up to $50", "Ask each time"]},
      {"topic": "customers", "question": "Who is it for?", "options": ["Tablet players", "Phone players"]},
      {"topic": "look", "question": "What should it look like?", "options": ["Soft watercolour", "Paper cut-outs", "Bold letters"]}]
STEPS = ["Designer: one-page concept in design/", "Engineer: a playable round in game/", "CEO: review and report"]


async def _org(tmp_path, kickoff_next=True, load=False, **limits):
    cfg = make_cfg(tmp_path)
    cfg["limits"].update({"kickoff_questions": True, "check_in_every": 0, **limits})
    org = Org(cfg)
    await org.start(load=load)
    ceo, cos = org.top_leaders()[0], org.comms_agent()
    for a in org.agents.values():
        org.runtimes[a.id].pause()        # nobody takes turns during the test
    if not load:
        org.kickoff_next = kickoff_next
    return org, ceo, cos


async def _call(org, agent, tool, args):
    return await org.runtimes[agent.id].tools[tool].handler(org.runtimes[agent.id], args)


def _offered(org, a):
    return "ask_kickoff" in [t["name"] for t in org.runtimes[a.id].tool_specs()]


def _last(a, kind):
    return [e for e in a.inbox if e.get("kind") == kind][-1]["text"]


def test_a_short_brief_gets_the_questions_then_a_plan(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        assert not _offered(org, cos), "not in the prompt until it's needed"
        w = org.hire(kind="worker", tier="junior", title="Designer", specialty="", parent_id=ceo.id, by="human")
        d = org.directive(SHORT)
        assert len(SHORT) < 400 and d.plan_state == "brief" and kickoff.state(org, d) == "ask"
        assert "ask_kickoff" in _last(cos, "directive") and _offered(org, cos) and not _offered(org, ceo)
        assert "Kickoff first" in prompts.comms_briefing(org, cos, [])
        work = {"agent_id": w.id, "title": "Concept", "instructions": "Write it."}
        for extra in ({}, {"directive_id": d.id}, {"research_only": True}):
            with pytest.raises(ToolError, match="kickoff questions"):
                await _call(org, ceo, "assign_task", {**work, **extra})
        with pytest.raises(ToolError, match="kickoff questions"):
            await _call(org, cos, "forward_directive", {"brief": "Objective: the game."})
        with pytest.raises(ToolError, match="4 to 6"):
            await _call(org, cos, "ask_kickoff", {"questions": QS[:2]})

        out = await _call(org, cos, "ask_kickoff", {"questions": QS})
        q = org.questions[d.kickoff["qid"]]
        assert q.id in out and q.to_id == "human" and kickoff.state(org, d) == "asked" and not _offered(org, cos)
        form = decisions.parse(q.text)
        assert [len(x["options"]) for x in form["items"]] == [3, 3, 2, 3] and not form["ambiguous"]
        assert all([o["recommended"] for o in x["options"]][:2] == [True, False] for x in form["items"])
        assert form["items"][0]["options"][2]["label"] == "Art style samples", "its own letter and remark are dropped"
        with pytest.raises(ToolError, match="hasn't answered"):
            await _call(org, cos, "forward_directive", {"brief": "Objective: the game."})
        with pytest.raises(ToolError, match="already has"):
            await _call(org, cos, "ask_kickoff", {"questions": QS})
        assert org.directive_moving(d)

        org.answer(q.id, by="human", answer="1B 2A 4C\n3: Puzzle fans who like hard games")
        assert kickoff.state(org, d) == "" and not brain.gap_due(org)
        facts = {(c["category"], c["text"]) for c in brain.active(org)}
        assert facts == {("product", "First finished thing: A full first level"), ("rules", "Spending: Nothing for now"),
                         ("customers", "Who it's for: Puzzle fans who like hard games"),
                         ("brand", "Look and tone: Bold letters")}
        told = _last(cos, "kickoff")
        assert "- What should we finish first? A full first level" in told and "forward_directive" in told

        await _call(org, cos, "forward_directive", {"brief": "Objective: the game."})
        b = next(x for x in org.directives.values() if x.origin_id == d.id)
        assert b.to_id == ceo.id and "What should it look like? Bold letters" in b.text and b.plan_state == "needed"
        with pytest.raises(ToolError, match="needs a plan"):
            await _call(org, ceo, "assign_task", {**work, "directive_id": b.id})
        await _call(org, ceo, "submit_plan", {"directive_id": b.id, "steps": STEPS})
        org.answer(b.plan["qid"], by="human", answer="A")
        await _call(org, ceo, "assign_task", {**work, "directive_id": b.id})

        later = org.directive("Now make the menu.")
        assert later.kickoff == {} and later.plan_state == "", "only the first directive starts a business"
        await org.stop()
    run(go())


@pytest.mark.parametrize("said", ["go with your picks", "Just go ahead.", "Yes", "skip the questions, just start"])
def test_go_with_your_picks_takes_every_recommended_choice(tmp_path, said):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.answer(q.id, by="human", answer=said)
        assert "Soft watercolour" in d.kickoff["answer"] and "Not answered" not in d.kickoff["answer"]
        assert "Look and tone: Soft watercolour" in [c["text"] for c in brain.active(org)]
        await org.stop()
    run(go())


def test_codes_mixed_with_words_keep_their_meaning(tmp_path):
    async def go():
        for n, said in enumerate(("1B, go with your picks for the rest", "1b and yes to the others")):
            org, _, cos = await _org(tmp_path / str(n))
            d = org.directive(SHORT)
            org.answer(kickoff.ask(org, cos.id, QS).id, by="human", answer=said)
            facts = [c["text"] for c in brain.active(org)]
            assert "First finished thing: A full first level" in facts and "Look and tone: Soft watercolour" in facts
            assert "In the boss's words" not in d.kickoff["answer"] and "Not answered" not in d.kickoff["answer"]
            await org.stop()

        org, _, cos = await _org(tmp_path / "words")
        org.directive(SHORT)
        org.answer(kickoff.ask(org, cos.id, QS).id, by="human", answer="1B, at most $50, tell me 2 a week")
        fact = [c["text"] for c in brain.active(org)][0]
        assert "A full first level, at most $50, tell me 2 a week" in fact and "1B" not in fact
        await org.stop()
    run(go())


def test_own_words_and_half_an_answer(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        words = "Keep it tiny, go with your picks but make it paper cut-outs" + " and use paper" * 24
        org.answer(kickoff.ask(org, cos.id, QS).id, by="human", answer=words)
        said = d.kickoff["answer"]
        assert said.startswith(f"In the boss's words: {words}") and "What should it look like? Soft watercolour" in said
        assert [c["text"] for c in brain.active(org)] == [words]
        await org.stop()

        org, _, cos = await _org(tmp_path / "two")
        d = org.directive(SHORT)
        org.answer(kickoff.ask(org, cos.id, QS).id, by="human", answer="1B")
        answered, rest = d.kickoff["answer"].split("Not answered, so your own recommended choices:")
        assert "A full first level" in answered and "Nothing for now" in rest
        assert [c["text"] for c in brain.active(org)] == ["First finished thing: A full first level"]
        await org.stop()
    run(go())


def test_the_form_starts_the_kickoff_and_can_skip_it(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = make_cfg(tmp_path)
    cfg["limits"].update(kickoff_questions=True, check_in_every=0)
    with TestClient(create_app(cfg)) as c:
        orgs = c.app.state.companies.orgs

        def directive(cid, text):
            return c.post("/api/directives", json={"text": text}, headers={"X-Company": cid}).json()
        asked = c.post("/api/companies", json={"name": "Games", "brief": SHORT}).json()["id"]
        d = next(iter(orgs[asked].directives.values()))
        assert d.kickoff and not orgs[asked].kickoff_next
        blank = c.post("/api/companies", json={"name": "Blank"}).json()["id"]
        assert orgs[blank].kickoff_next
        assert directive(blank, SHORT)["kickoff"] == {"state": "ask"}
        assert directive(blank, "And a website.")["kickoff"] == {}
        skip = c.post("/api/companies", json={"name": "Skip", "brief": SHORT, "skip_questions": True}).json()["id"]
        d = next(iter(orgs[skip].directives.values()))
        assert d.kickoff == {} and d.plan_state == ""
        first = c.get("/api/companies").json()["current"]
        assert directive(first, SHORT)["kickoff"] == {}, "a business that was already there"


def test_the_setting_turns_it_off(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path, kickoff_questions=False)
        assert org.directive(SHORT).kickoff == {}
        org.cfg["limits"]["kickoff_questions"] = True
        assert org.directive(SHORT).kickoff == {}, "turning it on later doesn't make an old business new"
        await org.stop()
    run(go())


def test_plan_approval_off_keeps_the_questions(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path, plan_approval="off")
        d = org.directive(SHORT)
        assert kickoff.state(org, d) == "ask" and d.plan_state == ""
        org.answer(kickoff.ask(org, cos.id, QS).id, by="human", answer="yes")
        assert org.forward_directive(cos.id, "Objective: the game.").plan_state == ""
        await org.stop()
    run(go())


def test_a_restart_keeps_the_questions_and_old_saves_load(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        org.save_state()
        await org.stop()
        org, _, cos = await _org(tmp_path, load=True)
        assert org.kickoff_next, "a blank new business still starts with the questions after a restart"
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.save_state()
        await org.stop()

        org, _, cos = await _org(tmp_path, load=True)
        d = org.directives[d.id]
        assert kickoff.state(org, d) == "asked" and not org.kickoff_next
        with pytest.raises(OrgError, match="hasn't answered"):
            org.forward_directive(cos.id, "Objective: the game.")
        org.answer(q.id, by="human", answer="1A 2A 3A 4B")
        assert "Paper cut-outs" in org.forward_directive(cos.id, "Objective: the game.").text
        org.save_state()
        await org.stop()

        path = org.meta / "state.json"           # as a business saved before this existed
        data = json.loads(path.read_text(encoding="utf-8"))
        data["settings"].pop("kickoff_next")
        for x in data["directives"]:
            x.pop("kickoff")
        for x in data["questions"]:
            x.pop("kickoff_for")
        path.write_text(json.dumps(data), encoding="utf-8")
        org, ceo, cos = await _org(tmp_path, load=True)
        assert not org.kickoff_next and all(x.kickoff == {} for x in org.directives.values())
        assert org.directive("Something else.").kickoff == {}
        await org.stop()
    run(go())


def test_a_question_that_goes_away_is_asked_again(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        for gone in (lambda q: org.withdraw_question(q.id, by=cos.id, reason="oops"), lambda q: org.expire_question(q.id)):
            q = kickoff.ask(org, cos.id, QS)
            gone(q)
            assert kickoff.state(org, d) == "ask" and _offered(org, cos)
            assert "ask_kickoff" in org.stall_note(cos, d) and "submit_plan" not in org.stall_note(cos, d)
            with pytest.raises(OrgError, match="kickoff questions"):
                org.forward_directive(cos.id, "Objective: the game.")
        # The boss dismissing the card means "you decide": it's over, and nothing is written in the Brain for them.
        q = kickoff.ask(org, cos.id, QS)
        decisions.dismiss(org, q.id)
        assert kickoff.state(org, d) == "" and "Soft watercolour" in org.forward_directive(cos.id, "The game.").text
        assert not brain.active(org) and not any(e.get("kind") == "withdrawn" for e in cos.inbox)
        await org.stop()
    run(go())


def test_closing_it_unasked_leaves_the_kickoff_for_the_next_directive(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        hi = org.directive("Hi, is anyone there?")
        await _call(org, cos, "report_to_boss", {"message": "Yes, ready.", "directive_id": hi.id, "close_directive": True})
        with pytest.raises(OrgError, match="kickoff questions"):
            org.forward_directive(cos.id, "Start anyway.", origin_id=hi.id)
        d = org.directive(SHORT)
        assert kickoff.state(org, d) == "ask"
        q = kickoff.ask(org, cos.id, QS)
        org._close_directive(d, "human")
        assert q.status == "cancelled" and org.kickoff_next
        await org.stop()
    run(go())


def test_straight_to_the_ceo_the_ceo_asks_and_plans(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT, to_id=ceo.id)
        assert d.plan_state == "needed" and _offered(org, ceo) and not _offered(org, cos)
        assert "Kickoff first" in plans.directive_note(org, d)
        with pytest.raises(OrgError, match="kickoff questions"):
            plans.submit(org, ceo.id, d.id, steps=STEPS)
        org.answer(kickoff.ask(org, ceo.id, QS).id, by="human", answer="ok")
        assert "submit_plan" in _last(ceo, "kickoff")
        plans.submit(org, ceo.id, d.id, steps=STEPS)
        await org.stop()
    run(go())


def test_the_demo_runs_from_the_questions_to_the_work(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["limits"].update(kickoff_questions=True, check_in_every=0)
        org = Org(cfg)
        await org.start(load=False)
        org.kickoff_next = True
        org.directive(SHORT)
        for said in ("go with your picks", "A"):       # the kickoff questions, then the CEO's plan
            assert await wait_for(lambda: [q for q in org.questions.values() if q.status == "open" and q.to_id == "human"])
            assert not org.tasks, "no work before the boss has answered both"
            org.answer(next(q.id for q in org.questions.values() if q.status == "open"), by="human", answer=said)
        assert await wait_for(lambda: org.tasks)
        await org.stop()
    run(go())


@pytest.mark.parametrize("said", ["1D 2A 3A 4A", "1D make it cosy", "1D art, please\n2A", "9A"])
def test_a_choice_that_isnt_there_is_kept_as_words(tmp_path, said):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        org.answer(kickoff.ask(org, cos.id, QS).id, by="human", answer=said)      # question 1 has A, B and C
        assert kickoff.state(org, d) == "" and d.kickoff["state"] == "done" and _last(cos, "kickoff")
        await org.stop()
    run(go())


def test_firing_the_chief_of_staff_hands_the_kickoff_to_the_ceo(tmp_path):
    async def go():
        for asked in (False, True):
            org, ceo, cos = await _org(tmp_path / str(asked))
            d = org.directive(SHORT)
            if asked:
                kickoff.ask(org, cos.id, QS)
            org.fire(cos.id, by="human", reason="not needed", replace=False)
            assert d.to_id == ceo.id and kickoff.state(org, d) == "ask" and _offered(org, ceo)
            assert "ask_kickoff" in _last(ceo, "directive")
            org.answer(kickoff.ask(org, ceo.id, QS).id, by="human", answer="yes")
            assert d.plan_state == "needed", "the CEO's plan still comes next"
            await org.stop()
    run(go())


def test_staff_cant_close_their_way_past_the_questions(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        with pytest.raises(OrgError, match="kickoff questions"):
            org.report_to_boss(cos.id, "On it!", directive_id=d.id, close=True)
        assert d.status == "open"
        org._close_directive(d, "human")                 # the boss dropped it: still nothing to work on
        with pytest.raises(OrgError, match="hasn't said what to do"):
            org.forward_directive(cos.id, "Objective: the game.")
        await org.stop()

        org, ceo, cos = await _org(tmp_path / "hi")      # "hi", and the real request before anyone answered
        hi, real = org.directive("hi there"), org.directive(SHORT)
        org.report_to_boss(cos.id, "Hello!", directive_id=hi.id, close=True)
        assert kickoff.state(org, real) == "ask" and real.plan_state == "brief" and not org.kickoff_next
        await org.stop()
    run(go())


def test_work_the_boss_hands_out_can_be_passed_down(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        w = org.hire(kind="worker", tier="local", title="Writer", specialty="", parent_id=ceo.id, by="human")
        mine = org.assign(by="human", assignee_id=ceo.id, title="Tidy up", instructions="Sort the files.")
        org.assign(by=ceo.id, assignee_id=w.id, title="Sort", instructions="Do it.", parent_task_id=mine.id)
        with pytest.raises(OrgError, match="hasn't said what to do"):
            kickoff.gate(org, ceo.id, None)
        await org.stop()
    run(go())


def test_a_leader_that_cant_ask_gets_the_usual_questions_sent(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        for _ in range(int(org.cfg["limits"].get("stall_retries", 2)) + 1):
            org.after_turn(cos, [], empty=True)
        assert kickoff.state(org, d) == "asked" and not cos.stuck and cos.stalls == 0
        org.answer(d.kickoff["qid"], by="human", answer="go with your picks")
        assert "Nothing without asking you first" in d.kickoff["answer"]
        await org.stop()
    run(go())


def test_what_the_boss_sends_meanwhile_waits_too(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Designer", specialty="", parent_id=ceo.id, by="human")
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        more = org.directive("Make it watercolour and start with the menu.")
        assert more.kickoff == {} and more.plan_state == "brief", "it needs a plan like the first one"
        assert d.id in _last(cos, "directive")
        fwd = {"brief": "Objective: watercolour.", "origin_directive_id": more.id}
        with pytest.raises(ToolError, match="kickoff questions"):
            await _call(org, cos, "forward_directive", fwd)
        with pytest.raises(OrgError, match="kickoff questions"):
            org.assign(by=ceo.id, assignee_id=w.id, title="Base", instructions="Draw it.", directive_id=more.id)
        with pytest.raises(OrgError, match="kickoff questions"):
            routines.create(org, by=ceo.id, title="Build", brief="Build it.", assignee_id=w.id, schedule="every 15m")
        assert org.directive_moving(more), "it's the boss's move, not a stall"
        org.assign(by="human", assignee_id=w.id, title="Logo", instructions="The boss can always hand out work.")

        org.answer(q.id, by="human", answer="ok")
        with pytest.raises(ToolError, match="Which directive"):      # or the brief would skip the plan
            await _call(org, cos, "forward_directive", {"brief": "Objective: watercolour."})
        await _call(org, cos, "forward_directive", fwd)
        b = next(x for x in org.directives.values() if x.origin_id == more.id)
        assert b.plan_state == "needed"
        await org.stop()
    run(go())


def test_a_new_business_never_starts_by_itself(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        org.hire(kind="worker", tier="junior", title="Designer", specialty="", parent_id=ceo.id, by="human")
        org.cfg["mock_mode"] = False
        for a in org.agents.values():
            a.status, a.inbox = "idle", []
        org.check_idle_capacity(now=1e10)
        assert getattr(org, "_capacity_idle_since", None) is None, "it waits for the boss's first request"
        org.kickoff_next = False
        org.check_idle_capacity(now=1e10)
        assert org._capacity_idle_since == 1e10
        org.cfg["mock_mode"] = True
        await org.stop()
    run(go())


@pytest.mark.parametrize("text", ["Pick: A) a shop, B) an app",
                                  "Which one should we make? A) a candle shop B) a soap shop. You decide."])
def test_a_request_with_its_own_choices_still_gets_the_questions(tmp_path, text):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(text)
        q = kickoff.ask(org, cos.id, QS)
        assert [len(x["options"]) for x in decisions.parse(q.text)["items"]] == [3, 3, 2, 3]
        assert kickoff.state(org, d) == "asked"
        await org.stop()
    run(go())


def test_questions_that_cant_be_sent_never_crash_the_leader(tmp_path, monkeypatch):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        monkeypatch.setattr(kickoff, "DEFAULT", QS[:1])
        assert kickoff.ask_default(org, d) is False and kickoff.state(org, d) == "ask"
        await org.stop()
    run(go())


def test_what_counts_as_small_talk():
    for t in ("hi", "Hi, is anyone there?", "Hello!", "What can you do?", "anyone there?"):
        assert kickoff._small_talk(t), t
    for t in ("Make a space game", "Build me a website", "Could you build me a shop for candles?", "Candle shop"):
        assert not kickoff._small_talk(t), t


def test_two_greetings_closed_in_any_order_keep_the_questions(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        a, b = org.directive("hi"), org.directive("anyone there?")
        org._close_directive(b, cos.id)
        org._close_directive(a, cos.id)
        assert org.kickoff_next and org.directive(SHORT).kickoff
        await org.stop()
    run(go())


@pytest.mark.parametrize("limit, step", [("big", "submit_plan"), ("off", "Hand out the work")])
def test_held_work_goes_on_once_the_questions_are_answered(tmp_path, limit, step):
    async def go():
        org, ceo, cos = await _org(tmp_path, plan_approval=limit)
        d = org.directive(SHORT)
        more = org.directive("Also start a blog.", to_id=ceo.id)
        assert org.directive_moving(more) and not org.directive_moving(d), "only the one who has to ask is chased"
        q = kickoff.ask(org, cos.id, QS)
        assert org.directive_moving(d)
        ceo.inbox.clear()
        org.answer(q.id, by="human", answer="ok")
        told = [e for e in ceo.inbox if e["kind"] == "kickoff"]
        assert [e["ref"] for e in told] == [more.id] and step in told[0]["text"]
        assert not kickoff.held(org, more)
        await org.stop()
    run(go())


def test_held_work_goes_on_when_the_request_is_dropped(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        more = org.directive("Also start a blog.", to_id=ceo.id)
        org._close_directive(d, "human")
        assert kickoff.state(org, more) == "ask", "it's the business's first request now"
        third = org.directive("And a shop.", to_id=cos.id)
        org.answer(kickoff.ask(org, ceo.id, QS).id, by="human", answer="ok")
        assert [e["ref"] for e in cos.inbox if e["kind"] == "kickoff"] == [third.id]
        await org.stop()
    run(go())


def test_a_routine_is_no_way_around_a_plan_but_the_boss_s_own_task_may_have_one(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Designer", specialty="", parent_id=ceo.id, by="human")
        job = {"title": "News", "brief": "Sum it up.", "agent_id": w.id, "schedule": "every 4 hours"}
        t = org.assign(by="human", assignee_id=ceo.id, title="Daily news", instructions="Set up a daily news summary.")
        await _call(org, ceo, "create_routine", job)
        org.cancel_task(t.id, by="human", reason="test")

        org.kickoff_next = False
        big = org.directive("Build the shop. " * 40, to_id=ceo.id)
        small = org.directive("Post a tip every day.", to_id=ceo.id)
        job["title"] = "Tip"
        with pytest.raises(ToolError, match="Which directive"):
            await _call(org, ceo, "create_routine", job)
        with pytest.raises(ToolError, match="plan"):
            await _call(org, ceo, "create_routine", {**job, "directive_id": big.id})
        await _call(org, ceo, "create_routine", {**job, "directive_id": small.id})
        await org.stop()
    run(go())


@pytest.mark.parametrize("new", [True, False])
def test_firing_the_chief_of_staff_loses_nothing_the_boss_sent(tmp_path, new):
    async def go():
        org, ceo, cos = await _org(tmp_path, kickoff_next=new)
        org.directive(SHORT)
        more = org.directive("Also start a blog.", plan=True)
        if new:
            kickoff.ask(org, cos.id, QS)
        org.fire(cos.id, by="human", reason="test")
        assert more.to_id == ceo.id and more.plan_state == "needed"
        if new:
            assert more.id not in [e.get("ref") for e in ceo.inbox]
            org.answer(kickoff.ask(org, ceo.id, QS).id, by="human", answer="ok")
        told = [e for e in ceo.inbox if e.get("ref") == more.id]
        assert len(told) == 1 and "submit_plan" in told[0]["text"]
        await org.stop()
    run(go())
