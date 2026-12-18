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
        long = "Update: " + "lots of background and context " * 30 + "\nA) one\nB) two"
        with pytest.raises(ToolError, match="Rewrite it in about 60 words"):
            await _call(org, zoe, "report_to_boss", {"message": long, "needs_reply": True})
        assert not org.open_questions_from(zoe.id), "nothing was sent"
        r = await _call(org, zoe, "report_to_boss", {"message": long})   # a report may be long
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


def test_question_left_with_the_chief_of_staff_is_passed_on(tmp_path):
    async def go():
        org, ceo, zoe = await _org(tmp_path)
        org.runtimes[zoe.id].pause()
        org.runtimes[ceo.id].pause()
        lead = org.hire(kind="leader", tier="manager", title="Head of Art", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[lead.id].pause()
        inner = org.ask(lead.id, "Matte or gloss?")             # to the CEO: the CEO's to answer, never passed on
        late = org.ask(ceo.id, "Which currency should the shop use?")
        asked = org.ask(ceo.id, "Ship the poster before Christmas?")
        mine = org.ask(zoe.id, f"CEO asks ({asked.id}): ship the poster?", to_id="human")
        now = late.ts
        org.pass_overdue(now + 1700)
        assert late.to_id == zoe.id, "not before 30 minutes"
        org.answer(mine.id, by="human", answer="Yes")           # answered, and still to be relayed: not asked again
        org.cfg["limits"]["question_pass_s"] = 0
        org.pass_overdue(now + 9000)
        assert late.to_id == zoe.id, "0 turns it off"
        org.cfg["limits"]["question_pass_s"] = 1800
        org.pass_overdue(now + 1900)
        org.pass_overdue(now + 1900)
        assert late.to_id == "human" and asked.to_id == zoe.id and inner.to_id == ceo.id
        assert sum(f.kind == "question" and f.question_id == late.id for f in org.feed) == 1
        assert sum(ev["kind"] == "passed_on" for ev in zoe.inbox) == 1
        await org.stop()
    run(go())
