"""The Brain: facts about the business that every agent reads, suggested facts waiting for approval, the API, old saves,
and the once-a-day gap question."""
import json
import math
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import brain, prompts
from workforce.fitting import fits, kind
from workforce.models import Directive, new_id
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


def _boss_directive(org):
    d = Directive(new_id("d"), "Launch the shop", org.top_leaders()[0].id)
    org.directives[d.id] = d


def test_facts_reach_leader_worker_comms_and_coder_prompts(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Copywriter", specialty="", parent_id=ceo.id, by="human")
        assert "What this business is" not in prompts.leader_system(org, ceo), "no section while the Brain is empty"
        brain.add(org, "We sound warm and plain; no jargon.", "brand")
        brain.add(org, "Prices run $20-40.", "pricing")
        for p in (prompts.leader_system(org, ceo), prompts.worker_system(org, w), prompts.comms_system(org, cos)):
            assert "## What this business is (facts)" in p
            assert "- [brand] We sound warm and plain; no jargon." in p and "- [pricing] Prices run $20-40." in p
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Write", instructions="Write it.")
        assert "Prices run $20-40." in prompts.claude_code_prompt(org, w, t, [])
        await org.stop()
    run(go())


def test_prompt_block_is_capped_newest_and_pinned_first(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        cards = [brain.add(org, f"Fact number {i}: " + "x" * 250, "other") for i in range(30)]
        for i, c in enumerate(cards):
            c["ts"] = 1000 + i                    # card 29 is the newest
        brain.update(org, cards[0]["id"], pinned=True)
        block = brain.prompt_block(org)
        facts = [ln for ln in block.splitlines() if ln.startswith("- [")]
        assert sum(len(ln) + 1 for ln in facts) <= brain.PROMPT_CAP
        assert "Fact number 0:" in facts[0], "pinned first"
        assert "Fact number 29:" in facts[1] and "Fact number 28:" in facts[2], "then newest first"
        assert "Fact number 1:" not in block and "older facts left out" in block
        with pytest.raises(OrgError, match="shorten it"):
            brain.add(org, "y" * 900)
        await org.stop()
    run(go())


def test_suggested_facts_stay_out_until_the_boss_approves(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        out = await _call(org, ceo, "add_brain_fact", {"fact": "Customers are busy parents.", "category": "customers"})
        assert "once the boss approves" in out
        card = org.brain[0]
        assert card["status"] == "suggested" and card["by"] == ceo.id and card["source"] == ceo.title
        assert "busy parents" not in prompts.leader_system(org, ceo)
        assert any("suggests a Brain fact" in f.text for f in org.feed)
        assert "add_brain_fact" in org.runtimes[cos.id].tools, "the Chief of Staff can suggest facts too"
        brain.update(org, card["id"], approved=True)
        assert org.brain[0]["status"] == "active"
        assert "- [customers] Customers are busy parents." in prompts.worker_system(
            org, org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=ceo.id, by="human"))
        again = await _call(org, ceo, "add_brain_fact", {"fact": "customers are busy parents."})
        assert "already in the Brain" in again and len(org.brain) == 1
        await org.stop()
    run(go())


def test_brain_survives_a_restart_and_old_saves_load_empty(tmp_path):
    async def go():
        org, *_ = await _org(tmp_path)
        brain.add(org, "We sell hand-made mugs.", "product", pinned=True)
        await org.stop()
        org2 = Org(make_cfg(tmp_path))
        await org2.start(load=True)
        assert [c["text"] for c in org2.brain] == ["We sell hand-made mugs."] and org2.brain[0]["pinned"]
        assert org2.snapshot()["brain"][0]["category"] == "product"
        await org2.stop()
        path = org2.meta / "state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("brain")                         # a save from before the Brain existed
        path.write_text(json.dumps(data), encoding="utf-8")
        org3 = Org(make_cfg(tmp_path))
        await org3.start(load=True)
        assert org3.brain == [] and brain.prompt_block(org3) == ""
        await org3.stop()
    run(go())


def test_gap_question_at_most_once_a_day_and_never_after_an_answer(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        assert brain.maybe_ask_gap(org) is None, "not before the boss has used the business"
        _boss_directive(org)
        now = time.time()
        q = brain.maybe_ask_gap(org, now)
        assert q and q.from_id == cos.id and q.to_id == "human" and q.text.startswith(brain.GAP_HEAD)
        assert all(x in q.text for x in ("What you sell", "Target customer", "Brand voice")), "the 3 most useful gaps"
        assert brain.maybe_ask_gap(org, now + 10) is None, "one at a time"
        org.withdraw_question(q.id, by="system", reason="test")
        assert brain.maybe_ask_gap(org, now + 3600) is None, "at most once a day"
        q2 = brain.maybe_ask_gap(org, now + 25 * 3600)
        assert q2, "a day later it may ask again"
        sent = []
        real_notify = org.notify
        org.notify = lambda to, ev, **kw: (sent.append((to, ev)), real_notify(to, ev, **kw))[1]
        org.answer(q2.id, by="human", answer="Hand-made mugs\nCoffee lovers\nWarm and plain")
        org.notify = real_notify
        assert q2.status == "answered" and not sent, "saved to the Brain; the asker isn't sent the answer"
        got = {c["category"]: c["text"] for c in org.brain}
        assert got == {"product": "Hand-made mugs", "customers": "Coffee lovers", "brand": "Warm and plain"}
        assert all(c["status"] == "active" and c["source"] == "boss answer" for c in org.brain)
        assert "Boss: Hand-made mugs" in prompts.boss_decisions(org)
        for c in list(org.brain):
            brain.delete(org, c["id"])
        assert brain.missing(org), "facts are missing again"
        assert brain.maybe_ask_gap(org, now + 30 * 86400) is None, "but the boss already answered: never again"
        await org.stop()
    run(go())


def test_gap_question_skipped_with_five_facts(tmp_path):
    async def go():
        org, *_ = await _org(tmp_path)
        _boss_directive(org)
        for i, cat in enumerate(["brand", "product", "pricing", "customers", "rules"]):
            brain.add(org, f"fact {i}", cat)
        assert brain.maybe_ask_gap(org) is None
        await org.stop()
    run(go())


def test_api_crud(tmp_path):
    from workforce.server import create_app
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        assert c.get("/api/brain").json()["facts"] == []
        r = c.post("/api/brain", json={"text": "  We never use stock photos. ", "category": "rules"})
        assert r.status_code == 200, r.text
        fid = r.json()["id"]
        assert r.json()["text"] == "We never use stock photos." and r.json()["status"] == "active"
        assert c.post("/api/brain", json={"text": "x"}, headers={"Origin": "https://evil.example"}).status_code == 403
        assert c.post("/api/brain", json={"text": "   "}).status_code == 400
        p = c.patch("/api/brain", json={"id": fid, "text": "No stock photos, ever.", "pinned": True})
        assert p.status_code == 200 and p.json()["pinned"] and p.json()["text"] == "No stock photos, ever."
        assert c.patch("/api/brain", json={"id": "bf_nope", "pinned": True}).status_code == 404
        assert c.patch("/api/brain", json={"id": fid, "pinned": False},
                       headers={"Origin": "https://evil.example"}).status_code == 403
        sug = c.portal.call(lambda: brain.add(org, "Ship within 2 days.", "rules", by="system", suggested=True))
        listed = c.get("/api/brain").json()
        assert "Ship within 2 days" not in listed["in_prompts"] and "No stock photos" in listed["in_prompts"]
        assert c.patch("/api/brain", json={"id": sug["id"], "approved": True}).json()["status"] == "active"
        assert "Ship within 2 days" in c.get("/api/brain").json()["in_prompts"]
        assert c.get("/api/state").json()["brain"][0]["id"] == fid
        assert c.delete(f"/api/brain?id={fid}", headers={"Origin": "https://evil.example"}).status_code == 403
        assert c.delete(f"/api/brain?id={fid}").json() == {"ok": True}
        assert c.delete(f"/api/brain?id={fid}").status_code == 404
        assert [f["id"] for f in c.get("/api/brain").json()["facts"]] == [sug["id"]]


def test_boss_typing_a_suggested_fact_approves_it(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        s = brain.add(org, "Free shipping over $50.", "pricing", by=ceo.id, suggested=True)
        c = brain.add(org, "free shipping over $50.", "pricing")
        assert c["id"] == s["id"] and c["status"] == "active" and len(org.brain) == 1
        await org.stop()
    run(go())


def test_a_leader_corrects_or_takes_back_only_their_own_waiting_suggestion(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        say = lambda who, **kw: _call(org, who, "add_brain_fact", kw)
        await say(ceo, fact="Prices run $20-40.", category="pricing")
        first = org.brain[0]["id"]
        for who, card in ((cos, first), (ceo, "bf_nope")):
            with pytest.raises(ToolError, match="isn't a suggestion of yours"):
                await say(who, fact="Prices run $5.", withdraws=card)
        await say(ceo, fact="Prices run $25-45.", withdraws=first)
        assert [(c["text"], c["category"], c["status"]) for c in org.brain] == [("Prices run $25-45.", "pricing", "suggested")]
        with pytest.raises(OrgError):
            brain.update(org, first, approved=True)      # the boss was still looking at the old words
        await say(ceo, fact="PRICES run $25-45.", withdraws=org.brain[0]["id"])     # only capitals, or only the category
        await say(ceo, fact="PRICES run $25-45.", category="rules", withdraws=org.brain[0]["id"])
        assert [(c["text"], c["category"]) for c in org.brain] == [("PRICES run $25-45.", "rules")]
        now = org.brain[0]["id"]
        brain.update(org, now, approved=True)
        with pytest.raises(ToolError, match="only the boss changes an approved fact"):
            await say(ceo, fact="", withdraws=now)
        await say(ceo, fact="We sell kites.")
        assert "Took back" in await say(ceo, fact="", withdraws=org.brain[1]["id"]) and len(org.brain) == 1
        await org.stop()
    run(go())


def test_prompts_say_newer_wins_and_only_leaders_see_ids(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Copywriter", specialty="", parent_id=ceo.id, by="human")
        card = brain.add(org, "We sell candles.", "product")
        for p in (prompts.leader_system(org, ceo), prompts.comms_system(org, cos)):
            assert "newer one wins" in p and f"We sell candles. ({card['id']})" in p
        p = prompts.worker_system(org, w)
        assert "newer one wins" in p and card["id"] not in p
        assert sum(len(x) + 1 for x in brain.prompt_block(org, 60, ids=True).splitlines() if x.startswith("- [")) <= 60
        await org.stop()
    run(go())


def test_an_approved_suggestion_removes_what_it_replaces(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        old = brain.add(org, "We sell candles.", "product")
        gone = brain.add(org, "Candles ship in jars.", "product")
        pinned = brain.add(org, "Never use glitter.", "rules", pinned=True)
        for bad in (["bf_nope"], [pinned["id"]]):
            with pytest.raises(ToolError, match="replace"):
                await _call(org, ceo, "add_brain_fact", {"fact": "We sell soap.", "replaces": bad})
        assert len(org.brain) == 3
        await _call(org, ceo, "add_brain_fact", {"fact": "We sell soap.", "replaces": [old["id"], gone["id"]]})
        card = org.brain[-1]
        assert card["replaces"] == [old["id"], gone["id"]] and "We sell candles." in org.feed[-1].text
        assert old in org.brain and gone in org.brain, "nothing goes before the boss approves"
        with pytest.raises(ToolError):
            await _call(org, ceo, "add_brain_fact", {"fact": "x", "withdraws": card["id"], "replaces": "bf_nope"})
        assert card in org.brain, "a bad correction keeps the waiting one"
        await _call(org, ceo, "add_brain_fact", {"fact": "We sell bar soap.", "withdraws": card["id"]})
        card = org.brain[-1]
        assert card["replaces"] == [old["id"], gone["id"]], "a corrected one keeps the list"
        brain.delete(org, gone["id"])                   # already gone: carry on
        brain.update(org, card["id"], approved=True)
        assert {c["text"] for c in org.brain} == {"We sell bar soap.", "Never use glitter."} and "replaces" not in card
        await org.stop()
    run(go())


def test_typing_the_suggested_fact_also_replaces_but_never_a_pinned_one(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        a, b = brain.add(org, "We sell candles."), brain.add(org, "We sell jars.")
        await _call(org, ceo, "add_brain_fact", {"fact": "We sell soap.", "replaces": [a["id"], b["id"]]})
        brain.update(org, b["id"], pinned=True)         # pinned since the suggestion
        brain.add(org, "We sell soap.")
        assert a not in org.brain and b in org.brain
        await org.stop()
    run(go())


def test_manual_limits_and_long_owner_answers(tmp_path):
    from types import SimpleNamespace
    from workforce import goals, checkins

    async def go():
        org, ceo, _ = await _org(tmp_path)
        fact = brain.add(org, "f" * 300)
        goal = goals.add(org, "g" * 200)
        for attempt in (
            lambda: brain.add(org, "f" * 301, source="boss answer"),
            lambda: brain.update(org, fact["id"], text="x" * 301),
            lambda: goals.add(org, "g" * 201),
            lambda: goals.update(org, goal["id"], text="x" * 201),
            lambda: goals.propose(org, ceo.id, "x" * 201),
        ):
            with pytest.raises(OrgError, match="shorten it"):
                attempt()
        assert fact["text"] == "f" * 300 and goal["text"] == "g" * 200
        assert len(org.brain) == len(org.goals) == 1 and not org.goal_proposals
        words = "keep this " * 400 + "including the end"
        q = SimpleNamespace(text=brain.gap_text(org), to_id="human", answer=words, checkin={})
        assert brain.on_answer(org, q)[0]["text"] == words
        checkins._remember(org, None, q, {0: words}, "human")
        assert brain.get(org, q.checkin["facts"][0])["text"].endswith(words)
        assert fact["text"] in brain.prompt_block(org)
        await org.stop()
    run(go())


def test_long_answers_have_bounded_previews_and_full_lookup(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        ordinary = [brain.add(org, f"Regular fact {i}.") for i in range(10)]
        answers = [brain.add(org, "word " * (size // 5 - 1) + "final", automatic=True)
                   for size in (5000, 2000)]
        for ids in (False, True):
            block = brain.prompt_block(org, ids=ids)
            assert all(c["text"] in block for c in ordinary)
            assert len(block) < brain.PROMPT_CAP
            for card in answers:
                line = next(x for x in block.splitlines() if card["id"] in x)
                assert "word… (full: search_company query=" in line
                assert len(line.split("] ", 1)[1]) <= brain.MAX_TEXT
        for card, size in zip(answers, (5000, 2000)):
            assert len(card["text"]) == size
            result = await _call(org, ceo, "search_company", {"query": card["id"]})
            assert result.endswith(card["text"])
        await org.stop()
    run(go())


def test_an_id_gives_the_whole_task_and_answer(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        brief = "Check the kite list. " * 60 + "LAST POINT."
        t = org.assign(by="human", assignee_id=ceo.id, title="Kite list", instructions=brief)
        got = await _call(org, ceo, "search_company", {"query": t.id})
        assert brief in got and "Kite list" in got and "(none yet)" in got
        q = org.ask(ceo.id, "Which kite? " * 40 + "LAST WORD?", to_id="human")
        assert "LAST WORD?" in await _call(org, ceo, "search_company", {"query": q.id, "kinds": ["question"]})
        d = org.directive("Open a kite shop. " * 40 + "LAST LINE.", to_id=ceo.id)
        assert "LAST LINE." in await _call(org, ceo, "search_company", {"query": d.id})
        assert "LAST POINT." not in await _call(org, ceo, "search_company", {"query": t.id, "kinds": ["file"]})
        await org.stop()
    run(go())


def test_facts_left_out_for_space_come_with_the_work_they_fit(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        old = [brain.add(org, 'The boss decided, on "What is the kiosk called?" (for "Paint every lantern"): Juniper Lane', "brand"),
               brain.add(org, 'The boss decided, on "How are parcels wrapped?": Brown paper and green twine.', "rules")]
        for i, c in enumerate(old + [brain.add(org, f"Newer fact {i}: " + "x" * 40) for i in range(45)]):
            c["ts"] = 1_800_000_000 + i
        w = org.hire(kind="worker", tier="senior", title="Packer", specialty="", parent_id=ceo.id, by="human")
        always = prompts.worker_system(org, w)
        assert "Juniper Lane" not in always and "green twine" not in always and "ones that fit a task" in always

        def given(title, text):
            w.current_task_id = org.assign(by=ceo.id, assignee_id=w.id, title=title, instructions=text).id
            t = org.tasks[w.current_task_id]
            told = prompts.worker_lessons(org, w)
            assert prompts.worker_system(org, w) == always, "the steady part stays the same from task to task"
            for fact in ("Juniper Lane", "green twine"):
                assert (fact in told) == (fact in prompts.claude_code_prompt(org, w, t, []))
                assert (fact in told) == (fact in prompts.eval_system(org, "Packer", "", title, text))
            return told
        told = given("Wrap the parcels", "Ten parcels leave today.")
        assert "green twine" in told and "Juniper Lane" not in told and "[rules, 2027-" in told
        assert "Juniper Lane" in given("Sign for the kiosk", "Paint it.")
        assert "More facts" not in given("Paint every lantern", "Two coats."), "the request a fact came from isn't what it's about"
        assert "More facts" not in given("Sweep up", "The yard.") and "Newer fact" not in told

        ev = [{"kind": "task_done", "text": "The parcels are wrapped"}]
        for text in (prompts.briefing(org, ceo, ev), prompts.comms_briefing(org, cos, ev)):
            assert "green twine" in text and old[1]["id"] in text, "leaders name the fact a new one replaces"
            assert "More facts" not in text[:max(text.find(prompts.NOW), 0)], "never in the part that stays the same"
        brain.add(org, "Parcels go in reused boxes.", suggested=True, by=ceo.id)
        assert "reused boxes" not in given("Wrap the parcels", "Parcels in boxes.")
        await org.stop()
    run(go())


def test_facts_that_fit_stay_few(tmp_path):
    async def go():
        org, *_ = await _org(tmp_path)
        for i in range(40):
            brain.add(org, f"Teapot glaze rule {i}: " + f"colour{i} " * 20)
        block = brain.fitting_block(org, "Teapot glaze", "Glaze the teapot")
        facts = [ln for ln in block.splitlines() if ln.startswith("- [")]
        assert len(facts) <= brain.FIT_MOST and sum(len(ln) + 1 for ln in facts) <= brain.FIT_CAP
        assert brain.fitting_block(org, "") == ""
        await org.stop()
    run(go())


def test_one_telling_word_is_enough_and_a_long_answer_counts(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        long = ('The boss decided, on "How should the checkout work?": ' + " ".join(f"detail{i}" for i in range(44)))
        quoted = 'The boss decided, on "Which colour are the walls?" (for "Open "Moon Tea" kiosk"): Pale green.'
        for i, text in enumerate(["Prices are $20-40.", "Never use red.", long, quoted]):
            brain.add(org, text, automatic=True)["ts"] = 1_800_000_000 + i
        for i in range(130):         # short ones, so no gap is left that an older fact would fit in
            brain.add(org, f"Lantern{i}.")["ts"] = 1_800_001_000 + i
        assert not any(c["text"] in brain.prompt_block(org) for c in org.brain[:4])
        fit = lambda title, text: brain.fitting_block(org, text, title)   # noqa: E731
        assert "$20-40" in fit("Write the product page", "Give prices for each mug.")
        assert "Never use red" in fit("Kiosk sign", "Paint the sign red.") and "Pale green" not in fit("Kiosk sign", "Pick a lock.")
        assert "Pale green" in fit("Paint the walls", "Two coats.")
        assert "How should the checkout work" in fit("Build the checkout", "Make it ready to use.")
        assert fit("Fix the login bug", "Never commit secrets. Always run the tests.") == ""
        both = fit("Checkout payment page", "Build the basket, bank transfer, receipts, address lookup, and show prices.")
        assert "How should the checkout work" in both and "$20-40" in both
        assert "$20-40" in prompts.briefing(org, ceo, [{"kind": "message", "text": "What are our prices?"}])
        org.brain[0]["ts"] = None
        assert "- [other] Prices" in fit("Set the prices", "")

        from workforce import chat
        org.chats[ceo.id] = {"msgs": [{"id": "m1", "by": "boss", "text": "What did I say about red?"}]}
        assert "Never use red" in chat.system_prompt(org, ceo)
        await org.stop()
    run(go())


def test_a_short_fact_scores_as_well_as_a_longer_match():
    """Only lessons count as if they had a few words more (least): a fact of one word keeps its whole score."""
    about = {"short": {"teapot"}, "long": {"teapot", "walnut", "counter", "harbour", "spring", "morning", "bench", "lamp", "door"},
             **{f"x{i}": {f"other{i}"} for i in range(8)}}
    fact = {i: s for i, (s, _) in fits(about, {"teapot", "walnut"}, loose=True).items()}
    assert fact["short"] == pytest.approx(math.log(11 / 2)) and fact["short"] > fact["long"] > 0
    lesson = {i: s for i, (s, _) in fits(about, {"teapot", "walnut"}, least=4, loose=True).items()}
    assert lesson["short"] == pytest.approx(fact["short"] / 2) and lesson["long"] == fact["long"]


def test_short_and_long_facts_both_come_with_the_work(tmp_path):
    async def go():
        org, *_ = await _org(tmp_path)
        brain.add(org, "Teapots: blue.")["ts"] = 1
        brain.add(org, "Teapots go beside the walnut counter near the harbour entrance every spring morning, on the low bench.")["ts"] = 2
        for i in range(130):
            brain.add(org, f"Lantern{i}.")["ts"] = 1000 + i
        block = brain.fitting_block(org, "Put the teapots on the walnut counter.", "Teapots")
        assert "Teapots: blue." in block and "walnut counter" in block
        await org.stop()
    run(go())
