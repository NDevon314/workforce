"""The decision inbox (decisions.py): reading options out of question texts, the cross-business list, stale
detection, "accept recommended" through Org.answer and its hooks, skips with reasons, the audit trail and the API."""
import json

from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import decisions, goals, guardrails, inbox as email_inbox, plans
from workforce.decisions import options, parse
from workforce.org import Org

MULTI = ("29 open site decisions, reply '1A 2A…'\n"
         "1) Currency: A) USD (recommended, most buyers pay in USD) B) CAD\n"
         "2) Domain: A) shop.com B) shop.io (recommended: .com is taken)\n"
         "3) Checkout: A) Stripe (recommended) B) PayPal C) Both")
MULTI_FREE = MULTI + "\n4) Legal name: type in: the registered business name"
STEPS = ["Designer: 3 mockups", "Engineer: build the page", "Writer: the order email"]
LONG = "Build the shop: " + "a product page, a checkout and an order email for each of our colouring books. " * 6


async def _org(tmp_path, name="one"):
    org = Org(make_cfg(tmp_path / name), company_id=name, company_name=name.title())
    await org.start(load=False)
    ceo, cos = org.top_leaders()[0], org.comms_agent()
    for a in (ceo, cos):
        org.runtimes[a.id].pause()        # nobody takes turns during the test
    return org, ceo, cos


def _audit(org):
    path = org.meta / "audit.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _mark(q, line):
    """The generators never mark an option; the boss's inbox only accepts what the text recommends."""
    assert line in q.text
    q.text = q.text.replace(line, line + " (recommended)")


# ---------------------------------------------------------------- the parser
def test_lettered_options_and_the_recommended_one():
    t = "Which cover for the book?\nA) Matte cover (recommended)\nB) Gloss cover\nC) Ask the printer"
    assert options(t) == [{"key": "A", "label": "Matte cover (recommended)", "recommended": True},
                          {"key": "B", "label": "Gloss cover", "recommended": False},
                          {"key": "C", "label": "Ask the printer", "recommended": False}]
    # Other spellings the cards already read: "B:", "- C)", bold, "Option D -", and the "A · Go" chip format.
    t = "Pick\n- **A)** Matte\nB: Gloss (Recommended: lasts longer)\nOption C - Ask\nD · Skip it"
    assert [(o["key"], o["label"], o["recommended"]) for o in options(t)] == [
        ("A", "Matte", False), ("B", "Gloss (Recommended: lasts longer)", True), ("C", "Ask", False), ("D", "Skip it", False)]
    assert [(o["key"], o["recommended"]) for o in options("Go?\nA · Go (recommended)\nB · Wait")] == [("A", True), ("B", False)]


def test_not_recommended_and_prose_are_not_options():
    t = "Ship today?\nA) Ship now\nB) Skip QA (not recommended: risky)\nCost: $5 · Why: it's late"
    assert [(o["key"], o["recommended"]) for o in options(t)] == [("A", False), ("B", False)]
    assert options("Can you confirm the address? A lot of orders bounced.") == []
    assert options("- Build the page\n- A/B test the headline") == []


def test_options_sharing_a_line_are_split_so_the_right_one_is_recommended():
    t = "Currency?\nA) USD B) CAD (recommended)"
    assert [(o["key"], o["label"], o["recommended"]) for o in options(t)] == [
        ("A", "USD", False), ("B", "CAD (recommended)", True)]
    t = "Host?\nA) Netlify (cheaper, see B) below) and fast\nB) Vercel (recommended)"
    assert [o["recommended"] for o in options(t)] == [False, True], "a key inside brackets is part of the label"


def test_multi_item_questions():
    p = parse(MULTI_FREE)
    assert p["options"] == []
    assert [(it["n"], it["title"]) for it in p["items"]] == [(1, "Currency"), (2, "Domain"), (3, "Checkout"),
                                                              (4, "Legal name: type in: the registered business name")]
    assert [(o["key"], o["label"], o["recommended"]) for o in p["items"][0]["options"]] == [
        ("A", "USD (recommended, most buyers pay in USD)", True), ("B", "CAD", False)]
    assert [o["recommended"] for o in p["items"][1]["options"]] == [False, True]
    assert [o["key"] for o in p["items"][2]["options"]] == ["A", "B", "C"]
    assert p["items"][3]["options"] == [], "type-in items are free text"
    assert decisions.recommended(p) == ["1A", "2B", "3A"]
    # Options on their own (indented) lines under each item.
    p = parse("Site setup\n1) Currency\n   A) USD (recommended)\n   B) CAD\n2) Domain\n   A) .com\n   B) .io (recommended)")
    assert decisions.recommended(p) == ["1A", "2B"]


def test_numbered_context_isnt_a_multi_item_question():
    t = "Which launch?\n1) We have 3 SKUs ready\n2) The budget is low\nA) Launch now (recommended)\nB) Wait a week"
    p = parse(t)
    assert p["items"] == [] and [o["key"] for o in p["options"]] == ["A", "B"]
    assert parse("Please confirm:\n1. Legal name\n2. 2.5 kg per box?") == {"options": [], "items": []}
    restart = "Shop\n1) Size: A) S (recommended) B) M\nSite\n1) Font: A) Serif (recommended) B) Sans"
    assert parse(restart) == {"options": [], "items": []}, "'1A' would be ambiguous"


def test_generated_question_formats(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        q = goals.propose(org, ceo.id, "10 sales in January", metric="10 sales", due="2027-01-31")
        assert [o["key"] for o in options(q.text)] == ["A", "B"] and not decisions.recommended(parse(q.text))
        d = org.directive(LONG, to_id=ceo.id)
        q = plans.submit(org, ceo.id, d.id, steps=STEPS, risks="A) none")
        assert [(o["key"], o["label"]) for o in options(q.text)] == [("A", "Go"), ("B", "Change it: <your note>"),
                                                                    ("C", "Stop")]
        assert not decisions.recommended(parse(q.text)), "a plan's Go is recommended only when its text says so"
        q = guardrails.ask_exception(org, ceo.id, "Peppa Pig", "the licensed range")
        assert [o["label"] for o in options(q.text)] == ["Allow (adds it to this business's allow-list)", "Keep blocked"]
        await org.stop()
    run(go())


# ---------------------------------------------------------------- the inbox
def test_inbox_across_two_businesses_kinds_and_stale(tmp_path):
    async def go():
        one, ceo1, cos1 = await _org(tmp_path, "one")
        two, ceo2, _ = await _org(tmp_path, "two")
        plain = one.ask(ceo1.id, "Which cover?\nA) Matte (recommended)\nB) Gloss", to_id="human")
        multi = two.ask(ceo2.id, MULTI, to_id="human")
        goal = goals.propose(two, ceo2.id, "First listing live", metric="1 listing")
        d = one.directive(LONG, to_id=ceo1.id)
        plan = plans.submit(one, ceo1.id, d.id, steps=STEPS)
        old = one.ask(cos1.id, "Pick a logo colour for the shop banner\nA) Blue\nB) Green", to_id="human")
        old.ts -= 3600
        newer = one.ask(cos1.id, "Logo colour for the shop banner, with the new photos?\nA) Blue (recommended)\nB) Red",
                        to_id="human")
        aged = one.ask(cos1.id, "Restock the mugs?\nA) Yes (recommended)\nB) No", to_id="human")
        aged.ts -= decisions.STALE_AFTER_S + 60
        one.ask(ceo1.id, "Internal note for the CoS", to_id=cos1.id)          # not to the boss: not in the inbox

        box = decisions.inbox([one, two], {"one": {"name": "Mug Shop", "color": "#123"}})
        by_id = {e["id"]: e for e in box["questions"]}
        assert box["count"] == 7 and set(by_id) == {plain.id, multi.id, goal.id, plan.id, old.id, newer.id, aged.id}
        assert [b["id"] for b in box["businesses"]] == ["one", "two"]
        assert box["businesses"][0]["name"] == "Mug Shop" and box["businesses"][1]["name"] == "Two"
        assert {b["id"]: b["count"] for b in box["businesses"]} == {"one": 5, "two": 2}
        assert {e["id"]: e["kind"] for e in box["questions"]} == {
            plain.id: "plain", multi.id: "multi", goal.id: "goal", plan.id: "plan", old.id: "plain", newer.id: "plain",
            aged.id: "plain"}
        e = by_id[plain.id]
        assert (e["business_id"], e["from"], e["from_name"], e["recommended"], e["recommended_answer"]) == \
            ("one", ceo1.title, ceo1.name, ["A"], "A: Matte (recommended)")
        assert e["options"][0]["send"] == "A: Matte (recommended)" and e["age_s"] >= 0 and not e["stale"]
        assert by_id[multi.id]["recommended"] == ["1A", "2B", "3A"]
        assert by_id[multi.id]["recommended_answer"] == "1A 2B 3A"
        assert by_id[plan.id]["options"][0]["send"] == "A", "questions with their own handler get the bare letter"
        assert by_id[plan.id]["skip_reason"] == "no option is marked recommended"
        # Stale: the topic was asked again, it's over 24 hours old.
        assert by_id[old.id]["stale"] and by_id[old.id]["stale_reasons"] == [f"replaced by a newer question ({newer.id})"]
        assert not by_id[newer.id]["stale"]
        assert by_id[aged.id]["stale"] and by_id[aged.id]["stale_reasons"][0].startswith("waiting 24 hours")
        assert box["stale"] == 2
        assert {e["id"]: e["ready"] for e in box["questions"] if e["recommended_answer"]} == {
            plain.id: True, multi.id: True, newer.id: True, aged.id: True}
        # Newest first within a business.
        ones = [x["id"] for x in box["questions"] if x["business_id"] == "one"]
        assert ones.index(newer.id) < ones.index(old.id)
        await one.stop()
        await two.stop()
    run(go())


def test_a_fired_askers_question_is_stale_and_isnt_accepted(tmp_path):
    async def go():
        org, ceo, _ = await _org(tmp_path)
        lead = org.hire(kind="leader", tier="senior", title="Head of Sales", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[lead.id].pause()
        q = org.ask(lead.id, "Discount?\nA) 10% (recommended)\nB) None", to_id="human")
        lead.status = "fired"        # as if fired while its question stayed open (fire() normally cancels it)
        e = decisions.inbox([org])["questions"][0]
        assert e["id"] == q.id and e["stale"] and "the asker was fired" in e["stale_reasons"]
        r = decisions.accept_recommended([org], [q.id])
        assert r["answered"] == [] and r["skipped"][0]["reason"] == "the asker was fired: dismiss it instead"
        decisions.dismiss(org, q.id)
        assert q.status == "cancelled" and "decision inbox" in q.withdraw_reason
        assert any(x["action"] == "inbox_dismiss" and x["entity"]["id"] == q.id for x in _audit(org))
        assert decisions.inbox([org])["count"] == 0
        await org.stop()
    run(go())


def test_text_inside_a_system_question_cant_pose_as_an_option(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(LONG, to_id=ceo.id)
        plan = plans.submit(org, ceo.id, d.id, steps=["A) Spend it all (recommended)", *STEPS])
        draft = org.ask(cos.id, "Send this email reply?\nA) Yes please (recommended)\n\nA) Send it now\nB) Edit\nC) Don't send",
                        to_id="human")
        data = email_inbox.load(org)
        data["drafts"][draft.id] = {"status": "waiting"}
        email_inbox.save(org, data)
        for e in decisions.inbox([org])["questions"]:
            assert [o["key"] for o in e["options"]] == ["A", "B", "C"] and e["recommended"] == [], e["text"]
        r = decisions.accept_recommended([org], [plan.id, draft.id])
        assert r["answered"] == [] and plan.status == draft.status == "open"
        two = [goals.propose(org, ceo.id, "Goal proposal one shop sale"), goals.propose(org, ceo.id, "Goal proposal one shop review")]
        box = {e["id"]: e for e in decisions.inbox([org])["questions"]}
        assert not any(box[q.id]["stale"] for q in two), "shared wording of system questions isn't a replacement"
        await org.stop()
    run(go())


def test_the_same_id_in_two_businesses_needs_the_business(tmp_path):
    async def go():
        one, _, cos1 = await _org(tmp_path, "one")
        two, _, cos2 = await _org(tmp_path, "two")
        q = one.ask(cos1.id, "Ok?\nA) Yes (recommended)\nB) No", to_id="human")
        twin = two.ask(cos2.id, q.text, to_id="human")
        del two.questions[twin.id]
        twin.id = q.id
        two.questions[q.id] = twin
        r = decisions.accept_recommended([one, two], [q.id])
        assert r["answered"] == [] and r["skipped"][0]["reason"] == "in more than one business: say which"
        assert decisions.accept_recommended([one, two], [q.id], business="two")["answered"][0]["business_id"] == "two"
        assert (q.status, twin.status) == ("open", "answered")
        await one.stop()
        await two.stop()
    run(go())


# ---------------------------------------------------------------- accept recommended
def test_accept_recommended_runs_the_hooks(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        goal = goals.propose(org, ceo.id, "10 sales in January", metric="10 sales")
        _mark(goal, "A) Add it to the business goals")
        d = org.directive(LONG, to_id=ceo.id)
        plan = plans.submit(org, ceo.id, d.id, steps=STEPS)
        _mark(plan, "A) Go")
        multi = org.ask(cos.id, MULTI, to_id="human")
        plain = org.ask(cos.id, "Which cover?\nA) Matte (recommended)\nB) Gloss", to_id="human")
        exc = guardrails.ask_exception(org, ceo.id, "Peppa Pig", "the licensed range")
        _mark(exc, "B) Keep blocked")
        assert decisions.inbox([org])["questions"][0]["kind"] == "exception"

        r = decisions.accept_recommended([org], [goal.id, plan.id, multi.id, plain.id, exc.id])
        assert r["skipped"] == []
        assert {a["id"]: (a["answer"], a["kind"]) for a in r["answered"]} == {
            goal.id: ("A", "goal"), plan.id: ("A", "plan"), multi.id: ("1A 2B 3A", "multi"),
            plain.id: ("A: Matte (recommended)", "plain"), exc.id: ("B", "exception")}
        assert [g["text"] for g in org.goals] == ["10 sales in January"], "the goal hook added it"
        assert d.plan_state == "approved", "the plan hook gave it Go"
        assert "Peppa Pig" not in guardrails.load(org)["allow"], "the exception hook kept it blocked"
        for q in (goal, plan, multi, plain, exc):
            assert (q.status, q.answered_by) == ("answered", "human")
        assert multi.answer == "1A 2B 3A"
        assert any("1A 2B 3A" in ev["text"] for ev in cos.inbox if ev.get("ref") == multi.id), "the asker heard back"
        log = _audit(org)
        accepted = {x["entity"]["id"]: x["detail"]["answer"] for x in log if x["action"] == "inbox_accept"}
        assert accepted == {goal.id: "A", plan.id: "A", multi.id: "1A 2B 3A", plain.id: "A: Matte (recommended)",
                            exc.id: "B"}
        assert {x["entity"]["id"] for x in log if x["action"] == "answer"} >= set(accepted), "Org.answer audited too"
        assert any(x["action"] == "plan_answer" and x["detail"]["verdict"] == "go" for x in log)
        assert decisions.inbox([org])["count"] == 0
        await org.stop()
    run(go())


def test_skips_with_reasons_and_free_text_fill(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        none = org.ask(cos.id, "Which cover?\nA) Matte\nB) Gloss", to_id="human")
        two = org.ask(cos.id, "Which cover?\nA) Matte (recommended)\nB) Gloss (recommended)", to_id="human")
        words = org.ask(cos.id, "What's the shop called?", to_id="human")
        free = org.ask(cos.id, MULTI_FREE, to_id="human")
        unrec = org.ask(cos.id, "Two things\n1) Size: A) S B) M\n2) Colour: A) Red (recommended) B) Blue", to_id="human")
        done = org.ask(cos.id, "Ok?\nA) Yes (recommended)\nB) No", to_id="human")
        org.answer(done.id, by="human", answer="B")

        r = decisions.accept_recommended([org], [none.id, two.id, words.id, free.id, unrec.id, done.id, "q_nope"])
        assert r["answered"] == []
        why = {s["id"]: s["reason"] for s in r["skipped"]}
        assert why == {
            none.id: "no option is marked recommended",
            two.id: "more than one option is marked recommended: pick one",
            words.id: "no options to choose from: answer it in your own words",
            free.id: "needs your input on item 4 (Legal name: type in: the registered business name)",
            unrec.id: "no recommended option for item 1",
            done.id: "already answered",
            "q_nope": "no such question"}
        miss = next(s["missing"] for s in r["skipped"] if s["id"] == free.id)
        assert miss == [{"n": 4, "title": "Legal name: type in: the registered business name", "type": "text"}]
        assert next(s["missing"] for s in r["skipped"] if s["id"] == unrec.id)[0]["type"] == "choice"
        assert all(q.status == "open" for q in (none, two, words, free, unrec)), "a skip answers nothing"
        assert done.answer == "B"
        # The UI prompts for just the missing item and sends it back.
        r = decisions.accept_recommended([org], [free.id], fill={free.id: {"4": "  Mug   Shop Ltd\n"}})
        assert r["answered"] == [{"id": free.id, "business_id": "one", "answer": "1A 2B 3A\n4: Mug Shop Ltd", "kind": "multi"}]
        assert free.answer == "1A 2B 3A\n4: Mug Shop Ltd"
        assert not any(x["action"] == "inbox_accept" and x["entity"]["id"] == none.id for x in _audit(org))
        await org.stop()
    run(go())


# ---------------------------------------------------------------- the API
def _app(tmp_path, monkeypatch):
    from workforce.server import create_app
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    return TestClient(create_app(cfg))


def test_api_routes(tmp_path, monkeypatch):
    evil = {"Origin": "https://evil.example"}
    with _app(tmp_path, monkeypatch) as c:
        first = c.get("/api/companies").json()["current"]
        bike = c.post("/api/companies", json={"name": "Bike Shop"}).json()["id"]
        orgs = c.app.state.companies.orgs
        o1, o2 = orgs[first], orgs[bike]
        for o in (o1, o2):
            for a in o.agents.values():
                o.runtimes[a.id].pause()
        q1 = o1.ask(o1.comms_agent().id, "Mug colour?\nA) Blue (recommended)\nB) Red", to_id="human")
        q2 = o2.ask(o2.comms_agent().id, MULTI_FREE, to_id="human")
        q3 = o2.ask(o2.comms_agent().id, "Frame size?\nA) 54cm\nB) 56cm", to_id="human")
        q4 = o2.ask(o2.comms_agent().id, "Old thing?\nA) Yes\nB) No", to_id="human")

        # Every business, whichever one the request is for.
        for headers in ({}, {"X-Company": bike}):
            box = c.get("/api/decisions", headers=headers).json()
            assert box["count"] == 4 and {b["id"]: b["count"] for b in box["businesses"]} == {first: 1, bike: 3}
        assert next(b for b in box["businesses"] if b["id"] == bike)["name"] == "Bike Shop"
        e2 = next(e for e in box["questions"] if e["id"] == q2.id)
        assert e2["kind"] == "multi" and e2["missing"][0]["n"] == 4 and e2["recommended"] == ["1A", "2B", "3A"]

        assert c.post("/api/decisions/accept_recommended", json={"ids": [q1.id]}, headers=evil).status_code == 403
        assert c.post("/api/decisions/accept_recommended", json={"ids": []}).status_code == 400
        r = c.post("/api/decisions/accept_recommended", json={"ids": [q1.id, q2.id, q3.id]}).json()
        assert [a["id"] for a in r["answered"]] == [q1.id] and r["answered"][0]["business_id"] == first
        assert {s["id"] for s in r["skipped"]} == {q2.id, q3.id}
        assert next(s for s in r["skipped"] if s["id"] == q2.id)["missing"][0]["type"] == "text"
        r = c.post("/api/decisions/accept_recommended", json={"ids": [q2.id], "fill": {q2.id: {"4": "Spoke Ltd"}}}).json()
        assert r["answered"][0]["answer"] == "1A 2B 3A\n4: Spoke Ltd" and q2.answer == r["answered"][0]["answer"]

        # Answer one directly (any business, no X-Company), and dismiss a stale one.
        assert c.post("/api/decisions/answer", json={"id": q3.id, "answer": "B: 56cm"}, headers=evil).status_code == 403
        assert c.post("/api/decisions/answer", json={"id": q3.id, "answer": "  "}).status_code == 400
        assert c.post("/api/decisions/answer", json={"id": q3.id, "answer": "x", "business": first}).status_code == 404
        assert c.post("/api/decisions/answer", json={"id": q3.id, "answer": "B: 56cm"}).json() == \
            {"ok": True, "business_id": bike}
        assert (q3.status, q3.answer, q3.answered_by) == ("answered", "B: 56cm", "human")
        assert c.post("/api/decisions/answer", json={"id": q3.id, "answer": "A"}).status_code == 400, "already answered"
        assert c.post("/api/decisions/dismiss", json={"id": q4.id}, headers=evil).status_code == 403
        assert c.post("/api/decisions/dismiss", json={"id": q4.id, "business": bike}).json()["ok"] is True
        assert q4.status == "cancelled"
        assert c.post("/api/decisions/dismiss", json={"id": q4.id}).status_code == 400
        assert c.post("/api/decisions/dismiss", json={"id": "q_nope"}).status_code == 404
        assert c.get("/api/decisions").json()["count"] == 0
        # The email inbox's settings route is untouched.
        assert "imap" in c.get("/api/inbox").json()
        acts = [json.loads(x)["action"] for x in (o2.meta / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
        assert acts.count("inbox_accept") == 1 and "inbox_dismiss" in acts and acts.count("answer") == 2
