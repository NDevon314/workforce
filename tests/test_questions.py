"""Agents withdraw their own stale questions: by tool, or by replacing them with a newer question."""
import asyncio

import pytest

from conftest import make_cfg, run

from workforce import prompts
from workforce.org import Org, OrgError
from workforce.tools import ToolError


async def _org(tmp_path):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False)
    return org, org.top_leaders()[0], org.comms_agent()


async def _call(org, agent, tool, args):
    rt = org.runtimes[agent.id]
    return await rt.tools[tool].handler(rt, args)


def test_chief_of_staff_replaces_and_withdraws_questions_to_the_boss(tmp_path):
    async def go():
        org, ceo, zoe = await _org(tmp_path)
        r1 = await _call(org, zoe, "report_to_boss", {"message": "Name pick: a, b or c?", "needs_reply": True})
        q1 = r1.split("(")[1].split(")")[0]
        crash = await _call(org, zoe, "report_to_boss", {"message": "ComfyUI crashed. Restart it?", "needs_reply": True})
        q_crash = crash.split("(")[1].split(")")[0]
        assert "Your open questions" in prompts.comms_briefing(org, zoe, [])
        assert "Keep at most ONE open question per topic" in prompts.comms_briefing(org, zoe, [])
        assert prompts.NOT_IN_CASE in prompts.comms_briefing(org, zoe, [])
        r2 = await _call(org, zoe, "report_to_boss", {"message": "Name pick needed: d or e?", "needs_reply": True,
                                                       "replaces": [q1]})
        q2 = r2.split("(")[1].split(")")[0]
        assert f"Withdrew {q1}" in r2
        assert org.questions[q1].status == "cancelled" and org.questions[q1].withdraw_reason == f"replaced by {q2}"
        out = await _call(org, zoe, "withdraw_question", {"question_ids": [q_crash], "reason": "ComfyUI is back up"})
        assert out == f"Withdrew {q_crash}."
        open_to_boss = [q.id for q in org.questions.values() if q.status == "open" and q.to_id == "human"]
        assert open_to_boss == [q2], "only the live question is left for the boss"
        lines = [f.text for f in org.feed if f.kind == "withdrawn"]
        assert len(lines) == 2 and "Reason: ComfyUI is back up" in lines[1] and "ComfyUI crashed" in lines[1]
        with pytest.raises(ToolError, match="already cancelled"):
            await _call(org, zoe, "withdraw_question", {"question_ids": q_crash, "reason": "again"})
        with pytest.raises(OrgError, match="cancelled"):
            org.answer(q1, by="human", answer="b")
        await org.stop()
    run(go())


def test_leader_question_to_its_boss_is_withdrawn_from_the_inbox(tmp_path):
    async def go():
        org, ceo, zoe = await _org(tmp_path)
        lead = org.hire(kind="leader", tier="manager", title="Head of Art", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[ceo.id].pause()              # keep the CEO from taking its turn during the test
        r = await _call(org, lead, "ask_boss", {"question": "Matte or gloss?"})
        q = r.split("(")[1].split(")")[0]
        assert any(ev.get("ref") == q for ev in ceo.inbox)
        assert "Your open questions" in prompts.briefing(org, lead, []) and q in prompts.briefing(org, lead, [])
        with pytest.raises(ToolError, match="isn't your question"):
            await _call(org, zoe, "withdraw_question", {"question_ids": [q], "reason": "not mine"})
        await _call(org, lead, "withdraw_question", {"question_ids": [q], "reason": "decided: matte"})
        assert not any(ev.get("ref") == q for ev in ceo.inbox), "an unread question just disappears"
        assert "Your open questions" not in prompts.briefing(org, lead, [])
        r = await _call(org, lead, "ask_boss", {"question": "Print run size?"})
        q2 = r.split("(")[1].split(")")[0]
        ceo.inbox.clear()                         # the CEO already read it
        await _call(org, lead, "ask_boss", {"question": "Print run: 500 or 1000?", "replaces": q2})
        assert any(ev.get("kind") == "withdrawn" and ev.get("ref") == q2 for ev in ceo.inbox)
        await org.stop()
    run(go())


def test_withdrawing_unblocks_a_waiting_worker(tmp_path):
    async def go():
        org, ceo, zoe = await _org(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[ceo.id].pause()
        waiting = asyncio.ensure_future(org.runtimes[w.id].ask_and_wait("Which font?"))
        await asyncio.sleep(0.05)
        q = org.open_questions_from(w.id)[0]
        org.withdraw_question(q.id, by="system", reason="the brief now names the font")
        text = await asyncio.wait_for(waiting, 2)
        assert "withdrawn" in text and "the brief now names the font" in text
        await org.stop()
    run(go())


def test_questions_to_the_boss_are_short_and_plain(tmp_path):
    async def go():
        org, ceo, zoe = await _org(tmp_path)
        for system in (prompts.comms_system(org, zoe), prompts.leader_system(org, ceo)):
            assert "First line: the decision you need or the news" in system and "A) " in system
            assert "stands alone" in system and "No internal labels" in system and "Decide technical trouble and small details yourself" in system
        long = "Update: " + "lots of background and context " * 45 + "\nA) one\nB) two"
        with pytest.raises(ToolError, match="Rewrite it in about 120 words"):
            await _call(org, zoe, "report_to_boss", {"message": long, "needs_reply": True})
        assert not org.open_questions_from(zoe.id), "nothing was sent"
        plain = "Should our posters be matte or glossy? " + "The printer waits until you choose between them. " * 22
        await _call(org, zoe, "report_to_boss", {"message": plain, "needs_reply": True})    # room to explain (~200 words)
        r = await _call(org, zoe, "report_to_boss", {"message": long.split("\nA)")[0]})   # a report may be long
        assert r == "Reported to the boss."
        await org.stop()
    run(go())


def test_leaders_see_what_the_boss_already_decided(tmp_path):
    async def go():
        org, ceo, zoe = await _org(tmp_path)
        assert "already decided" not in prompts.briefing(org, ceo, [])
        r = await _call(org, zoe, "report_to_boss", {"message": "Excavator: arms or no arms?\nA) none B) one", "needs_reply": True})
        q = r.split("(")[1].split(")")[0]
        org.answer(q, by="human", answer="One boom arm, no hands.")
        withdrawn = await _call(org, zoe, "report_to_boss", {"message": "Brand name?", "needs_reply": True})
        await _call(org, zoe, "withdraw_question", {"question_ids": [withdrawn.split("(")[1].split(")")[0]],
                                                     "reason": "later"})
        for text in (prompts.briefing(org, ceo, []), prompts.comms_briefing(org, zoe, [])):
            assert "What the boss has already decided" in text
            assert "Excavator: arms or no arms?" in text and "One boom arm, no hands." in text
            assert "A) none" not in text            # only the question's first line
            assert "Brand name?" not in text.split("already decided")[1].split("##")[0]   # unanswered ones aren't decisions
        await org.stop()
    run(go())


LONG = ("29 open site decisions. Reply with codes.\n"
        + "\n".join(f"{i}) Choice number {i} for the site: A) the first option (recommended) B) the second option" for i in range(1, 29))
        + "\n29) Type in: legal name, contact email")


def test_chief_of_staff_hands_a_long_question_to_the_boss_word_for_word(tmp_path):
    async def go():
        org, ceo, zoe = await _org(tmp_path)
        org.runtimes[zoe.id].pause()
        org.runtimes[ceo.id].pause()
        assert "pass_question_to_boss" not in org.runtimes[ceo.id].tools
        q = org.ask(ceo.id, LONG)
        assert q.to_id == zoe.id
        text = prompts.comms_briefing(org, zoe, [])
        assert "the boss has NOT seen these" in text and q.id in text
        with pytest.raises(ToolError, match="Rewrite it"):      # their own words are capped: that's why it got stuck
            await _call(org, zoe, "report_to_boss", {"message": LONG, "needs_reply": True})
        await _call(org, zoe, "pass_question_to_boss", {"question_id": q.id})
        assert q.to_id == "human" and q.text == LONG and q.from_id == ceo.id
        assert not any(ev.get("ref") == q.id for ev in zoe.inbox)
        assert any(f.kind == "question" and f.question_id == q.id for f in org.feed)
        with pytest.raises(ToolError, match="already has"):
            await _call(org, zoe, "pass_question_to_boss", {"question_id": q.id})
        with pytest.raises(OrgError, match="wasn't asked to you"):
            org.answer(q.id, by=zoe.id, answer="1A")
        org.answer(q.id, by="human", answer="1B")
        assert any(ev.get("ref") == q.id and ev["kind"] == "answer" for ev in ceo.inbox), "straight to the asker"
        await org.stop()
    run(go())


async def _quiet(tmp_path):
    org, ceo, zoe = await _org(tmp_path)
    org.runtimes[zoe.id].pause()
    org.runtimes[ceo.id].pause()
    return org, ceo, zoe


def _reminders(a):
    return [ev["text"] for ev in a.inbox if ev["kind"] == "reminder"]


def test_question_left_with_the_chief_of_staff_is_reminded_then_passed_on(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        lead = org.hire(kind="leader", tier="manager", title="Head of Art", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[lead.id].pause()
        inner = org.ask(lead.id, "Matte or gloss?")             # to the CEO: the CEO's to answer, never passed on
        q = org.ask(ceo.id, "Which currency should the shop use?")
        org.pass_overdue(q.ts + 1700)
        assert not _reminders(zoe), "not before 30 minutes"
        org.cfg["limits"]["question_pass_s"] = 0
        org.pass_overdue(q.ts + 9000)
        assert not _reminders(zoe), "0 turns it off"
        org.cfg["limits"]["question_pass_s"] = 1800
        for s in (1900, 1902, 3600):
            org.pass_overdue(q.ts + s)
        assert len(_reminders(zoe)) == 1 and q.id in _reminders(zoe)[0] and inner.id not in _reminders(zoe)[0]
        assert q.to_id == zoe.id
        for s in (3800, 3802):
            org.pass_overdue(q.ts + s)
        assert q.to_id == "human" and inner.to_id == ceo.id
        assert sum(f.kind == "question" and f.question_id == q.id for f in org.feed) == 1
        assert sum(ev["kind"] == "passed_on" for ev in zoe.inbox) == 1
        await org.stop()
    run(go())


def test_old_questions_get_one_reminder_after_a_restart_not_a_burst_of_cards(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        qs = [org.ask(ceo.id, f"Old thing number {i}?") for i in range(5)]
        now = qs[0].ts + 3 * 86400
        org.pass_overdue(now)
        org.pass_overdue(now + 2)
        assert len(_reminders(zoe)) == 1 and all(q.id in _reminders(zoe)[0] and q.to_id == zoe.id for q in qs)
        await org.stop()
    run(go())


def test_the_wait_starts_over_while_the_boss_has_the_chief_of_staffs_own_question(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        summer = org.ask(ceo.id, "Approve the summer poster design for printing?")
        winter = org.ask(ceo.id, "Approve the winter poster design for printing?")
        mine = org.ask(zoe.id, f"Approve the winter poster design for printing? ({winter.id})", to_id="human")
        part = org.ask(zoe.id, "Decisions 2/2. Paper: A) matte B) gloss", to_id="human")     # a second part
        part.about = [winter.id]
        t = winter.ts
        org.pass_overdue(t + 1900)
        org.pass_overdue(t + 3800)
        assert summer.to_id == "human", "a similar question about something else doesn't hold it back"
        org.answer(mine.id, by="human", answer="Yes")
        org.pass_overdue(t + 9000)
        assert winter.id not in "".join(_reminders(zoe)), "the boss still has the other part"
        org.answer(part.id, by="human", answer="A")
        org.pass_overdue(t + 9002)
        assert winter.to_id == zoe.id and winter.id not in "".join(_reminders(zoe)), "time to relay the answer"
        org.pass_overdue(t + 10900)
        assert winter.id in _reminders(zoe)[-1] and winter.to_id == zoe.id
        org.answer(winter.id, by=zoe.id, answer="Yes, matte")                                # the relay still works
        assert any(ev.get("ref") == winter.id and "matte" in ev["text"] for ev in ceo.inbox)
        await org.stop()
    run(go())


def test_a_question_the_boss_dismissed_never_comes_back(tmp_path):
    from workforce import decisions

    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        q = org.ask(ceo.id, "Buy the domain?")
        mine = org.ask(zoe.id, f"CEO asks ({q.id}): buy the domain?", to_id="human")
        decisions.dismiss(org, mine.id, "not now")
        for s in (2, 1900, 3800, 9000):
            org.pass_overdue(q.ts + s)
        assert q.to_id == zoe.id and q.status == "cancelled"
        assert any(ev.get("ref") == q.id and "Use your judgment" in ev["text"] for ev in ceo.inbox)
        assert not any(f.kind == "question" and f.question_id == q.id for f in org.feed)
        await org.stop()
    run(go())


# ------------------------------------------------------------------ linked by about_question, and asking back
def _asked(r):
    return r.split("(")[1].split(")")[0]


def test_a_question_is_linked_by_about_question_not_by_an_id_in_its_text(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        q = org.ask(ceo.id, "Stream 1: go?")
        with pytest.raises(ToolError, match="No question q_nope"):
            await _call(org, zoe, "report_to_boss", {"message": "Start the posters?", "needs_reply": True, "about_question": "q_nope"})
        mine = org.questions[_asked(await _call(org, zoe, "report_to_boss", {
            "message": "Should we start on the posters?", "needs_reply": True, "about_question": q.id}))]
        assert mine.about == [q.id] and q.id not in mine.text
        assert f"about {q.id}" in prompts.comms_briefing(org, zoe, [])
        org.pass_overdue(q.ts + 1900)
        org.pass_overdue(q.ts + 3800)
        assert q.to_id == zoe.id and not _reminders(zoe), "the boss has it, in other words"
        new = org.questions[_asked(await _call(org, zoe, "report_to_boss", {
            "message": "Shall the poster work begin?", "needs_reply": True, "replaces": [mine.id]}))]
        assert mine.status == "cancelled" and new.about == [q.id], "a rewrite is still about the same question"
        org.answer(new.id, by="human", answer="Yes")
        told = next(ev["text"] for ev in zoe.inbox if ev.get("ref") == new.id and ev["kind"] == "answer")
        assert f"about {q.id}" in told and "answer_question" in told, "or nobody would pass the answer on"
        org.answer(q.id, by=zoe.id, answer="Yes")
        assert any(ev.get("ref") == q.id and ev["kind"] == "answer" for ev in ceo.inbox)
        await _call(org, zoe, "report_to_boss", {"message": "Posters are under way.", "about_question": ["q_nope"]})   # a report
        await org.stop()
    run(go())


def test_a_passed_on_card_goes_when_the_asker_takes_the_question_back(tmp_path):
    """The boss would otherwise see the same choice twice: the asker's new card, and the Chief of Staff's about the old one."""
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        q, other = org.ask(ceo.id, "Red or blue kites?"), org.ask(ceo.id, "Long or short tails?")
        card = org.ask(zoe.id, "Which colour?", to_id="human", about=[q.id])
        both = org.ask(zoe.id, "Colour and tails?", to_id="human", about=[q.id, other.id])
        talk = org.ask(zoe.id, "Colour, again?", to_id="human", about=[q.id])
        org.ask_back(talk.id, "What do they cost?")
        assert talk.thread
        org.withdraw_question(q.id, by=ceo.id, reason="asked in a check-in")
        assert card.status == "cancelled" and "asked in a check-in" in card.withdraw_reason
        assert any(ev.get("ref") == card.id and "off their list" in ev["text"] for ev in zoe.inbox)
        assert both.status == "open" and talk.status == "open", "it covers more, or the boss is talking about it"
        org.withdraw_question(other.id, by=ceo.id, reason="settled")
        assert both.status == "cancelled"
        await org.stop()
    run(go())


def test_a_passed_on_card_that_asks_more_stays(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        q = org.ask(ceo.id, "Red or blue kites?")

        async def card(message, **more):
            return org.questions[_asked(await _call(org, zoe, "report_to_boss", {"message": message, "needs_reply": True, **more}))]
        colour = await card("Which colour should the kites be?", about_question=q.id)
        budget = await card("May we spend $20 on printing?")
        joined = await card("Which colour, and may we spend $20 on printing?", replaces=[colour.id, budget.id])
        again = await card("The colour, and $20 for printing: what do you say?", replaces=[joined.id])
        listed = org.ask(zoe.id, "1. Which colour?\nA) Red\nB) Blue\n\n2. Print it?\nA) Yes\nB) No", to_id="human", about=[q.id])
        assert again.about == [q.id] and joined.status == "cancelled"
        org.withdraw_question(q.id, by=ceo.id, reason="settled")
        assert again.status == "open" and listed.status == "open", "the printing money is still to be decided"
        await org.stop()
    run(go())


SITE = "Delivery for in-between lengths?\nA) Round up (recommended)\nB) Quote each one"


def test_the_boss_asks_back_and_the_question_stays_open(tmp_path):
    from workforce import decisions

    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        q = org.ask(ceo.id, SITE, to_id="human")
        before = (decisions.inbox([org])["questions"][0], q.to_dict())
        with pytest.raises(ToolError, match="hasn't asked anything"):
            await _call(org, ceo, "explain_question", {"question_id": q.id, "explanation": "Well..."})
        org.ask_back(q.id)
        org.ask_back(q.id, "  ")                                # again before they answered: a reminder, not a second message
        assert q.status == "open" and [(m["by"], m["text"]) for m in q.thread] == [("human", Org.EXPLAIN)]
        evs = [ev for ev in ceo.inbox if ev["kind"] == "ask_back"]
        assert len(evs) == 1 and evs[0]["ref"] == q.id and "don't ask it again" in evs[0]["text"] and SITE in evs[0]["text"]
        assert not any(ev["kind"] == "ask_back" for ev in zoe.inbox)
        ceo.inbox.clear()
        org.ask_back(q.id, "wdym A) lengths?\nB) which ones?")    # text with options of its own
        text = prompts.briefing(org, ceo, [])
        assert "waiting for you to explain" in text and "wdym A) lengths?" in text and Org.EXPLAIN in text
        assert "waiting for you to explain" not in prompts.comms_briefing(org, zoe, [])

        cards = sum(f.kind == "question" for f in org.feed)
        await _call(org, ceo, "explain_question", {"question_id": q.id, "explanation":
                    "A customer picks 1h20.\nA) Charge for 1h30 (recommended)\nB) Ask us\nC) Refuse (recommended)"})
        assert q.status == "open" and q.asked_back() == [] and q.thread[-1]["by"] == ceo.id
        assert "waiting for you to explain" not in prompts.briefing(org, ceo, [])
        assert not any(ev["kind"] == "ask_back" for ev in ceo.inbox)
        line = org.feed[-1]
        assert line.kind == "report" and line.question_id == q.id and "A customer picks 1h20" in line.text
        assert sum(f.kind == "question" for f in org.feed) == cards, "no second card"

        # What's said on the thread is never read as the question's options.
        e = decisions.inbox([org])["questions"][0]
        same = ("text", "kind", "options", "items", "multi", "ambiguous", "recommended", "recommended_answer", "ready")
        assert {k: e[k] for k in same} == {k: before[0][k] for k in same}
        assert q.to_dict()["choices"] == before[1]["choices"]
        assert [m["who"] for m in e["thread"]] == ["", "", ceo.name]
        r = decisions.accept_recommended([org], [q.id])
        assert r["answered"][0]["answer"] == q.answer == "A: Round up (recommended)"
        assert any(ev.get("ref") == q.id and ev["kind"] == "answer" for ev in ceo.inbox)
        with pytest.raises(OrgError, match="already answered"):
            org.ask_back(q.id)
        with pytest.raises(ToolError, match="isn't a question of yours"):      # after the answer only the asker replies
            await _call(org, zoe, "explain_question", {"question_id": q.id, "explanation": "late"})
        await org.stop()
    run(go())


def test_asking_back_about_several_decisions_keeps_the_form_and_the_saved_answer(tmp_path):
    from workforce import decisions

    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        q = org.ask(zoe.id, "Two choices for the shop\n1) Currency: A) USD (recommended) B) CAD\n2) Paper: A) Matte B) Gloss (recommended)",
                    to_id="human")
        org.ask_back(q.id, "3) Seats: A) what are topaz seats?")
        org.explain_question(q.id, by=zoe.id, text="1) Currency: A) EUR B) GBP")
        e = decisions.inbox([org])["questions"][0]
        assert [it["n"] for it in e["items"]] == [1, 2] and e["recommended"] == ["1A", "2B"]
        org.answer(q.id, by="human", answer="1A 2B")
        assert q.answer == "1A Currency: USD\n2B Paper: Gloss"
        assert "topaz" not in (org.root / "docs" / "boss-decisions" / f"{q.id}.md").read_text(encoding="utf-8")
        await org.stop()
    run(go())


def test_the_chief_of_staff_explains_for_workers_and_the_system(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=ceo.id, by="human")
        lead = org.hire(kind="leader", tier="manager", title="Head of Art", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[lead.id].pause()
        blocked = org.ask(w.id, "Send the email?\nA) Yes\nB) No", to_id="human", blocking=True)
        from workforce.models import Question
        system = org.questions["q_5751e1"] = Question("q_5751e1", "system", "human", "Budget reached.\nA) Raise it\nB) Keep paused")
        for q in (blocked, system):
            org.ask_back(q.id, "why?")
            assert any(ev["kind"] == "ask_back" and ev["ref"] == q.id and q.text in ev["text"] for ev in zoe.inbox)
            assert q.id in prompts.comms_briefing(org, zoe, []).split("waiting for you to explain")[1].split("##")[0]
        assert blocked.status == "open" and not blocked.future.done() and not org.runtimes[w.id].pending_notes
        assert "explain_question" not in org.runtimes[w.id].tools
        with pytest.raises(ToolError, match="isn't your question"):
            await _call(org, lead, "explain_question", {"question_id": blocked.id, "explanation": "I know this one"})
        await _call(org, zoe, "explain_question", {"question_id": blocked.id, "explanation": "The customer waits for it."})
        assert not blocked.future.done() and blocked.thread[-1]["by"] == zoe.id
        org.answer(blocked.id, by="human", answer="A")
        assert blocked.future.result() == "A"

        inner = org.ask(lead.id, "Matte or gloss?")                # to the CEO: not the boss's question
        with pytest.raises(OrgError, match="not the boss"):
            org.ask_back(inner.id)
        mine = org.ask(ceo.id, "Buy the domain?", to_id="human")   # the asker is a leader, but the Chief of Staff may help
        org.ask_back(mine.id)
        org.explain_question(mine.id, by=zoe.id, text="It's our web address.")
        assert not any(ev["kind"] == "ask_back" for ev in ceo.inbox), "already explained"
        org.fire(zoe.id, by="human", reason="test", replace=False)
        with pytest.raises(OrgError, match="nobody to explain"):
            org.ask_back(system.id, "and now?")
        assert len(system.thread) == 1 and system.status == "open"
        await org.stop()
    run(go())


def test_a_rewrite_after_asking_back_and_the_limits_on_the_thread(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        q = org.ask(zoe.id, "p27 QC 3.9%?", to_id="human")
        for i in range(Org.THREAD_MAX + 5):
            org.ask_back(q.id, f"{i} " + "x" * 5000)
        assert len(q.thread) == Org.THREAD_MAX and all(len(m["text"]) <= Org.ASK_MAX for m in q.thread)
        org.explain_question(q.id, by=zoe.id, text="y" * 9000)
        assert len(q.thread) == Org.THREAD_MAX and len(q.thread[-1]["text"]) == Org.EXPLAIN_MAX
        org.ask_back(q.id, "still no")
        await _call(org, zoe, "report_to_boss", {"message": "Is page 27 sharp enough to print?", "needs_reply": True, "replaces": [q.id]})
        assert q.status == "cancelled" and "waiting for you to explain" not in prompts.comms_briefing(org, zoe, [])
        assert not any(ev["kind"] == "ask_back" for ev in zoe.inbox)
        await org.stop()
    run(go())


def test_threads_and_links_are_saved_and_older_state_still_loads(tmp_path):
    import json

    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        a = org.ask(ceo.id, "Which paper?")
        b = org.ask(zoe.id, "Which paper?", to_id="human", about=[a.id])
        org.ask_back(b.id, "for what?")
        org.save_state()
        await org.stop()
        path = org.meta / "state.json"
        back = Org(make_cfg(tmp_path))
        assert back.load_state()
        assert back.questions[b.id].about == [a.id] and back.questions[b.id].asked_back() == ["for what?"]
        data = json.loads(path.read_text(encoding="utf-8"))
        for d in data["questions"]:
            del d["about"], d["thread"]             # saved by the version before this one
        path.write_text(json.dumps(data), encoding="utf-8")
        old = Org(make_cfg(tmp_path))
        assert old.load_state()
        assert old.questions[b.id].about == [] and old.questions[b.id].thread == []
        assert old.ask_back(b.id).status == "open"
    run(go())


def test_ask_back_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from workforce.server import create_app
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    with TestClient(create_app(cfg)) as c:
        org = c.app.state.companies.orgs[c.get("/api/companies").json()["current"]]
        for a in org.agents.values():
            org.runtimes[a.id].pause()
        q = org.ask(org.comms_agent().id, "Mug colour?\nA) Blue (recommended)\nB) Red", to_id="human")
        body = {"id": q.id, "text": "<b>wdym</b>"}
        assert c.post("/api/decisions/ask_back", json=body, headers={"Origin": "https://evil.example"}).status_code == 403
        assert not q.thread
        r = c.post("/api/decisions/ask_back", json=body)
        assert r.json() == {"ok": True, "business_id": org.company_id, "asked": org.comms_agent().name, "paused": True}
        e = c.get("/api/decisions").json()["questions"][0]
        assert e["thread"][0]["text"] == "<b>wdym</b>" and e["ready"] and q.status == "open"
        assert c.post("/api/decisions/ask_back", json={"id": q.id, "business": "other"}).status_code == 404
        org.answer(q.id, by="human", answer="A")
        assert c.post("/api/decisions/ask_back", json={"id": q.id}).status_code == 400


def test_only_a_linked_question_holds_back_or_drops_a_leaders_question(tmp_path):
    from workforce import decisions

    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        q = org.ask(ceo.id, "Buy the summer poster domain now?")
        linked = org.ask(zoe.id, f"Buy the domain? ({q.id})", to_id="human")
        other = org.ask(zoe.id, "Do you want a weekly summary email?", to_id="human")             # same minute, not linked
        alike = org.ask(zoe.id, "Buy the winter poster domain now?", to_id="human")              # similar words
        left = org.ask(zoe.id, "Brain gap: what do you sell?", to_id="human")                    # stays open
        decisions.dismiss(org, other.id)
        decisions.dismiss(org, alike.id)
        org.withdraw_question(linked.id, by=zoe.id, reason="rewording it")
        for s in (2, 1900, 3800):
            org.pass_overdue(q.ts + s)
        assert q.status == "open" and q.to_id == "human" and left.status == "open"
        await org.stop()
    run(go())


def test_a_leader_waiting_on_an_approval_is_explained_by_the_chief_of_staff(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        q = org.ask(ceo.id, "Hire a designer?\nA) Approve\nB) Deny", to_id="human", gated_tool="hire")
        org.ask_back(q.id)
        assert any(ev["kind"] == "ask_back" for ev in zoe.inbox) and not any(ev["kind"] == "ask_back" for ev in ceo.inbox)
        await org.stop()
    run(go())


def test_a_report_with_options_is_sent_back_to_be_asked_as_a_question(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        text = "Book 1 is ready to list.\nOpen the Etsy shop?\nA) Open it (recommended): $0.20 a listing\nB) Wait"
        with pytest.raises(ToolError, match="needs_reply=true"):
            await _call(org, ceo, "report_to_boss", {"message": text})
        assert "Asked the boss" in await _call(org, ceo, "report_to_boss", {"message": text, "needs_reply": True})
        plain = "Book 1 is ready. Done today:\n1) the cover\n2) the listing\nOption A from last week is live."
        for news in (plain, "Done:\nA. Cover art (art/cover.png)\nB. Interior pages\nC. Listing text", "Test results:\nA: 12 sales\nB: 31 sales",
                     "1) Currency: A) USD\n2) Paper: B) Gloss\nBoth are in."):
            assert "Reported" in await _call(org, ceo, "report_to_boss", {"message": news}), news
        await org.stop()
    run(go())


def test_a_managers_internal_report_goes_to_their_own_boss(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        lead = org.hire(kind="leader", tier="manager", title="Head of Web", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[lead.id].pause()
        say = lambda text, **kw: _call(org, lead, "report_to_boss", {"message": text, **kw})     # noqa: E731
        feed = lambda: [f.text for f in org.feed if f.from_id == lead.id and f.kind in ("report", "question")]     # noqa: E731
        theirs = org.directive("Run the business.", to_id=ceo.id)
        assert await say("Lines 111-115 changed.") == f"Reported to {ceo.name}." and not feed()
        assert any(ev["kind"] == "report" and "Lines 111-115" in ev["text"] for ev in ceo.inbox)
        await say("Done.", directive_id=theirs.id, close_directive=True)
        assert theirs.status == "open" and not feed(), "naming the CEO's directive doesn't reach the boss or close it"
        # A question still goes to the human boss, and so does its rewrite.
        r = await say("Wheels or tracks?\nA) Wheels (recommended)\nB) Tracks", needs_reply=True)
        q = org.open_questions_from(lead.id)[0]
        assert r == f"Asked the boss ({q.id})." and q.to_id == "human"
        await say("Should the toy have wheels?\nA) Yes (recommended)\nB) No", needs_reply=True, replaces=[q.id])
        assert [x.to_id for x in org.open_questions_from(lead.id)] == ["human"]
        assert await _call(org, ceo, "report_to_boss", {"message": "All good."}) == "Reported to the boss."
        await org.stop()
    run(go())


def test_a_manager_the_boss_is_dealing_with_reports_to_the_boss(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)

        def manager(title):
            m = org.hire(kind="leader", tier="manager", title=title, specialty="", parent_id=ceo.id, by="human")
            org.runtimes[m.id].pause()
            return m
        wrote, answered, asked, busy, tasked = (manager(f"Head of {x}") for x in ("Web", "Art", "Print", "Sales", "Ads"))
        for m in (wrote, answered, asked, busy, tasked):
            assert org.report_line(m.id) is ceo
        org.message("human", wrote.id, "How is the site going?")
        org.answer(org.ask(answered.id, "Red?\nA) Yes\nB) No", to_id="human").id, by="human", answer="A, tell me when it's in")
        org.ask_back(org.ask(asked.id, "Gloss?\nA) Yes\nB) No", to_id="human").id)
        org.directive("Fix the header.", to_id=busy.id)
        org.directive("Fix the footer.", to_id=busy.id)                 # two, so neither is "the" directive
        org.assign(by="human", assignee_id=tasked.id, title="Pick a domain", instructions="Find a free one.")
        for m in (wrote, answered, asked, busy, tasked):
            assert org.report_line(m.id) is None, m.title
        assert org.agents[wrote.id].to_dict()["boss_wrote_ts"] > 0, "saved, so a restart doesn't forget it"
        _, repl = org.fire(wrote.id, by="human", reason="test", replace=True)
        assert org.report_line(repl.id) is None, "the replacement answers the boss too"
        await org.stop()
    run(go())


def test_a_correction_after_the_boss_s_job_is_done_still_reaches_the_boss(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        ink, ads, web = (org.hire(kind="leader", tier="manager", title=f"Head of {x}", specialty="", parent_id=ceo.id, by="human")
                         for x in ("Ink", "Ads", "Web"))
        for m in (ink, ads, web):
            org.runtimes[m.id].pause()
        d = org.directive("Fix the ink.", to_id=ink.id)
        await _call(org, ink, "report_to_boss", {"message": "Fixed.", "close_directive": True})
        assert d.status == "closed"
        assert await _call(org, ink, "report_to_boss", {"message": "Correction: not fixed."}) == "Reported to the boss."
        d.closed_ts -= 90000
        assert org.report_line(ink.id) is ceo, "a day later it's internal again"
        raw = org.directive("Sell more.", to_id=zoe.id)
        briefs = [org.directive(x, to_id=ads.id, by=zoe.id, origin_id=raw.id) for x in ("Run ads.", "Write ads.")]
        assert org.report_line(ads.id) is zoe, "two briefs and none named: the Chief of Staff wrote them"
        # Another manager can't close them, by a report or with a question.
        await _call(org, web, "report_to_boss", {"message": "Done.", "directive_id": briefs[0].id, "close_directive": True})
        await _call(org, web, "report_to_boss", {"message": "Ok?", "directive_id": briefs[0].id, "close_directive": True,
                                                  "needs_reply": True})
        assert briefs[0].status == "open"
        await org.stop()
    run(go())


def test_a_question_naming_the_wrong_directive_is_still_a_question(tmp_path):
    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        ads = org.hire(kind="leader", tier="manager", title="Head of Ads", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[ads.id].pause()
        raw = org.directive("Sell more.", to_id=zoe.id)
        brief = org.directive("Run ads.", to_id=ads.id, by=zoe.id, origin_id=raw.id)
        r = await _call(org, ads, "report_to_boss", {"message": "Spend $50 on ads?\nA) Yes (recommended)\nB) No", "needs_reply": True,
                                                      "directive_id": raw.id})      # the boss's original, not their own brief
        q, = org.open_questions_from(ads.id)
        assert q.to_id == "human" and r == f"Asked the boss ({q.id})."
        org._close_directive(brief, ads.id)
        assert org.report_line(ads.id) is zoe, "a correction to a brief just finished"
        await org.stop()
    run(go())


def test_the_asker_replies_once_to_the_boss_answer(tmp_path):
    from workforce import decisions

    async def go():
        org, ceo, zoe = await _quiet(tmp_path)
        say = lambda who, q, text: _call(org, who, "explain_question", {"question_id": q.id, "explanation": text})
        q = org.ask(ceo.id, SITE, to_id="human")
        org.answer(q.id, by="human", answer="Neither, keep it simple.")
        ev = next(e for e in ceo.inbox if e["kind"] == "answer")
        assert "First reply to the boss" in ev["text"] and q.id in ev["text"]
        with pytest.raises(ToolError, match="isn't a question of yours"):
            await say(zoe, q, "I'll take it.")
        assert "has your reply" in await say(ceo, q, "Got it: one plain page. It goes out today.")
        assert org.feed[-1].question_id == q.id and "one plain page" in org.feed[-1].text and q.status == "answered"
        assert decisions.history([org], {})["questions"][0]["reply"].startswith("Got it")
        with pytest.raises(ToolError, match="already replied"):
            await say(ceo, q, "And another thing.")
        assert org.reply_due(q, ceo) == ""
        inner = org.ask(ceo.id, "Which font?", to_id=zoe.id)          # staff answering staff owe the boss nothing
        org.answer(inner.id, by=zoe.id, answer="Any.")
        assert "First reply to the boss" not in ceo.inbox[-1]["text"]
        await org.stop()
    run(go())
