"""What the boss says in a chat reaches the right card whole, and a clarified request keeps its first half."""
import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run
from test_chat import Brain, company, said, top, work
from test_kickoff import QS, SHORT, STEPS, _call, _last, _org

from workforce import brain, chat, decisions, kickoff, plans, prompts
from workforce.org import OrgError
from workforce.server import create_app

REQUEST = "Open a candle shop with a gift box and a monthly scent. " * 12          # 660 characters


def _send(org, a, text):
    return chat.send(org, a.id, text)


# ------------------------------------------------------------------ one request, a question, a short yes
@pytest.mark.parametrize("times", [1, 4])        # 4: longer than a card takes, but no card waits here
def test_a_yes_after_a_question_keeps_the_first_half_of_the_request(tmp_path, monkeypatch, times):
    Brain(monkeypatch, "Full shop or a first version?", work("I'll send you a plan.", title="Candle shop", details="Build the full shop. " * 30))

    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()               # nobody but the chat answers
        _send(org, boss, REQUEST * times + "Never use red.")
        await chat.reply(org, boss)
        assert not org.directives
        _send(org, boss, "The full shop. Yes, go.")
        await chat.reply(org, boss)
        d = next(iter(org.directives.values()))
        assert d.plan_state == "needed", "the first request counts toward a plan, not only the last line"
        assert "Open a candle shop" in d.text and "Never use red." in d.text and "The full shop. Yes, go." in d.text
        assert all(m.get("handed") or m.get("carded") for m in org.chats[boss.id]["msgs"] if m["by"] == "boss")
        await org.stop()
    run(go())


def test_a_short_ask_and_a_short_yes_still_need_no_plan(tmp_path, monkeypatch):
    Brain(monkeypatch, "Which colour?", work(title="Blue cover", details="Make the cover blue. " * 30))

    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        _send(org, boss, "Make the cover nicer")
        await chat.reply(org, boss)
        _send(org, boss, "Blue")
        await chat.reply(org, boss)
        d = next(iter(org.directives.values()))
        assert d.plan_state == "" and "Make the cover nicer" in d.text
        await org.stop()
    run(go())


def test_a_yes_after_a_question_puts_the_request_on_the_plan_and_on_the_first_questions(tmp_path, monkeypatch):
    Brain(monkeypatch, "Do you want me to add that to the plan?", work(title="Mobile app", details=""))

    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()               # nobody but the chat answers
        d = org.directive(REQUEST, to_id=boss.id)
        plans.submit(org, boss.id, d.id, steps=STEPS)
        _send(org, boss, "The plan should also cover a mobile app with offline mode and push notifications")
        await chat.reply(org, boss)
        _send(org, boss, "Yes please add that")
        await chat.reply(org, boss)
        assert d.plan_state == "changes" and "mobile app with offline mode" in d.plan["note"] and "Yes please add that" in d.plan["note"]
        assert "mobile app" in boss.inbox[-1]["text"]
        await org.stop()

        org, ceo, cos = await _org(tmp_path / "kick")
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        chat.add(org, ceo, "boss", "Never show ads to children")
        chat.add(org, ceo, "agent", "Is that for the whole game?")
        m = chat.add(org, ceo, "boss", "Yes")
        chat.hand_over(org, ceo, chat.since_handed(org.chats[ceo.id], [m]), "", "", False, theirs=True)
        assert [x["text"] for x in q.thread if x.get("note")] == ["Never show ads to children Yes"]
        await org.stop()
    run(go())


def test_what_was_handed_over_is_not_handed_again(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        one = chat.add(org, boss, "boss", "First thing")
        chat.add(org, boss, "agent", "ok")
        two = chat.add(org, boss, "boss", "Second thing")
        three = chat.add(org, boss, "boss", "Third thing")
        c = org.chats[boss.id]
        assert chat.since_handed(c, [three]) == [one, two, three]
        two["handed"] = True
        assert chat.since_handed(c, [three]) == [three]
        two["handed"], two["carded"] = False, True                  # words that went with a card are not repeated either
        assert chat.since_handed(c, [three]) == [three]
        for n in range(30):
            chat.add(org, boss, "agent", f"x{n}")
        assert chat.since_handed(c, [three]) == [three], "only what the model still sees"
        await org.stop()
    run(go())


# ------------------------------------------------------------------ nothing cut without a word
def test_words_a_card_cannot_take_whole_are_refused_not_cut(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        d = org.directive(REQUEST, to_id=boss.id)
        long = "Sell scented candles in three sizes. " * 90 + "LAST-SENTENCE: free shipping over $50"
        m = chat.add(org, boss, "boss", long)
        assert 2000 < len(m["text"]) < 4000
        with pytest.raises(OrgError, match=r"3,\d\d\d characters, and a card takes 2,000"):      # plan still to come
            chat.hand_over(org, boss, [m], "", "", False, theirs=True)
        assert "LAST-SENTENCE" not in d.text and not m.get("handed") and not m.get("carded") and len(org.directives) == 1
        q = plans.submit(org, boss.id, d.id, steps=STEPS)                                       # a plan waiting
        with pytest.raises(OrgError, match="a card takes 2,000"):
            chat.hand_over(org, boss, [m], "", "", False, theirs=True)
        assert q.status == "open" and d.plan_state == "pending"
        org.answer(q.id, by="human", answer="B) Change it: Smaller shop first")                   # being revised
        with pytest.raises(OrgError, match="a card takes 2,000"):
            chat.hand_over(org, boss, [m], "", "", False, theirs=True)
        a, b = (chat.add(org, boss, "boss", "Gift boxes for every order. " * 40) for _ in range(2))
        chat.hand_over(org, boss, [a], "", "", False, theirs=True)
        with pytest.raises(OrgError, match="a plan's note takes 2,000"):                         # the note would pass 2,000
            chat.hand_over(org, boss, [b], "", "", False, theirs=True)
        assert d.plan["note"].count("Gift boxes") == 40 and not b.get("carded")
        await org.stop()
    run(go())


def test_several_messages_too_long_together_go_one_by_one(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        d = org.directive(REQUEST, to_id=boss.id)
        msgs = [chat.add(org, boss, "boss", t) for t in ("Scent one. " * 120, "Scent two. " * 110, "LAST-MESSAGE: free shipping over $50")]
        assert sum(len(m["text"]) for m in msgs) > plans.NOTE_MAX
        line = chat.hand_over(org, boss, msgs, "", "", False, theirs=True)
        assert "LAST-MESSAGE: free shipping over $50" in d.text and all(m["carded"] for m in msgs)
        assert line["text"].count("Added to what") == 3
        await org.stop()
    run(go())


def test_first_questions_refuse_words_they_cannot_take_whole_and_answers_in_codes(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        org.directive(SHORT)
        with pytest.raises(OrgError, match="a card takes 2,000"):                                  # not asked yet
            chat.hand_over(org, ceo, [chat.add(org, ceo, "boss", "Kites only. " * 200)], "", "", False, theirs=True)
        q = kickoff.ask(org, cos.id, QS)
        for words in ("1B 2A 3A 4C", "go with your picks", "Yes"):                                  # a chat can't answer them
            m = chat.add(org, ceo, "boss", words)
            with pytest.raises(OrgError, match="a chat can't answer them"):
                chat.hand_over(org, ceo, [m], "", "", False, theirs=True)
            assert not m.get("carded")
        assert not q.thread
        chat.hand_over(org, ceo, [chat.add(org, ceo, "boss", "1B because it looks nicer")], "", "", False, theirs=True)
        assert q.thread[-1]["note"]
        await org.stop()
    run(go())


# ------------------------------------------------------------------ the right card
def test_words_that_went_to_a_card_can_still_be_given_as_work(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        d = org.directive(REQUEST, to_id=boss.id)
        m = _send(org, boss, "For the newsletter, use a friendlier tone")
        line = chat.hand_over(org, boss, [m], "", "", False, theirs=True)
        assert "friendlier tone" in d.text
        assert line["text"].endswith('If this was about something else, tap "Give as work" under your message.')
        assert m["carded"] and not m.get("handed")
        chat.give_as_work(org, boss.id, m["id"])
        assert len(org.directives) == 2 and m["handed"]
        with pytest.raises(OrgError, match="handed over as work already"):
            chat.give_as_work(org, boss.id, m["id"])
        await org.stop()
    run(go())


def test_a_chat_line_that_approves_a_plan_is_refused_whatever_the_words(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        d = org.directive(REQUEST, to_id=boss.id)
        q = plans.submit(org, boss.id, d.id, steps=STEPS)
        for words in ("Looks good to me", "Approved, start now", "yes please start", "ship it", "Sounds right, go ahead"):
            with pytest.raises(OrgError, match="Press \"Go\""):
                chat.hand_over(org, boss, [chat.add(org, boss, "boss", words)], "", "", False, theirs=True)
        assert q.status == "open" and d.plan_state == "pending"
        chat.hand_over(org, boss, [chat.add(org, boss, "boss", "Looks good, but make it three scents")], "", "", False, theirs=True)
        assert d.plan_state == "changes"
        await org.stop()
    run(go())


def test_an_ordinary_card_keeps_the_prompt_honest(tmp_path):
    async def go():
        org = await company(tmp_path)
        text = chat.system_prompt(org, top(org))
        assert "a plan or roadmap changed" in text and "first\n  questions are awaited" in text
        assert "adds something while their answer is awaited" not in text and "gives work of its own" in text
        await org.stop()
    run(go())


# ------------------------------------------------------------------ added words stay in view
def test_words_added_later_show_in_every_later_briefing(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(REQUEST)
        chat.hand_over(org, cos, [chat.add(org, cos, "boss", "Only work with hotels in Portugal")], "", "", False, theirs=True)
        assert d.text.rstrip().endswith("Only work with hotels in Portugal") and len(d.text) > 700
        assert "Portugal" in prompts.comms_briefing(org, cos, [])
        assert "Portugal" in kickoff.stall_note(org, d)
        org.directives.clear()
        d = org.directive(REQUEST, to_id=ceo.id)
        d.text += f"\n\n{plans.ADDED_LATER}: Sell candles only"
        assert "Sell candles only" in prompts.briefing(org, ceo, []) and "Sell candles only" in plans.stall_note(org, ceo, d)
        d.plan_state, d.plan = "changes", {"note": "x" * 368 + " And launch in Spain, not France."}
        assert "Spain" in plans.directive_note(org, d) and "Spain" in plans.stall_note(org, ceo, d)
        await org.stop()
    run(go())


def test_the_chat_notes_a_card_took_survive_the_card_and_the_thread_cap(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        chat.hand_over(org, ceo, [chat.add(org, ceo, "boss", "Make it for kids, no ads")], "", "", False, theirs=True)
        for n in range(30):                                     # ask-backs and explanations push the oldest entries out
            org.ask_back(q.id, f"What does question {n} mean?")
            org.explain_question(q.id, by=cos.id, text=f"It means {n}.")
        assert len(q.thread) == org.THREAD_MAX
        assert any(m.get("note") and "no ads" in m["text"] for m in q.thread), "never trimmed away"
        org.withdraw_question(q.id, by=cos.id, reason="rewording it")                           # the card goes away unanswered
        q2 = kickoff.ask(org, cos.id, QS, d.id)
        org.answer(q2.id, by="human", answer="go with your picks")
        assert "Make it for kids, no ads" in d.text and "Make it for kids, no ads" in prompts.comms_briefing(org, cos, [])
        await org.stop()
    run(go())


def test_a_fired_chief_of_staff_hands_the_chat_notes_on(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        kickoff.ask(org, cos.id, QS)
        chat.hand_over(org, ceo, [chat.add(org, ceo, "boss", "Make it for kids, no ads")], "", "", False, theirs=True)
        org.fire(cos.id, by="human", reason="test")
        assert "Make it for kids, no ads" in d.text
        await org.stop()
    run(go())


# ------------------------------------------------------------------ questions asked back, and the panel's own words
@pytest.mark.parametrize("asked", ["how much would B cost", "which one do you recommend", "I don't understand question 2",
                                   "can you clarify 3", "what happens if I pick C", "Where does it ship from"])
def test_a_question_without_a_question_mark_is_settled_by_its_explanation(tmp_path, asked):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.ask_back(q.id, asked)
        org.explain_question(q.id, by=cos.id, text="B costs nothing.")
        assert decisions.boss_notes(org, q) == []
        await org.stop()
    run(go())


@pytest.mark.parametrize("wish", ["can you make it cheaper", "do it in blue", "how about a bigger box", "make sure it works offline?"])
def test_a_wish_written_before_an_explanation_is_still_kept(tmp_path, wish):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.ask_back(q.id, wish)
        org.explain_question(q.id, by=cos.id, text="Noted.")
        got = decisions.boss_notes(org, q)
        assert got == ([] if wish.endswith("?") else [wish])
        await org.stop()
    run(go())


def test_the_panels_buttons_send_what_is_typed_with_them(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    with TestClient(create_app(cfg)) as c:
        org = c.app.state.companies.orgs[c.get("/api/companies").json()["current"]]
        for a in org.agents.values():
            org.runtimes[a.id].pause()
        ceo = org.top_leaders()[0]
        d = org.directive(REQUEST, to_id=ceo.id)
        q = plans.submit(org, ceo.id, d.id, steps=STEPS)
        assert c.post(f"/api/questions/{q.id}/answer", json={"answer": "A", "note": "x" * 2001}).status_code == 400
        assert q.status == "open"
        assert c.post(f"/api/questions/{q.id}/answer", json={"answer": "A", "note": "but keep it under $50"}).json()["receipt"].startswith("Plan approved.")
        assert d.plan_state == "approved" and any("keep it under $50" in e["text"] for e in ceo.inbox if e["kind"] == "boss_note")
        assert c.post(f"/api/questions/{q.id}/answer", json={"answer": "A"}).status_code == 400


# ------------------------------------------------------------------ a chat never blocks or repeats itself
def test_a_refused_message_does_not_block_what_comes_after(tmp_path, monkeypatch):
    Brain(monkeypatch, work(title="Gift boxes", details=""))

    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        d = org.directive(REQUEST, to_id=boss.id)
        long = _send(org, boss, "Sell scented candles in three sizes. " * 90)
        await chat.reply(org, boss)
        assert long["refused"] and "a card takes 2,000" in said(org, boss, "workforce")[-1]
        _send(org, boss, "Gift boxes for every order")
        await chat.reply(org, boss)
        assert "Gift boxes for every order" in d.text and "three sizes" not in d.text
        await org.stop()

        org, ceo, cos = await _org(tmp_path / "kick")
        org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        _send(org, ceo, "1B 2A 3A 4C")
        await chat.reply(org, ceo)
        _send(org, ceo, "Kites only please")
        await chat.reply(org, ceo)
        assert [m["text"] for m in q.thread if m.get("note")] == ["Kites only please"]
        await org.stop()
    run(go())


@pytest.mark.parametrize("words", ["Looks wrong", "Yes to steps 1 and 2, no to step 3", "Good, now make it blue",
                                   "Ok so the budget is $50 max", "Go with blue"])
def test_real_changes_to_a_waiting_plan_are_not_taken_for_approval(tmp_path, words):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        d = org.directive(REQUEST, to_id=boss.id)
        plans.submit(org, boss.id, d.id, steps=STEPS)
        chat.hand_over(org, boss, [chat.add(org, boss, "boss", words)], "", "", False, theirs=True)
        assert d.plan_state == "changes" and words in d.plan["note"]
        await org.stop()
    run(go())


def test_small_talk_before_a_line_does_not_make_it_an_approval(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        d = org.directive(REQUEST, to_id=boss.id)
        plans.submit(org, boss.id, d.id, steps=STEPS)
        hi = chat.add(org, boss, "boss", "Good morning! How is it going?")
        chat.hand_over(org, boss, [chat.add(org, boss, "boss", "Make it blue")], "", "", False, theirs=True, before=[hi])
        assert d.plan_state == "changes" and d.plan["note"].startswith("Make it blue\n")
        assert plans.EARLIER in d.plan["note"] and "Good morning" in d.plan["note"]
        plans.submit(org, boss.id, d.id, steps=STEPS)
        with pytest.raises(OrgError, match="Press \"Go\""):                 # a real approval is still one
            chat.hand_over(org, boss, [chat.add(org, boss, "boss", "Looks good to me")], "", "", False, theirs=True, before=[hi])
        await org.stop()
    run(go())


def test_a_message_sent_while_staff_answer_goes_on_the_card_once(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        one = chat.add(org, boss, "boss", "First thing")
        two = chat.add(org, boss, "boss", "Second thing, sent while they were answering")
        assert chat.since_handed(org.chats[boss.id], [one]) == [one]
        assert chat.since_handed(org.chats[boss.id], [two]) == [one, two]
        await org.stop()
    run(go())


def test_earlier_words_go_along_under_their_own_heading_and_still_count_for_the_plan(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        old = chat.add(org, boss, "boss", REQUEST)
        line = chat.hand_over(org, boss, [chat.add(org, boss, "boss", "Make the cover blue")], "", "", False, theirs=True, before=[old])
        d = next(iter(org.directives.values()))
        assert d.text.startswith("Make the cover blue") and d.text.index("Make the cover blue") < d.text.index(plans.EARLIER) < d.text.index("Open a candle shop")
        assert "Make the cover blue" in line["text"] and d.plan_state == "needed" and old["carded"]
        await org.stop()
    run(go())


@pytest.mark.parametrize("times", [1, 4])
def test_give_as_work_on_a_short_yes_takes_the_request_before_it(tmp_path, times):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        chat.add(org, boss, "boss", REQUEST * times + "Never use red.")
        chat.add(org, boss, "agent", "Full shop or a first version?")
        yes = chat.add(org, boss, "boss", "Yes")
        chat.give_as_work(org, boss.id, yes["id"])
        d = next(iter(org.directives.values()))
        assert d.text.startswith("Yes") and "Never use red." in d.text and plans.EARLIER in d.text and d.plan_state == "needed"
        await org.stop()
    run(go())


def test_go_with_your_picks_for_everything_is_still_that_answer(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        assert kickoff.fill(q, "Go with your picks for everything") == "1A 2A 3A 4A"
        assert kickoff.fill(q, "go with your picks for everything else") == "1A 2A 3A 4A"
        assert kickoff.fill(q, "start everything") == "start everything"
        await org.stop()
    run(go())


@pytest.mark.parametrize("wish", ["When customers pay, send them a receipt", "Where you can, use recycled paper",
                                  "Which means no ads please", "Who it's for is kids under ten"])
def test_a_wish_that_starts_with_a_question_word_is_kept(tmp_path, wish):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        org.directive(SHORT)
        q = kickoff.ask(org, cos.id, QS)
        org.ask_back(q.id, wish)
        org.explain_question(q.id, by=cos.id, text="Noted.")
        assert decisions.boss_notes(org, q) == [wish]
        await org.stop()
    run(go())


def test_research_for_the_plan_does_not_cut_a_long_brief(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        w = org.hire(kind="worker", tier="senior", title="Researcher", specialty="", parent_id=boss.id, by="human")
        d = org.directive("Open a candle shop with a gift box. " * 90 + "LAST-SENTENCE-OF-THE-BRIEF", to_id=boss.id)
        org.assign(by=boss.id, assignee_id=w.id, title="Look at rivals", instructions="Read", directive_id=d.id, research_only=True)
        assert "LAST-SENTENCE-OF-THE-BRIEF" in prompts.briefing(org, boss, [])
        await org.stop()
    run(go())


# ------------------------------------------------------------------ a yes is a yes, "A, but wait" isn't
@pytest.mark.parametrize("answer,kind", [("A", "go"), ("A) Go", "go"), ("A, go ahead", "go"), ("A, hold off until Monday", "change"),
                                         ("A - wait for my ok", "change"), ("A. Maybe later", "change")])
def test_a_letter_a_with_other_words_is_a_go_only_when_they_are_approving(answer, kind):
    assert plans.verdict(answer)[0] == kind
    if kind == "change":
        assert plans.verdict(answer)[1], "their words are kept"


@pytest.mark.parametrize("said", ["go for it", "Yes, go for it", "yes, that's fine", "Yes, do it now", "ok sounds good",
                                  "Yes, approve it once", "yes that\u2019s fine", "yes of course"])
def test_ordinary_yeses_are_yeses(said):
    from workforce import yesno
    assert yesno.plain_yes(said)


@pytest.mark.parametrize("said", ["no", "yes, nein", "go now? no", "OK hold on, don't do that yet", "A bit more thought first"])
def test_what_is_not_a_yes_stays_refused(said):
    from workforce import yesno
    assert not yesno.plain_yes(said) and not yesno.picked(said, {"A": "Raise it by 50%", "B": "Keep it"})


def test_the_letter_a_may_be_followed_by_polite_words_only():
    from workforce import yesno
    opts = {"A": "Raise it by 50%", "B": "Keep it"}
    for ok in ("A", "A, please", "A, go ahead", "A: Raise it by 50%", "a - yes please"):
        assert yesno.picked(ok, opts) == "A", ok
    for no in ("A: Deny", "A, not now", "A, wait", "B, please and A"):
        assert yesno.picked(no, opts) != "A", no


def test_a_yes_after_a_question_about_a_roadmap_carries_the_request(tmp_path):
    from workforce import roadmaps

    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        (org.root / "plan").mkdir(exist_ok=True)
        (org.root / "plan" / "roadmap.md").write_text("# Roadmap\n\n## Milestone 1\nA shop with three candles.\n", encoding="utf-8")
        roadmaps.submit(org, boss.id, "plan/roadmap.md")
        rec = roadmaps._files(org)["plan/roadmap.md"]
        ask = chat.add(org, boss, "boss", "The roadmap should also have a mobile app")
        chat.add(org, boss, "agent", "Do you want me to add that?")
        yes = chat.add(org, boss, "boss", "Yes please")
        asked = chat.asked_just_before(org.chats[boss.id], yes)
        assert asked
        chat.hand_over(org, boss, [yes], "", "", False, theirs=True, before=[ask], asked=asked)
        assert roadmaps.state(org, rec) == "changes" and "mobile app" in rec["note"]
        await org.stop()
    run(go())


def test_staff_asking_a_question_is_what_makes_the_earlier_words_count(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        d = org.directive(REQUEST, to_id=boss.id)
        plans.submit(org, boss.id, d.id, steps=STEPS)
        c = org.chats.setdefault(boss.id, {"msgs": [], "read": 0.0})
        morning = chat.add(org, boss, "boss", "Morning. I read the plan on the train")
        chat.add(org, boss, "agent", "Good morning, glad you did.")
        ok = chat.add(org, boss, "boss", "Looks good, go ahead")
        assert not chat.asked_just_before(c, ok)
        with pytest.raises(OrgError, match="Press \"Go\""):
            chat.hand_over(org, boss, [ok], "", "", False, theirs=True, before=[morning], asked=False)
        chat.add(org, boss, "agent", "Shall I add the gift boxes?")
        yes = chat.add(org, boss, "boss", "Yes")
        assert chat.asked_just_before(c, yes)
        assert plans.judged("Yes", ["Add gift boxes"], asked=True).startswith("Add gift boxes") and plans.judged("Yes", ["Add gift boxes"]) == "Yes"
        await org.stop()
    run(go())


def test_a_refusal_marks_only_the_new_words_and_an_earlier_request_is_not_lost(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        d = org.directive(REQUEST, to_id=boss.id)
        c = org.chats.setdefault(boss.id, {"msgs": [], "read": 0.0})
        early = chat.add(org, boss, "boss", "Sell candles only")
        bad = chat.add(org, boss, "boss", "Sell scented candles in three sizes. " * 90)
        bad["refused"] = True
        new = chat.add(org, boss, "boss", "Gift boxes please")
        assert chat.since_handed(c, [new]) == [early, new], "the refused one is skipped, the request before it is kept"
        big = chat.add(org, boss, "boss", "Sell candles in the autumn and the winter, and more. " * 36)       # about 1,900
        short = chat.add(org, boss, "boss", "Make the boxes blue, and add a card. " * 8)
        assert len(big["text"]) + len(short["text"]) > plans.NOTE_MAX >= len(short["text"])
        line = chat.hand_over(org, boss, [short], "", "", False, theirs=True, before=[big])
        assert "Make the boxes blue" in d.text and "autumn" not in d.text and "didn't fit with it" in line["text"]
        assert "Sell candles in the autumn" in line["text"] and 'Give as work' in line["text"] and not big.get("carded")
        chat.give_as_work(org, boss.id, big["id"])
        assert len(org.directives) == 2
        await org.stop()
    run(go())


def test_give_as_work_takes_earlier_words_only_after_a_question(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        cos = org.comms_agent()
        org.runtimes[cos.id].pause()
        kept = chat.add(org, cos, "boss", REQUEST)
        chat.add(org, cos, "agent", "Understood.")
        chat.give_as_work(org, cos.id, chat.add(org, cos, "boss", "Make the cover blue")["id"])
        d = next(iter(org.directives.values()))
        assert plans.EARLIER not in d.text and not kept.get("carded") and not kept.get("handed")
        before = chat.add(org, boss, "boss", REQUEST)
        chat.add(org, boss, "agent", "Which colour?")
        yes = chat.add(org, boss, "boss", "Blue")
        chat.give_as_work(org, boss.id, yes["id"])
        d2 = list(org.directives.values())[-1]
        assert d2 is not d
        assert plans.EARLIER in d2.text and "Open a candle shop" in d2.text and before["carded"] and not before.get("handed")
        chat.give_as_work(org, boss.id, before["id"])                  # its own button still works
        await org.stop()
    run(go())
