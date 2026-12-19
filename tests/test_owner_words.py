"""What the boss types on a question card is never dropped: it travels with the answer (decisions.with_notes)."""
import json

import pytest

from fastapi.testclient import TestClient

from conftest import make_cfg, run

from test_kickoff import QS, SHORT, STEPS, _call, _last, _org

from workforce import brain, decisions, kickoff, prompts
from workforce.models import FIRED, Directive, Task
from workforce.org import Org

NOTE = "Check in with me every day, and ask me what I want before you design anything"
MULTI = ("3 open decisions, reply '1A 2A…'\n"
         "1) Currency: A) USD (recommended) B) CAD\n"
         "2) Domain: A) shop.com B) shop.io\n")


def test_a_note_asked_back_before_the_answer_wins_and_is_pinned(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.ask_back(q.id, NOTE)
        org.answer(q.id, by="human", answer="1B 2A 3A 4C")
        assert d.kickoff["answer"].startswith("In the boss's own words")
        assert NOTE in d.kickoff["answer"] and "- What should we finish first? A full first level" in d.kickoff["answer"]
        pinned = [c for c in brain.active(org) if c.get("pinned")]
        assert any(NOTE in c["text"] and c["category"] == "rules" for c in pinned)
        first = brain.prompt_block(org).splitlines()
        assert NOTE in next(x for x in first if x.startswith("- ["))
        assert "First finished thing: A full first level" in [c["text"] for c in brain.active(org)]
        told = _last(cos, "kickoff")
        assert NOTE in told and "their words win" in told
        assert f"{decisions.ADDED}: {NOTE}" in q.answer
        assert f"{decisions.ADDED}: {NOTE}" in decisions.record_text(org, decisions.record_path(q.id))
        await _call(org, cos, "forward_directive", {"brief": "Objective: the game."})
        b = next(x for x in org.directives.values() if x.origin_id == d.id)
        assert NOTE in b.text
        await org.stop()
    run(go())


def test_a_note_sent_with_the_answer_and_with_go_with_your_picks(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.answer(q.id, by="human", answer="go with your picks", note="Short messages please")
        assert "Soft watercolour" in d.kickoff["answer"] and "Not answered" not in d.kickoff["answer"]
        assert "Short messages please" in d.kickoff["answer"]
        assert any("Short messages please" in c["text"] and c.get("pinned") for c in brain.active(org))
        await org.stop()
        org, _, cos = await _org(tmp_path / "two")
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.answer(q.id, by="human", answer="1B 2A 3A 4C", note="Line one\nline two")
        assert "Line one / line two" in d.kickoff["answer"]
        await org.stop()
    run(go())


def test_explain_this_adds_no_note(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.ask_back(q.id, "")
        org.answer(q.id, by="human", answer="1B 2A 3A 4C")
        assert "own words" not in d.kickoff["answer"] and decisions.ADDED not in q.answer
        assert not any(c.get("pinned") for c in brain.active(org))
        await org.stop()
    run(go())


def test_a_long_note_becomes_a_few_short_facts(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        long = " ".join(f"word{n:03d}" for n in range(88))[:700]
        org.answer(q.id, by="human", answer="1B 2A 3A 4C", note=long)
        facts = [c["text"] for c in brain.active(org) if c.get("pinned")]
        assert 1 <= len(facts) <= 4 and all(len(x) <= 300 for x in facts)
        assert all(any(w in x for x in facts) for w in long.split()), "every word of it is pinned"
        assert long in d.kickoff["answer"]
        await org.stop()
    run(go())


FIRST = "- What should we finish first? A full first level"
LONG = " ".join(f"word{n:03d}" for n in range(243)) + " lantern"       # about as long as a card takes (2000)


def test_the_longest_note_never_pushes_the_choices_out(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        assert 1940 < len(LONG) <= decisions.FILL_MAX
        org.answer(q.id, by="human", answer="1B 2A 3A 4C", note=LONG)
        told = _last(cos, "kickoff")
        assert FIRST in told and "- What should it look like? Bold letters" in told and "lantern" in told
        await _call(org, cos, "forward_directive", {"brief": "Objective: the game."})
        b = next(x for x in org.directives.values() if x.origin_id == d.id)
        assert FIRST in b.text and "- What should it look like? Bold letters" in b.text and "lantern" in b.text
        pinned = [c["text"] for c in brain.active(org) if c.get("pinned")]
        assert len(pinned) == kickoff.PIN_CARDS and all(len(x) <= 300 for x in pinned), "room is left for other facts"
        assert any("(1/4) word000" in x for x in pinned) and any(x.endswith(f"docs/boss-decisions/{q.id}.md)") for x in pinned)
        assert "First finished thing: A full first level" in brain.prompt_block(org), "the choices still show"
        await org.stop()

        org, _, cos = await _org(tmp_path / "two")       # two of them: each is cut, the choices are all there
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.ask_back(q.id, LONG.replace("word", "term"))
        org.answer(q.id, by="human", answer="1B 2A 3A 4C", note=LONG)
        told = _last(cos, "kickoff")
        assert FIRST in told and "- What should it look like? Bold letters" in told
        assert "term000" in told and "word000" in told and "…" in told and "lantern" in q.answer
        assert len(d.kickoff["answer"]) <= kickoff.MAX_ANSWER + kickoff.MAX_NOTES
        await org.stop()
    run(go())


def test_codes_typed_in_the_note_box_of_the_first_questions_are_an_answer(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.answer(q.id, by="human", answer="1A 2A 3A 4A", note="1B, your picks for the rest")
        assert FIRST in d.kickoff["answer"] and "- How much may we spend? Nothing for now" in d.kickoff["answer"]
        assert "own words" not in d.kickoff["answer"] and decisions.ADDED not in q.answer
        assert not any(c.get("pinned") for c in brain.active(org))
        assert "First finished thing: A full first level" in [c["text"] for c in brain.active(org)]
        await org.stop()

        org, _, cos = await _org(tmp_path / "two")
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.answer(q.id, by="human", answer="1B 2A 3A 4C", note="go with your picks")
        assert FIRST in d.kickoff["answer"] and "- What should it look like? Bold letters" in d.kickoff["answer"]
        assert "own words" not in d.kickoff["answer"] and not any(c.get("pinned") for c in brain.active(org))
        await org.stop()

        org, _, cos = await _org(tmp_path / "three")     # any other words in it: still a note
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.answer(q.id, by="human", answer="1A 2A 3A 4A", note="1B and keep it cheap")
        assert "- What should we finish first? A small playable demo" in d.kickoff["answer"]
        assert any("1B and keep it cheap" in c["text"] and c.get("pinned") for c in brain.active(org))
        await org.stop()
    run(go())


def test_what_the_note_box_does_to_an_answer():
    q = type("Q", (), {"kickoff_for": "d1", "text": "Before we start\n1) One?\nA) x\nB) y\n2) Two?\nA) x\nB) y\n3) Three?\nA) x\nB) y"})
    assert kickoff.note_as_answer(q, "1A 2A 3A", "2b") == ("1A 2B 3A", "")
    assert kickoff.note_as_answer(q, "go with your picks", "3B") == ("1A 2A 3B", "")
    assert kickoff.note_as_answer(q, "1A", "your picks for the rest") == ("1A 2A 3A", "")
    assert kickoff.note_as_answer(q, "1A, and at most $50", "1B 3B") == ("1B, and at most $50 3B", "")
    for note in ("9B", "2B but smaller", "thanks", "", "2 a week"):
        assert kickoff.note_as_answer(q, "1A 2A 3A", note) == ("1A 2A 3A", note)
    plain = type("Q", (), {"kickoff_for": "", "text": q.text})
    assert kickoff.note_as_answer(plain, "1A 2A 3A", "2B") == ("1A 2A 3A", "2B")


def test_a_plans_go_stays_go_and_the_note_goes_to_its_leader(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        org.answer(kickoff.ask(org, cos.id, QS).id, by="human", answer="go with your picks")
        await _call(org, cos, "forward_directive", {"brief": "Objective: the game."})
        b = next(x for x in org.directives.values() if x.origin_id == d.id)
        await _call(org, ceo, "submit_plan", {"directive_id": b.id, "steps": STEPS})
        qid = b.plan["qid"]
        org.ask_back(qid, "does step 2 include the menu")
        org.answer(qid, by="human", answer="A")
        assert org.questions[qid].answer == "A" and b.plan_state == "approved"
        ev = _last(ceo, "boss_note")
        assert "does step 2 include the menu" in ev and qid in ev
        await org.stop()
    run(go())


def test_an_agents_plain_question_keeps_the_note(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        q = org.ask(ceo.id, "Which name?", to_id="human")
        org.answer(q.id, by="human", answer="Brightside", note="Nothing with a number in it")
        assert q.answer == f"Brightside\n{decisions.ADDED}: Nothing with a number in it"
        assert not [e for e in ceo.inbox if e.get("kind") == "boss_note"]
        await org.stop()
    run(go())


def test_explain_puts_the_added_line_after_the_spelled_out_items():
    line = f"{decisions.ADDED}: call me"
    out = decisions.explain(MULTI, f"1B 2A\n{line}")
    assert out.splitlines() == ["1B Currency: CAD", "2A Domain: shop.com", line]
    odd = f"hello there\n{line}"
    assert decisions.explain(MULTI, odd) == odd


def test_the_api_takes_a_note_and_notes(tmp_path, monkeypatch):
    from workforce.server import create_app
    from conftest import make_cfg
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    with TestClient(create_app(cfg)) as c:
        org = next(iter(c.app.state.companies.orgs.values()))
        for a in org.agents.values():
            org.runtimes[a.id].pause()
        cos = org.comms_agent()
        q1 = org.ask(cos.id, "Mug colour?\nA) Blue\nB) Red", to_id="human")
        q2 = org.ask(cos.id, MULTI, to_id="human")
        r = c.post("/api/decisions/answer", json={"id": q1.id, "answer": "B", "note": "matte please"})
        assert r.status_code == 200 and f"{decisions.ADDED}: matte please" in q1.answer
        assert c.post("/api/decisions/answer", json={"id": q2.id, "answer": "1A 2A", "note": "x" * 2001}).status_code == 400
        r = c.post("/api/decisions/accept_recommended", json={
            "ids": [q2.id], "picks": {q2.id: {"1": "A", "2": "A"}}, "notes": {q2.id: "phone me first"}}).json()
        assert r["answered"] and f"{decisions.ADDED}: phone me first" in q2.answer


def test_dismissing_a_card_passes_on_what_was_written_on_it(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.ask_back(q.id, NOTE)
        decisions.dismiss(org, q.id)
        assert kickoff.state(org, d) == "" and d.kickoff["answer"].startswith("In the boss's own words")
        assert NOTE in d.kickoff["answer"] and NOTE in _last(cos, "kickoff")
        assert any(NOTE in c["text"] and c.get("pinned") for c in brain.active(org))
        assert not [e for e in cos.inbox if e.get("kind") == "boss_note"], "said once, on the kickoff event"

        p = org.ask(ceo.id, "Which name: Lumen or Tally?", to_id="human")
        org.ask_back(p.id, "Neither, and keep names under six letters")
        org.ask_back(p.id, "")                       # a plain "Explain this" is not a note
        decisions.dismiss(org, p.id)
        ev = _last(ceo, "boss_note")
        assert "under six letters" in ev and "dismissed your question" in ev and org.EXPLAIN not in ev
        await org.stop()
    run(go())


def test_dismiss_sends_what_is_in_the_cards_text_box(tmp_path, monkeypatch):
    from workforce.server import create_app
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    with TestClient(create_app(cfg)) as c:
        org = next(iter(c.app.state.companies.orgs.values()))
        for a in org.agents.values():
            org.runtimes[a.id].pause()
        ceo = org.top_leaders()[0]
        q = org.ask(ceo.id, "Which name: Lumen or Tally?", to_id="human")
        assert c.post("/api/decisions/dismiss", json={"id": q.id, "note": "x" * 2001}).status_code == 400
        assert q.status == "open"
        assert c.post("/api/decisions/dismiss", json={"id": q.id, "note": "Neither: ask the kite club"}).status_code == 200
        assert q.status != "open" and "Neither: ask the kite club" in _last(ceo, "boss_note")


def _audited(org, action):
    lines = (org.meta / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    return [x for x in map(json.loads, lines) if x["action"] == action]


def test_a_note_on_a_workers_approval_goes_to_the_worker_and_is_never_lost(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["comms"]["enabled"] = False
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="junior", title="Engineer", specialty="", parent_id=ceo.id, by="human")
        for a in org.agents.values():
            org.runtimes[a.id].pause()
        assert org.comms_agent() is None
        ask = "Approve run_command: put the kite page online?\nA) Approve\nB) Deny"
        q = org.ask(w.id, ask, to_id="human", gated_tool="run_command")
        org.answer(q.id, by="human", answer="A", note="Only the test page, not the shop")
        assert q.answer == "A"
        assert any("Only the test page" in n and "your question" in n for n in org.runtimes[w.id].pending_notes)
        assert _audited(org, "boss_note")[-1]["detail"]["notes"] == ["Only the test page, not the shop"]

        q = org.ask(w.id, ask, to_id="human", gated_tool="run_command")      # the asker is gone: a leader hears it
        w.status = FIRED
        org.answer(q.id, by="human", answer="B", note="Ask me again on Monday")
        assert "Ask me again on Monday" in _last(ceo, "boss_note") and "'s question" in _last(ceo, "boss_note")

        q = org.ask(ceo.id, ask, to_id="human", gated_tool="run_command")    # nobody at all: it's still on record
        ceo.status = FIRED
        org.answer(q.id, by="human", answer="B", note="Nobody is here to read this")
        last = _audited(org, "boss_note")[-1]
        assert last["detail"] == {"asked_by": ceo.id, "told": "", "notes": ["Nobody is here to read this"]}
        await org.stop()
    run(go())


def test_two_long_notes_both_arrive_whole(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        q = org.ask(ceo.id, "Approve send_email: the reply to the candle order?\nA) Approve\nB) Deny", to_id="human",
                    gated_tool="send_email")
        one, two = LONG.replace("word", "term")[:1900] + " teapot", LONG[:1900] + " lantern"
        org.ask_back(q.id, one)
        org.answer(q.id, by="human", answer="A", note=two)
        ev = _last(ceo, "boss_note")
        assert one in ev and two in ev and ev.endswith("say so in your next report.")
        seen = prompts.briefing(org, ceo, [next(e for e in ceo.inbox if e.get("kind") == "boss_note")])      # what the leader reads
        assert one in seen and two in seen and "say so in your next report." in seen
        await org.stop()
    run(go())


def test_a_note_that_was_explained_before_the_answer_still_counts(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.ask_back(q.id, NOTE)                                    # a wish, not a question
        org.explain_question(q.id, by=cos.id, text="Noted: pick 4C for that.")
        org.ask_back(q.id, "What does 2A mean?")                    # a question, and it gets its answer
        org.explain_question(q.id, by=cos.id, text="2A is one level.")
        org.answer(q.id, by="human", answer="1B 2A 3A 4C")
        assert NOTE in d.kickoff["answer"] and "What does 2A mean" not in d.kickoff["answer"]
        assert any(NOTE in c["text"] and c.get("pinned") for c in brain.active(org))
        await org.stop()
    run(go())


# ------------------------------------------------------------------ a note in the box is read for what it is
def test_a_letter_the_question_does_not_have_stays_a_note_and_keeps_the_radio_picks(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)                          # question 3 has only A and B
        org.answer(q.id, by="human", answer="1B 2B 3A 4C", note="3C")
        got = d.kickoff["answer"]
        assert "Up to $50" in got and "Bold letters" in got and "Not answered" not in got and ": 3C" in got
        items = d.kickoff["items"]
        assert kickoff._by_item(items, "1B 2B 3C 4C") == {}
        await org.stop()
    run(go())


@pytest.mark.parametrize("note", ["1B 青で", "ok, для детей", "start everything", "ok but use the other ones"])
def test_words_in_another_script_or_a_wish_are_not_swallowed_as_an_answer(tmp_path, note):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.answer(q.id, by="human", answer="1B 2B 3A 4C", note=note)
        assert f": {note}" in d.kickoff["answer"] and "Bold letters" in d.kickoff["answer"]
        await org.stop()
    run(go())


def test_a_long_note_gets_the_room_the_short_ones_leave(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.add_boss_note(q.id, "Please keep the shipping boxes small and plain. " * 2)
        org.add_boss_note(q.id, "Please keep the candle labels simple and clear. " * 2)
        org.answer(q.id, by="human", answer="1B 2A 3A 4C", note=LONG)
        assert "lantern" in d.kickoff["answer"] and "word000" in d.kickoff["answer"] and "(all of it" not in d.kickoff["answer"]
        await org.stop()

        org, _, cos = await _org(tmp_path / "two")             # really too much for the room: said so, and where all of it is
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.add_boss_note(q.id, "alpha " * 250)
        org.answer(q.id, by="human", answer="1B 2A 3A 4C", note="beta " * 250)
        assert d.kickoff["answer"].count(f"docs/boss-decisions/{q.id}.md") == 2
        pinned = [c["text"] for c in brain.active(org) if c.get("pinned")]
        assert any(x.endswith(f"docs/boss-decisions/{q.id}.md)") for x in pinned) and not any("in the brief)" in x for x in pinned)
        await org.stop()
    run(go())


def test_codes_or_your_picks_left_in_the_box_of_a_dismissed_card_are_the_answer(tmp_path):
    async def go():
        for n, said in enumerate(("1B 2B", "go with your picks")):
            org, _, cos = await _org(tmp_path / str(n))
            d = org.directive(SHORT)
            q = kickoff.ask(org, cos.id, QS)
            decisions.dismiss(org, q.id, "", said)
            assert q.status == "answered" and "own words" not in d.kickoff["answer"]
            assert ("Up to $50" in d.kickoff["answer"]) == (n == 0) and not [c for c in brain.active(org) if c.get("pinned")]
            await org.stop()
        org, _, cos = await _org(tmp_path / "words")             # anything else typed there is still kept
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        decisions.dismiss(org, q.id, "", "Make it for kids")
        assert q.status == "cancelled" and ": Make it for kids" in d.kickoff["answer"]
        await org.stop()
    run(go())


def test_the_kickoff_answer_reaches_the_chief_of_staff_s_briefing_with_its_instructions(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        six = [{"topic": it["topic"], "question": it["question"] + " Think about it for a while", "options":
                [o + " and then some more words to make this one long" for o in it["options"][:2]]} for it in QS]
        six += [{"topic": "contact", "question": "When should we ask you? " + "Tell us. " * 8, "options": ["Only about money, " * 4, "At every step"]},
                {"topic": "size", "question": "How big should it be? " + "Tell us. " * 8, "options": ["Small " * 10, "Large " * 10]}]
        q = kickoff.ask(org, cos.id, six)
        org.answer(q.id, by="human", answer="1B 2A 3A 4C 5A 6A", note=LONG)
        event = [e for e in cos.inbox if e.get("kind") == "kickoff"][-1]
        assert len(event["text"]) > 3000
        text = prompts.comms_briefing(org, cos, [event])
        for need in ("their words win", "Don't ask about any of this again", f"origin_directive_id={d.id}", "lantern"):
            assert need in text
        await org.stop()
    run(go())


def test_the_end_of_a_long_first_request_reaches_everyone_who_writes_from_it(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        text = "We make phone games and want a word puzzle with daily hints. " * 13 + "Never use red."
        assert len(text) > 800
        d = org.directive(text)
        q = kickoff.ask(org, cos.id, QS)
        org.answer(q.id, by="human", answer="1B 2A 3A 4C")
        event = [e for e in cos.inbox if e.get("kind") == "kickoff"][-1]
        assert "Never use red." in prompts.comms_briefing(org, cos, [event])
        await _call(org, cos, "forward_directive", {"brief": "Objective: the game."})
        b = next(x for x in org.directives.values() if x.origin_id == d.id)
        assert "Never use red." in b.text and "Never use red." in prompts.briefing(org, ceo, [])
        assert kickoff.with_answers(org, d, f"Objective. {text}").count("Never use red.") == 1, "not said twice"
        await org.stop()

        org, ceo, cos = await _org(tmp_path / "plain", kickoff_next=False)       # a long request with no questions
        d = org.directive(text)
        assert "Never use red." in prompts.comms_briefing(org, cos, [])
        await org.stop()
    run(go())


def test_what_is_said_in_a_chat_before_the_questions_reaches_the_leader_and_is_not_added_twice(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        kickoff.said_in_chat(org, d, "Keep it for children under ten")
        assert "Keep it for children under ten" in _last(cos, "kickoff") and "Take it as said" in _last(cos, "kickoff")
        q = kickoff.ask(org, cos.id, QS)
        kickoff.said_in_chat(org, d, "Check in with me every day")
        kickoff.said_in_chat(org, d, "Check in with me every day")
        assert [m["text"] for m in q.thread if m.get("note")] == ["Check in with me every day"]
        org.ask_back(q.id, "Why this question?")
        org.explain_question(q.id, by=cos.id, text="So we start right.")
        assert "Check in with me every day" in decisions.boss_notes(org, q), "a note stays one, whatever it says"
        kickoff.said_in_chat(org, d, "Can we keep it under $50?")
        org.explain_question(q.id, by=cos.id, text="Yes.")
        assert "Can we keep it under $50?" in decisions.boss_notes(org, q)
        await org.stop()
    run(go())


def test_a_plans_words_go_to_whoever_wrote_the_plan(tmp_path):
    from workforce import plans

    async def go():
        org, ceo, cos = await _org(tmp_path, kickoff_next=False)
        d = org.directive("Open a candle shop with a gift box and a monthly scent. " * 12, to_id=ceo.id)
        plans.submit(org, ceo.id, d.id, steps=STEPS)
        d.plan["by"] = cos.id
        n = len(ceo.inbox)
        plans.said_in_chat(org, d, "Make it three scents")
        assert "three scents" in _last(cos, "plan") and len(ceo.inbox) == n
        await org.stop()
    run(go())


def test_a_long_brief_is_read_whole_until_work_goes_out(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        ceo = org.hire(kind="leader", tier=None, title="CEO", specialty="", parent_id=None, by="human")
        org.hire(kind="worker", tier=None, title="Maker", specialty="", parent_id=ceo.id, by="human")
        d = Directive("dr_long", "Kites. " * 500 + "Never use red.", ceo.id)
        org.directives[d.id] = d
        assert "Never use red." in prompts.briefing(org, ceo, [])
        org.tasks["tk_1"] = Task("tk_1", "Cut the paper", "x", assigned_by=ceo.id, directive_id=d.id)
        assert "Never use red." not in prompts.briefing(org, ceo, []), "shorter once the plan is under way"
    run(go())
