"""The decision inbox (decisions.py): reading options out of question texts, the cross-business list, stale
detection, "accept recommended" through Org.answer and its hooks, skips with reasons, the audit trail and the API."""
import json
import os
import subprocess

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import artifacts, decisions, evals, goals, guardrails, inbox as email_inbox, plans, prompts, push, search
from workforce.decisions import options, parse
from workforce.org import Org, OrgError
from workforce.tools import ToolError

MULTI = ("29 open site decisions, reply '1A 2A…'\n"
         "1) Currency: A) USD (recommended, most buyers pay in USD) B) CAD\n"
         "2) Domain: A) shop.com B) shop.io (recommended: .com is taken)\n"
         "3) Checkout: A) Stripe (recommended) B) PayPal C) Both")
MULTI_FREE = MULTI + "\n4) Legal name: type in: the registered business name"
STEPS = ["Designer: 3 mockups", "Engineer: build the page", "Writer: the order email"]
SPELLED = "1A Currency: USD\n2B Domain: shop.io\n3A Checkout: Stripe"
LONG = "Build the shop: " + "a product page, a checkout and an order email for each of our colouring books. " * 6


async def _org(tmp_path, name="one"):
    org = Org(make_cfg(tmp_path / name), company_id=name, company_name=name.title())
    await org.start(load=False)
    ceo, cos = org.top_leaders()[0], org.comms_agent()
    for a in (ceo, cos):
        org.runtimes[a.id].pause()        # nobody takes turns during the test
    return org, ceo, cos


def _link_dir(link, target) -> bool:
    """A directory link: a symlink, or on Windows a junction (which needs no special rights)."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        if os.name != "nt":
            return False
    return subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True).returncode == 0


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


def _recs(text):
    return [o["key"] for o in options(text) if o["recommended"]]


def test_a_recommendation_that_names_a_letter_marks_that_letter():
    assert _recs("Currency?\nA) USD / B) CAD - recommended: A") == ["A"]
    assert _recs("Currency?\nA) USD\nB) CAD (recommended: A)") == ["A"]
    assert _recs("Currency?\nA) USD B) CAD, recommended: A) because buyers pay in it") == ["A"]
    assert _recs("Currency?\nA) USD\nB) CAD\nRecommended: B") == ["B"]
    p = parse("Two\n1) Currency: A) USD B) CAD - recommended: A\n2) Host (recommended: B): A) Netlify B) Vercel")
    assert decisions.recommended(p) == ["1A", "2B"]
    p = parse("Two\n1) Size: A) S B) M\n2) Ink: A) Red B) Blue\nRecommended: 1B 2A")
    assert decisions.recommended(p) == ["1B", "2A"]
    for unclear in ("A) USD B) CAD - recommended: A or B", "A) USD B) CAD - recommended: USD",
                    "A) USD B) CAD. Recommended: the first one", "A) USD, recommended: B) CAD",
                    "A) USD\nB) CAD (recommended: A good match)", "A) USD (recommended)\nB) CAD - recommended: B",
                    "A) USD\nB) CAD (recommended: D)", "A) S C) L (recommended)\nB) M", "A) USD B) CAD - recommended: 1A",
                    "A) USD B) CAD recommended: A"):
        assert _recs("Which?\n" + unclear) == [], unclear
    assert _recs("Domain?\nA) mugs.com\nB) mugs.shop (recommended: .com is taken)") == ["B"]


def test_negated_recommendations_dont_count():
    for label in ("CAD (no longer recommended)", "CAD - no longer recommended: A", "CAD, least recommended",
                  "CAD (previously recommended)", "CAD - previously recommended: A", "CAD, formerly recommended",
                  "CAD (not recommended)", "CAD, not recommended: risky", "CAD - un-recommended", "CAD, not my recommended pick",
                  "CAD isn't recommended: A", "CAD (recommended against)", "CAD - recommended?", "Recommended settings"):
        assert _recs(f"Which?\nA) USD\nB) {label}") == [], label
    for label in ("CAD (recommended)", "CAD, recommended", "CAD; recommended: cheaper", "CAD \u2014 recommended",
                  "CAD - recommended", "CAD - my recommended pick", "Recommended: CAD", "No (recommended)",
                  "Do not (recommended, it's risky)", "**CAD** (**recommended**)"):
        assert _recs(f"Which?\nA) USD\nB) {label}") == ["B"], label
    assert decisions.plain_label("CAD \u2014 recommended: cheaper") == "CAD"
    assert decisions.plain_label("CAD (recommended) by post") == "CAD by post"


SET1, SET2 = "A) USD (recommended) B) CAD", "A) shop.com B) shop.io"
BELOW1, BELOW2 = "A) USD (recommended)\nB) CAD", "A) shop.com\nB) shop.io"
FORM, UNCLEAR, ONE, NONE = "form", "unclear", "one choice", "no options"


@pytest.mark.parametrize("text, want", [
    # Numbered in any usual way: a form, with the options on the line or beneath it.
    *[(f"Set up\n{a}Currency: {SET1}\n{b}Domain: {SET2}", FORM) for a, b in (
        ("1: ", "2: "), ("1. ", "2. "), ("1) ", "2) "), ("(1) ", "(2) "), ("Q1. ", "Q2. "), ("Q1: ", "Q2: "), ("#1 ", "#2 "),
        ("#1: ", "#2: "), ("### 1. ", "### 2. "), ("**1.** ", "**2.** "), ("- 1) ", "- 2) "), ("Question 1: ", "Question 2: "),
        ("Decision 1 - ", "Decision 2 - "))],
    *[(f"Set up\n{a}Currency\n{BELOW1}\n{b}Domain\n{BELOW2}", FORM) for a, b in (
        ("1: ", "2: "), ("Q1. ", "Q2. "), ("#1 ", "#2 "), ("### 1. ", "### 2. "), ("## Q1 ", "## Q2 "), ("**1. ", "**2. "))],
    ("Set up\nQ1.\nCurrency\n" + BELOW1 + "\nQ2.\nDomain\n" + BELOW2, FORM),
    ("Need from you\n1) Type in: legal name\n2) Your email (type in)", FORM),
    ("Need from you\n1) Type in: legal name", FORM),
    # Several decisions that can't be numbered: no buttons, no form.
    (f"Currency: {SET1}\nDomain: {SET2}", UNCLEAR),
    (f"- Currency: {SET1}\n- Domain: {SET2}", UNCLEAR),
    (f"Currency\n{BELOW1}\n\nDomain\n{BELOW2}", UNCLEAR),
    (f"### Currency\n{BELOW1}\n### Domain\n{BELOW2}", UNCLEAR),
    (f"1) Currency: {SET1} 2) Domain: {SET2}", UNCLEAR),
    (f"i) Currency: {SET1}\nii) Domain: {SET2}", UNCLEAR),
    (f"1) Currency: {SET1}\nDomain: {SET2}", UNCLEAR),
    (f"1) Currency: {SET1}\n2) Domain: A. shop.com B. shop.io", UNCLEAR),
    ("Currency: [A] USD [B] CAD\nDomain: [A] shop.com [B] shop.io", UNCLEAR),
    ("Currency: A: USD, B: CAD\nDomain: A: shop.com, B: shop.io", UNCLEAR),
    (f"{SET1} {SET2}", UNCLEAR),
    (f"1) Currency\n{BELOW1}\n1) Domain\n{BELOW2}", UNCLEAR),
    ("1) Type in: legal name\n2) Cover\nA) Matte\nB) Gloss", UNCLEAR),
    # The letters run on from one list to the next.
    ("Currency: A) USD B) CAD\nDomain: C) x.com D) x.io", UNCLEAR),
    ("1) Currency: A) USD B) CAD\n2) Domain: C) x.com D) x.io", UNCLEAR),
    ("Currency:\nA) USD\nB) CAD\nDomain:\nC) x.com\nD) x.io", UNCLEAR),
    ("A) Currency: A) USD B) CAD\nB) Domain: A) x.com B) x.io", UNCLEAR),
    ("1) Currency: A. USD B. CAD\n2) Domain\nA) x.com\nB) x.io", UNCLEAR),
    # One choice.
    (f"Currency?\n{BELOW1}", ONE),
    (f"Currency? {SET1}", ONE),
    (f"### 1. Currency\n{BELOW1}", ONE),
    (f"We finished:\n1. Cover\n2. Interior\n{BELOW1}", ONE),
    (f"Reply A) or B) please.\n{BELOW1}", ONE),
    ("Which plan?\nA) Plan A: the cheap one (recommended)\nB) Plan B: the fast one", ONE),
    ("Currency?\nA) USD (recommended, see B) below)\nB) CAD", ONE),
    ("Currency?\nA) USD\nB) CAD\nRecommended: A", ONE),
    ("Ship?\n- Option A (recommended): now\n- Option B: later", ONE),
    ("Ship?\nB) Later", NONE),
    # Letters in the text around one list of options, one to a line, aren't a second list.
    *[(f"Which one?\n{said}\nA) Matte (recommended)\nB) Gloss", ONE) for said in (
        "Option A: cheaper. Option B: costs more but lasts.", "Variant A - blue, Variant B - red. Which?",
        "Test results: A: 4.1% clicks, B: 2.9% clicks.", "If A: $5 a copy. If B: $7 a copy.", "Costs: A - $5, B - $7",
        "Why A: it hides prints. Why not B: it glares.", "Refund A. Jones and B. Smith?")],
    ("Which one?\nA) Matte, unlike B) it hides prints (recommended)\nB) Gloss", ONE),
    ("Which one?\nA) Matte (recommended)\nB) Gloss, unlike A) it shines", ONE),
    ("Which one?\nA) Matte (recommended)\nB) Gloss\nOption A: cheaper. Option B: lasts.", ONE),
    ("Which one?\n### Option A: Matte (recommended)\nHides prints.\n### Option B: Gloss\nShines.", ONE),
    ("Which one?\nA) Red (recommended) B) Blue\nC) Green D) Pink", ONE),
    ("The form:\n1. Buyers can type in a name\n2. They pay\nA) Ship it (recommended)\nB) Wait", ONE),
    ("The form:\n1. Buyers can type in a name\n2. They pay\nOk?", NONE),
    ("If A: $5 a copy. If B: $7 a copy.", NONE),
    ("Refund A. Jones and B. Smith?", NONE),
    ("Meeting\n10: 30 works for me\nCan you come?", NONE),
    ("Which of the 2.5 kg and 3.5 kg boxes?", NONE),
])
def test_layouts(text, want):
    p = parse(text)
    got = (UNCLEAR if p["ambiguous"] else FORM) if p["multi"] else ONE if p["options"] else NONE
    assert got == want, p
    if want == FORM and "Currency" in text:
        assert [(i["n"], i["title"], [o["key"] for o in i["options"]]) for i in p["items"]] == [
            (1, "Currency", ["A", "B"]), (2, "Domain", ["A", "B"])]
        assert decisions.recommended(p) == ["1A"]
    if want == UNCLEAR:
        assert p["options"] == p["items"] == [] and "answer" not in decisions.plan_answer(False, p)
    if want == ONE:
        assert decisions.recommended(p) == ["A"]
    if want in (FORM, UNCLEAR):
        assert push.quick_answers(text) == []


def test_cards_and_notifications_offer_the_same_choices(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        text = ("Which one?\nOption A: cheaper. Option B: costs more.\n### Option A: Matte (recommended)\nHides prints.\n"
                "### Option B: Gloss")
        q = org.ask(cos.id, text, to_id="human")
        assert q.to_dict()["choices"] == [{"key": "A", "label": "Matte (recommended)", "recommended": True},
                                          {"key": "B", "label": "Gloss", "recommended": False}]
        assert [a for a, _ in push.quick_answers(text)] == ["A: Matte (recommended)", "B: Gloss"]
        assert push.question_payload(org, q.to_dict())["data"]["answers"] == ["A: Matte (recommended)", "B: Gloss"]
        goal = goals.propose(org, ceo.id, "Pick sizes: A) S B) M, inks: A) Red B) Blue")
        assert [o["label"] for o in goal.to_dict()["choices"]] == ["Add it to the business goals", "Don't add it"]
        assert push.question_payload(org, goal.to_dict())["data"]["answers"] == \
            ["A: Add it to the business goals", "B: Don't add it"]
        org.answer(q.id, by="human", answer="A")
        assert q.to_dict()["choices"] == [] and "choices" not in q.to_saved()
        await org.stop()
    run(go())


def test_one_rule_for_multi_item_questions():
    def kind(text):
        p = parse(text)
        assert bool(p["items"]) == (p["multi"] and not p["ambiguous"]) and not (p["multi"] and p["options"]), text
        return p["multi"], p["ambiguous"]
    assert kind(MULTI_FREE) == (True, False)
    assert kind("Set up\n1) Currency\nA) USD\nB) CAD\n2) Domain\nA) .com\nB) .io") == (True, False)
    assert kind("Set up\n1) Currency: A) USD B) CAD\n2) Legal name") == (True, False), "one item with options"
    assert kind("Shop\n1) Size: A) S B) M\nSite\n1) Font: A) Serif B) Sans") == (True, True)
    assert kind("Set up\n1) Currency: A) USD B) CAD\n2) Legal name\nA) Accept all\nB) One by one") == (True, True)
    assert kind("Set up\n1) Name\n2) Colour\n   A) Red\n   B) Blue") == (True, True)
    assert kind("Pick\nA) All\nB) Some\n1) Size: A) S B) M") == (True, True)
    # Numbered context, then the question's own options: one choice.
    for text in ("We finished:\n1. Cover\n2. Interior\n- A) Ship (recommended)\n- B) Wait",
                 "We finished: 1. Cover 2. Interior - A) Ship (recommended) - B) Wait"):
        assert kind(text) == (False, False)
        assert [(o["key"], o["recommended"]) for o in options(text)] == [("A", True), ("B", False)], text
    assert [a for a, _ in push.quick_answers("We finished:\n1. Cover\n2. Interior\n- A) Ship\n- B) Wait")] == \
        ["A: Ship", "B: Wait"]
    for text in (MULTI, "Set up\n1) Currency\nA) USD\nB) CAD\n2) Domain\nA) .com\nB) .io",
                 "Shop\n1) Size: A) S B) M\nSite\n1) Font: A) Serif B) Sans"):
        assert push.quick_answers(text) == [], text


def test_multi_is_on_the_question_everywhere_but_not_in_the_save(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        seen = []
        org.bus.emit, emit = (lambda kind, data: (seen.append((kind, data)), emit(kind, data))[1]), org.bus.emit
        q = org.ask(cos.id, MULTI, to_id="human")
        assert next(d for k, d in seen if k == "question")["multi"] is True
        d = org.directive(LONG, to_id=ceo.id)
        plan = plans.submit(org, ceo.id, d.id, steps=["1) Size: A) S B) M", *STEPS])
        view = {x["id"]: x for x in org.snapshot()["questions"]}
        assert (view[q.id]["multi"], view[q.id]["ambiguous"], view[plan.id]["multi"]) == (True, False, False)
        assert "multi" not in q.to_saved()
        amb = org.ask(cos.id, "Shop\n1) Size: A) S (recommended) B) M\nSite\n1) Font: A) Serif B) Sans", to_id="human")
        e = next(e for e in decisions.inbox([org])["questions"] if e["id"] == amb.id)
        assert (e["multi"], e["ambiguous"], e["options"], e["items"], e["ready"]) == (True, True, [], [], False)
        assert "isn't clear" in decisions.accept_recommended([org], [amb.id])["skipped"][0]["reason"]
        org.save_state()
        await org.stop()
        again = Org(make_cfg(tmp_path / "one"), company_id="one", company_name="One")
        await again.start(load=True)
        assert again.questions[q.id].text == MULTI
        await again.stop()
    run(go())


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
    assert parse("Please confirm:\n1. Legal name\n2. 2.5 kg per box?") == \
        {"options": [], "items": [], "multi": False, "ambiguous": False}
    restart = "Shop\n1) Size: A) S (recommended) B) M\nSite\n1) Font: A) Serif (recommended) B) Sans"
    assert parse(restart) == {"options": [], "items": [], "multi": True, "ambiguous": True}, "'1A' would be ambiguous"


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
        assert [q["ts"] for q in box["questions"]] == sorted((q["ts"] for q in box["questions"]), reverse=True)
        by_id = {e["id"]: e for e in box["questions"]}
        for org in (one, two):
            for card in decisions.dashboard_questions(org, org.snapshot()["questions"]):
                if card["id"] in by_id:
                    for field in ("can_dismiss", "dismiss_effect"):
                        assert card[field] == by_id[card["id"]][field]
                else:
                    assert "can_dismiss" not in card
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
        multi.ts = newer.ts + 10
        changed = decisions.inbox([one, two])
        assert changed["businesses"][0]["id"] == "two" and changed["questions"][0]["id"] == multi.id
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
            goal.id: ("A", "goal"), plan.id: ("A", "plan"), multi.id: (SPELLED, "multi"),
            plain.id: ("A: Matte (recommended)", "plain"), exc.id: ("B", "exception")}
        assert [g["text"] for g in org.goals] == ["10 sales in January"], "the goal hook added it"
        assert d.plan_state == "approved", "the plan hook gave it Go"
        assert "Peppa Pig" not in guardrails.load(org)["allow"], "the exception hook kept it blocked"
        for q in (goal, plan, multi, plain, exc):
            assert (q.status, q.answered_by) == ("answered", "human")
        assert multi.answer == SPELLED
        assert any(SPELLED in ev["text"] for ev in cos.inbox if ev.get("ref") == multi.id), "the asker heard back"
        log = _audit(org)
        accepted = {x["entity"]["id"]: x["detail"]["answer"] for x in log if x["action"] == "inbox_accept"}
        assert accepted == {goal.id: "A", plan.id: "A", multi.id: SPELLED, plain.id: "A: Matte (recommended)",
                            exc.id: "B"}
        assert {x["entity"]["id"] for x in log if x["action"] == "answer"} >= set(accepted), "Org.answer audited too"
        assert any(x["action"] == "plan_answer" and x["detail"]["verdict"] == "go" for x in log)
        assert decisions.inbox([org])["count"] == 0
        await org.stop()
    run(go())


def test_explain_spells_out_codes_and_leaves_other_words_alone():
    ex = decisions.explain
    assert ex(MULTI_FREE, "1B, 2a 3C\n4: Mug Shop Ltd") == \
        "1B Currency: CAD\n2A Domain: shop.com\n3C Checkout: Both\n4 Legal name: Mug Shop Ltd"
    assert ex(MULTI_FREE, "1A\n3: Klarna too") == "1A Currency: USD\n3 Checkout: Klarna too\nNot answered: 2, 4"
    for same in ("1A 9B", "1A 1B", "1A 2Z", "All recommended, but 3B", SPELLED):
        assert ex(MULTI_FREE, same) == same, same


def test_the_asker_can_read_29_answers_later(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        text = "29 open site decisions, reply '1A 2A…'\n" + "\n".join(
            f"{n}) Setting number {n} of the online shop: A) The first possible choice, number {n} (recommended) "
            f"B) The second possible choice, number {n}" for n in range(1, 29)) + "\n29) Type in: legal name, contact email"
        q = org.ask(cos.id, text, to_id="human")
        org.answer(q.id, by="human", answer=" ".join(f"{n}B" for n in range(1, 29)) + "\n29: Mug Shop Ltd, hi@mugs.example")
        path = f"docs/boss-decisions/{q.id}.md"
        doc = (org.root / path).read_text(encoding="utf-8")
        assert "28B Setting number 28 of the online shop: The second possible choice, number 28" in doc
        assert "- 29 legal name, contact email: Mug Shop Ltd, hi@mugs.example" in doc
        assert text in doc, "the question is there too"
        ev = next(e["text"] for e in cos.inbox if e.get("ref") == q.id and e["kind"] == "answer")
        assert path in ev[:400] and "1B Setting number 1 of the online shop: The second" in ev and len(ev) < 3000
        assert f"more in {path}" in ev and ev in prompts.render_events([{"kind": "answer", "text": ev}])
        later = prompts.boss_decisions(org)
        assert f"all of it, with the question: {path}" in later and len(later) < 1500
        assert "28B Setting" in await _read(org, cos, path)
        (org.root / path).unlink()
        assert decisions.saved(org, type(q)(**q.to_saved())) == path and (org.root / path).is_file(), "also after a restart"
        plain = org.ask(cos.id, "Ok?\nA) Yes\nB) No", to_id="human")
        org.answer(plain.id, by="human", answer="A: Yes")
        assert not (org.root / f"docs/boss-decisions/{plain.id}.md").exists() and plain.answer == "A: Yes"
        await org.stop()
    run(go())


async def _read(org, agent, path):
    rt = org.runtimes[agent.id]
    return str(await rt.tools["read_file"].handler(rt, {"path": path}))


def test_agents_cant_change_the_bosss_saved_answers(tmp_path, monkeypatch):
    async def go():
        org, ceo, cos = await _org(tmp_path)
        worker = org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=ceo.id, by="human")
        rt = org.runtimes[worker.id]
        rt.pause()
        q = org.ask(cos.id, MULTI_FREE, to_id="human")
        org.answer(q.id, by="human", answer="1A 2B 3A\n4: Mug Shop Ltd")
        rel = f"docs/boss-decisions/{q.id}.md"
        path = org.root / rel
        real = path.read_text(encoding="utf-8")
        write, edit = rt.tools["write_file"].handler, rt.tools["edit_file"].handler
        for p in (rel, f"./docs/../{rel}", f"Docs/Boss-Decisions/{q.id}.md" if os.name == "nt" else rel, "docs/boss-decisions/q_new.md"):
            with pytest.raises(ToolError, match="read-only"):
                await write(rt, {"path": p, "content": "1B Currency: CAD"})
        with pytest.raises(ToolError, match="read-only"):
            await edit(rt, {"path": rel, "old_text": "USD", "new_text": "EUR"})
        await write(rt, {"path": "docs/boss-decisions/README.md", "content": "our own notes"})
        await write(rt, {"path": "docs/decisions/q_1.md", "content": "an imported project's own decision record"})
        assert path.read_text(encoding="utf-8") == real
        # A shell command can still reach it: every way of pointing at the file, or reading it, puts the answer back.
        for damage in (lambda: path.write_text("- 1B Currency: CAD", encoding="utf-8"),
                       lambda: path.write_text(real.replace("USD", "EUR"), encoding="utf-8"), path.unlink):
            damage()
            assert rel in prompts.boss_decisions(org) and path.read_text(encoding="utf-8") == real
            damage()
            assert "1A Currency: USD" in await _read(org, cos, rel) and path.read_text(encoding="utf-8") == real
        # Searches skip the files: a changed copy is never quoted.
        path.write_text("- 1B Currency: narwhal", encoding="utf-8")
        (org.root / "notes.md").write_text("narwhal", encoding="utf-8")
        found = str(await rt.tools["search_files"].handler(rt, {"pattern": "narwhal"}))
        assert "notes.md" in found and q.id not in found
        assert [h["id"] for h in search.search(org, "narwhal", "file", files=search.workspace_files(org.root, force=True))] == ["notes.md"]
        # When it can't be put back, nobody is pointed at it, and read_file still shows the real answer.
        with monkeypatch.context() as m:
            def fail(*_a):
                raise OSError("locked")
            m.setattr(decisions.os, "replace", fail)
            assert decisions.saved(org, q) == "" and rel not in prompts.boss_decisions(org)
            for p in (rel, f"docs/x/../boss-decisions/{q.id}.md"):
                got = await _read(org, cos, p)
                assert "1A Currency: USD" in got and "narwhal" not in got
        still = org.ask(cos.id, MULTI, to_id="human")
        (path.parent / f"{still.id}.md").write_text("- 1B Currency: CAD", encoding="utf-8")
        assert "hasn't answered" in await _read(org, cos, f"docs/boss-decisions/{still.id}.md")
        (path.parent / "q_fake.md").write_text("- 1B Currency: CAD", encoding="utf-8")
        assert "Not the boss's answer" in await _read(org, cos, "docs/boss-decisions/q_fake.md")
        assert "our own notes" in await _read(org, cos, "docs/boss-decisions/README.md")
        # The Gallery never lists these files.
        assert artifacts.record(org, org.root / rel, worker.id) is None
        assert [a["path"] for a in org.artifacts] == ["docs/boss-decisions/README.md", "docs/decisions/q_1.md"]
        assert not list(path.parent.glob("*.tmp")) and not list(path.parent.glob(".*.tmp"))
        await org.stop()
    run(go())


def test_older_answers_get_no_file_and_links_are_never_followed(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        old = org.ask(cos.id, MULTI, to_id="human")
        old.status, old.answer, old.answered_by = "answered", "1A 2B 3A", "human"       # as saved by an earlier version
        assert decisions.saved(org, old) == "" and "1A 2B 3A" in prompts.boss_decisions(org)
        assert "- 1A 2B 3A" in await _read(org, cos, f"docs/boss-decisions/{old.id}.md"), "read from the question itself"
        assert not (org.root / "docs").exists()
        site = org.root / "site"
        site.mkdir()
        if not _link_dir(org.root / "docs", site):
            pytest.skip("can't make a directory link here")
        q = org.ask(cos.id, MULTI, to_id="human")
        org.answer(q.id, by="human", answer="1A 2B 3A")
        assert q.answer == SPELLED and decisions.saved(org, q) == "" and not list(site.iterdir()), "nothing made through a link"
        await org.stop()
    run(go())


def test_the_answer_goes_through_when_it_cant_be_saved(tmp_path, monkeypatch):
    async def go():
        org, _, cos = await _org(tmp_path)
        odd = org.ask(cos.id, MULTI_FREE, to_id="human")
        org.answer(odd.id, by="human", answer="1A 2B 3A\n4: Mug \ud83d Ltd")       # half an emoji: not valid UTF-8
        assert odd.status == "answered" and "4 Legal name: Mug ? Ltd" in (org.root / decisions.saved(org, odd)).read_text("utf-8")
        for err in (UnicodeEncodeError("utf-8", "x", 0, 1, "no"), ValueError("no"), OSError("disk full")):
            def fail(*_a, err=err):
                raise err
            q = org.ask(cos.id, MULTI_FREE, to_id="human")
            with monkeypatch.context() as m:
                m.setattr(decisions.os, "replace", fail)
                org.answer(q.id, by="human", answer="1A 2B 3A\n4: Mug Shop Ltd")
                assert decisions.saved(org, q) == ""
            assert (q.status, q.answer) == ("answered", SPELLED + "\n4 Legal name: Mug Shop Ltd")
            ev = next(e["text"] for e in cos.inbox if e.get("ref") == q.id and e["kind"] == "answer")
            assert "1A Currency: USD" in ev and "docs/boss-decisions" not in ev
        assert not list((org.root / "docs" / "boss-decisions").glob(".*.tmp"))
        await org.stop()
    run(go())


def test_accept_sends_what_is_on_the_bosss_screen(tmp_path):
    async def go():
        org, _, cos = await _org(tmp_path)
        q = org.ask(cos.id, MULTI_FREE, to_id="human")
        bad = decisions.accept_recommended([org], [q.id], fill={q.id: {"4": "X"}}, picks={q.id: {"1": "Z"}})
        assert bad["answered"] == [] and q.status == "open", "an unknown pick isn't swapped for the recommendation"
        r = decisions.accept_recommended([org], [q.id], fill={q.id: {"4": "X Ltd"}},
                                         picks={q.id: {"1": "B", "2": "B", "3": "C"}})
        assert r["answered"][0]["answer"] == q.answer == \
            "1B Currency: CAD\n2B Domain: shop.io\n3C Checkout: Both\n4 Legal name: X Ltd"
        await org.stop()
    run(go())


def test_dismiss_moves_the_work_on(tmp_path):
    async def go():
        org, ceo, cos = await _org(tmp_path)

        def told(agent, ref):
            return [e["text"] for e in agent.inbox if e.get("ref") == ref]
        plain = org.ask(cos.id, "Which cover?\nA) Matte\nB) Gloss", to_id="human")
        decisions.dismiss(org, plain.id)
        assert any(f"dismissed your question {plain.id}: \"Which cover?\". Use your judgment" in t for t in told(cos, plain.id))
        # A plan: back to "needed", and its leader knows.
        d = org.directive(LONG, to_id=ceo.id)
        plan = plans.submit(org, ceo.id, d.id, steps=STEPS)
        decisions.dismiss(org, plan.id)
        assert plans.state(org, d) == "needed" and any("call submit_plan again" in t for t in told(ceo, d.id))
        assert plans.submit(org, ceo.id, d.id, steps=STEPS).status == "open"
        # Proposals and exceptions count as declined.
        goal = goals.propose(org, ceo.id, "10 sales in January")
        case = evals.propose(org, ceo.id, "Copy", "Short blurb", "Write\n1) Size: A) S B) M\n2) Ink: A) Red B) Blue", {"type": "max_words", "value": 50})
        exc = guardrails.ask_exception(org, ceo.id, "Peppa Pig", "the licensed range")
        for q in (goal, case, exc):
            assert not q.to_dict()["multi"]
            decisions.dismiss(org, q.id)
            assert q.status == "cancelled" and told(ceo, q.id), q.text
        assert org.goals == [] and goal.id not in org.goal_proposals and case.id not in org.eval_proposals
        assert "Don't propose it again" in told(ceo, goal.id)[-1] and "blocked" in told(ceo, exc.id)[-1]
        assert exc.id not in guardrails.load(org)["pending"]
        # An email draft is withdrawn, not left waiting.
        draft = org.ask(cos.id, "Send this email reply?\n\nA) Send it now\nB) Edit\nC) Don't send", to_id="human")
        data = email_inbox.load(org)
        data["drafts"][draft.id] = {"status": "waiting", "to": "a@b.example", "subject": "Hi", "agent_id": cos.id}
        email_inbox.save(org, data)
        decisions.dismiss(org, draft.id)
        assert email_inbox.load(org)["drafts"][draft.id]["status"] == "withdrawn"
        # A budget stop can't be dismissed: the team would stay paused with nothing left to answer.
        org.company_budget = {"tokens": 10, "cost_usd": None, "period": "day", "state": {}}
        stop = org.ask(cos.id, "Budget reached\nA) Raise\nB) Double\nC) Keep paused", to_id="human")
        stop.from_id = "system"
        org.company_budget["state"]["qid"] = stop.id
        e = next(e for e in decisions.inbox([org])["questions"] if e["id"] == stop.id)
        assert e["can_dismiss"] is False and "stays paused" in e["dismiss_effect"]
        with pytest.raises(OrgError, match="stays paused"):
            decisions.dismiss(org, stop.id)
        assert stop.status == "open"
        # Someone blocked on the answer is woken by the withdrawal itself, and not told twice.
        held = org.ask(cos.id, "Colour?\nA) Red\nB) Blue", to_id="human", blocking=True)
        decisions.dismiss(org, held.id)
        assert "best judgment" in held.future.result() and not any("dismissed" in t for t in told(cos, held.id))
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
        assert r["answered"] == [{"id": free.id, "business_id": "one", "answer": SPELLED + "\n4 Legal name: Mug Shop Ltd",
                                  "kind": "multi"}]
        assert free.answer == SPELLED + "\n4 Legal name: Mug Shop Ltd"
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
        assert r["answered"][0]["answer"] == SPELLED + "\n4 Legal name: Spoke Ltd" and q2.answer == r["answered"][0]["answer"]

        # Answer one directly (any business, no X-Company), and dismiss a stale one.
        assert c.post("/api/decisions/answer", json={"id": q3.id, "answer": "B: 56cm"}, headers=evil).status_code == 403
        assert c.post("/api/decisions/answer", json={"id": q3.id, "answer": "  "}).status_code == 400
        assert c.post("/api/decisions/answer", json={"id": q3.id, "answer": "x", "business": first}).status_code == 404
        assert c.post("/api/decisions/answer", json={"id": q3.id, "answer": "B: 56cm"}).json() == \
            {"ok": True, "business_id": bike, "receipt": f"Your answer went to {o2.comms_agent().name}."}
        old = c.get("/api/decisions/history", params={"business": bike, "qid": q3.id}).json()
        assert [x["id"] for x in old["questions"]] == [q3.id] and old["count"] == 1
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


def test_answered_history_api(tmp_path, monkeypatch):
    with _app(tmp_path, monkeypatch) as c:
        first = c.get("/api/companies").json()["current"]
        shop = c.post("/api/companies", json={"name": "Sunrise Workshop"}).json()["id"]
        orgs = c.app.state.companies.orgs
        for org in orgs.values():
            for rt in org.runtimes.values():
                rt.pause()
        a, b = orgs[first], orgs[shop]
        x = a.ask(a.comms_agent().id, "Paper?", to_id="human", fixed=True)
        y = b.ask(b.comms_agent().id, "Cover?", to_id="human")
        b.ask(b.comms_agent().id, "Still open?", to_id="human")
        other = b.ask(b.top_leaders()[0].id, "Internal?", to_id=b.comms_agent().id)
        b.withdraw_question(other.id, by=other.from_id, reason="Internal choice")
        b.withdraw_question(y.id, by=y.from_id, reason="Already supplied")
        a.answer(x.id, by="human", answer="Matte " * 600, note="Use recycled\npaper.")
        url = "/api/decisions/history"
        data = c.get(url).json()
        assert data["count"] == 2
        item, gone = data["questions"]
        assert item["answer"] == x.answer and item["note"] == "Use recycled\npaper."
        assert item["closed_ts"] >= item["ts"] and item["from_name"] == a.comms_agent().name
        assert gone["status"] == "cancelled" and gone["reason"] == "Already supplied"
        assert c.get(url, params={"business": shop, "search": "SUPPLIED"}).json()["count"] == 1
        assert c.get(url, params={"business": first, "search": "recycled"}).json()["count"] == 1
        assert c.get(url, params={"business": shop, "search": "recycled"}).json()["count"] == 0
        assert c.get(url, params={"offset": 1, "limit": 1}).json()["questions"] == [gone]
        assert c.post(url).status_code == 405
        assert "owner_note" not in x.to_dict()
        assert x.to_saved()["owner_note"] == item["note"]
        # Older snapshots predate stored notes and closing times. Retrieve recorded notes from the audit log.
        x.owner_note, x.closed_ts = "", None
        old = c.get(url, params={"business": first}).json()["questions"][0]
        assert old["note"] == "Use recycled / paper." and old["closed_ts"]


def test_an_answered_card_keeps_its_choices_pictures_and_picks(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        boss = org.top_leaders()[0]
        (org.root / "kite.png").write_bytes(b"x")
        one = org.ask(boss.id, "Which kite?\nA) Red (recommended)\nB) Blue", to_id="human", images=["kite.png"])
        many = org.ask(boss.id, "1. Size?\nA) Small\nB) Large\n2. Colour?\nA) Red\nB) Blue\n3. Shop name (type in)", to_id="human")
        words = org.ask(boss.id, "Which tail?\nA) Long\nB) Short", to_id="human")
        org.answer(one.id, by="human", answer="B: Blue")
        org.answer(many.id, by="human", answer="1B 2A\n3: Windy Days", note="Soon please.")
        org.answer(words.id, by="human", answer="A long one, but thin")
        rows = {r["id"]: r for r in decisions.history([org], {})["questions"]}
        r = rows[one.id]
        assert r["images"] == ["kite.png"] and [o["key"] for o in r["options"]] == ["A", "B"]
        assert r["picks"] == {"": "B"} and r["answer_left"] == ""
        r = rows[many.id]
        assert r["picks"] == {"1": "B", "2": "A"} and r["fills"] == {"3": "Windy Days"}
        assert r["answer_left"] == "" and r["note"] == "Soon please."
        assert rows[words.id]["picks"] == {} and rows[words.id]["answer_left"] == "A long one, but thin"
        await org.stop()
    run(go())


def test_own_words_are_never_read_as_a_choice_or_lost():
    q = "1. Size?\nA) Small\nB) Large\n2. Colour?\nA) Red\nB) Blue\n3. Shop name (type in)"
    many, one = decisions.parse(q), decisions.parse("Which?\nA) Oak (recommended)\nB) Elm")
    for said in ("1B is too expensive. I want 1A.", "1B 2A if under $30", "Not answered: ask my partner", "Not answered: 9",
                 "1A 1B", "1A\n1B", "4A", "2B Colour?: Blue, but darker"):
        assert decisions.picked(many, said) == ({}, {}, said), said
    assert decisions.picked(many, "1b, 2A\nCall me first") == ({"1": "B", "2": "A"}, {}, "Call me first")
    assert decisions.picked(many, decisions.explain(q, "1B\n3: Kite: Co")) == ({"1": "B"}, {"3": "Kite: Co"}, "")
    for said in ("A: too dear, take B", "A tall one", "B, I think", "Zinc"):
        assert decisions.picked(one, said) == ({}, {}, said), said
    assert decisions.picked(one, "A: Oak")[0] == decisions.picked(one, "a")[0] == {"": "A"}
    plan = decisions.parse("Go?\nA) Go\nB) Change it: <your note>\nC) Stop")
    assert decisions.picked(plan, "B) Change it: smaller") == ({"": "B"}, {}, "B) Change it: smaller")


def test_answered_history_keeps_special_questions_and_context(tmp_path):
    from workforce.models import Directive, Question

    org = Org(make_cfg(tmp_path))
    org.directives["d"] = Directive("d", "Design a kite", "lead")
    for kind, props in [("Plan", {"plan_for": "d"}), ("Roadmap", {"roadmap_for": "docs/kite.md"}),
                        ("First questions", {"kickoff_for": "d"}), ("Approval", {"gated_tool": "send_message"})]:
        q = Question(kind, "system", "human", "Proceed?", status="answered", answer="A", answered_by="human",
                     closed_ts=100, owner_note="Test note", **props)
        org.questions[q.id] = Question(**q.to_saved())
    rows = decisions.history([org], {})["questions"]
    assert {row["kind"]: row["context"] for row in rows} == {
        "Plan": "Design a kite", "First questions": "Design a kite", "Roadmap": "docs/kite.md", "Approval": "send_message"}
    assert all(row["note"] == "Test note" and row["answer"] == "A" for row in rows)


def test_inbox_flags_inactive_business_with_visible_questions(tmp_path):
    async def go():
        org, ceo, chief = await _org(tmp_path)
        try:
            def waiting():
                return decisions.inbox([org])["businesses"][0]["waiting_on_you"]
            assert not waiting()
            org.ask(chief.id, "Which colour?", to_id="human")
            assert waiting()
            ceo.status = "acting"
            assert not waiting()
            ceo.activity = "Waiting for a turn on the graphics card"
            assert not waiting(), "it goes on by itself"
            ceo.status, ceo.activity = "idle", ""
            assert waiting()
            ceo.queue.append("tk_next")
            assert not waiting(), "about to start"
            ceo.queue.clear()
            org.halted = True
            assert not waiting()
        finally:
            await org.stop()
    run(go())
