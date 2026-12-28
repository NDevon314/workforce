"""Roadmap approval (roadmaps.py): however a roadmap gets written, the boss gets a card for it and for every real change
to it, and new building work waits for their Go."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for

from workforce import decisions, plans, prompts, roadmaps
from workforce.org import Org, OrgError
from workforce.server import create_app
from workforce.tools import ToolError

MAP = """# Roadmap: word puzzle

## 1. Engine choice: Phaser 4 + TypeScript
**Choice: Phaser 4.x, TypeScript.** Free, and good for our tools.
- Storefront costs $100 per game.

## Milestone 1: Prototype
**Must be ready:** engine accepted.
Scope: one playable round, one hint pack.
- [ ] Player drags letters
- [ ] 500 words load in a second

## Milestone 2: Vertical slice
One polished area with a bonus round.

## Progress
Nothing yet.
"""
REL = "plan/roadmap.md"
STEPS = ["Designer: one-page concept in design/", "Engineer: a playable round in game/", "CEO: review and report"]


async def _org(tmp_path, load=False, **limits):
    cfg = make_cfg(tmp_path)
    cfg["limits"].update(limits)
    org = Org(cfg)
    await org.start(load=load)
    ceo = org.top_leaders()[0]
    w = next((a for a in org.agents.values() if a.title == "Engineer"), None) or \
        org.hire(kind="worker", tier="junior", title="Engineer", specialty="", parent_id=ceo.id, by="human")
    for a in org.agents.values():
        org.runtimes[a.id].pause()        # nobody takes turns during the test
    return org, ceo, w


def _write(org, text=MAP, rel=REL):
    """The way Claude Code or Codex writes: straight to disk, no Workforce tool involved."""
    p = org.root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    # Real work takes seconds. Here everything happens within one step of the file clock, where nothing can say what came
    # first: so the write stands clearly after what came before it, and clearly before what follows.
    time.sleep(2 * roadmaps.TICK)
    p.write_text(text, encoding="utf-8")
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + len(text) * 1000))   # two quick writes still differ
    time.sleep(2 * roadmaps.TICK)


async def _call(org, agent, tool, args):
    return await org.runtimes[agent.id].tools[tool].handler(org.runtimes[agent.id], args)


def _assign(org, ceo, w, d, title="Build the prototype", **kw):
    return org.assign(by=ceo.id, assignee_id=w.id, title=title, instructions="Do it.", directive_id=d.id if d else None, **kw)


def _card(org, rel=REL):
    rec = org.roadmaps["files"][rel]
    q = org.questions[rec["qid"]]
    assert q.status == "open" and q.to_id == "human"
    return q


def _cards(org):
    return [q for q in org.questions.values() if q.roadmap_for and q.status == "open"]


def _draft(org, ceo, w, d, text=MAP, rel=REL):
    """A worker's task leaves the roadmap on disk and finishes."""
    t = _assign(org, ceo, w, d, title="Write the roadmap", research_only=True)
    w.queue.remove(t.id)
    org.start_task(t, w)
    _write(org, text, rel)
    org.complete(t.id, by=w.id, result="Written.", ok=True)
    return t


def _approved(org, ceo, w, d):
    _draft(org, ceo, w, d)
    roadmaps.after_turn(org, ceo)
    org.answer(_card(org).id, by="human", answer="A")
    assert org.roadmaps["files"][REL]["state"] == "approved"


def test_a_first_roadmap_written_outside_our_tools_needs_a_go(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        before = _assign(org, ceo, w, d, title="Queued earlier")
        _draft(org, ceo, w, d)
        done = [e for e in ceo.inbox if e["kind"] == "task_done"][-1]["text"]
        assert f"{REL} is a roadmap the boss hasn't approved. Call send_roadmap" in done
        assert "Roadmaps the boss hasn't approved" in prompts.briefing(org, ceo, [])
        with pytest.raises(ToolError, match="send_roadmap"):
            await _call(org, ceo, "assign_task", {"agent_id": w.id, "title": "Build", "instructions": "x"})
        assert not _cards(org), "the leader gets their turn to describe it"

        out = await _call(org, ceo, "send_roadmap", {"path": REL, "first": "A small playable round", "next": "A polished level",
                                                     "key_choices": "Phaser, which is free"})
        q = _card(org)
        assert q.id in out and q.text == (f"A roadmap to approve: {REL}\n- Built first: A small playable round\n- After that: A "
                                          "polished level\n- Key choices: Phaser, which is free\nA) Go\nB) Change it: <your "
                                          "note>\nC) Stop this work")
        assert [c["key"] for c in q.to_dict()["choices"]] == ["A", "B", "C"] and not q.to_dict()["multi"]
        with pytest.raises(ToolError, match=f"waits for the boss's Go .{q.id}"):
            await _call(org, ceo, "assign_task", {"agent_id": w.id, "title": "Build", "instructions": "x"})
        assert _assign(org, ceo, w, d, title="Look at rivals", research_only=True).open, "research can go out"
        assert roadmaps.holds_start(org, before), "queued but never started: it waits too"
        assert org.assign(by="human", assignee_id=w.id, title="Mine", instructions="x").open, "the boss's own work goes out"
        other = org.directive("Fix the typo on the site.", to_id=ceo.id)
        assert _assign(org, ceo, w, other).open, "and so does their other request"

        roadmaps.after_turn(org, ceo)
        roadmaps.tick(org, time.time() + 9999)
        assert _cards(org) == [q], "asked once"
        org.answer(q.id, by="human", answer="A: Go")
        assert not roadmaps.holds_start(org, before) and _assign(org, ceo, w, d).open
        assert "approved the roadmap" in [e for e in ceo.inbox if e["kind"] == "plan"][-1]["text"]
        await org.stop()
    run(go())


def test_workforce_sends_it_when_the_leader_doesnt(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _write(org)
        with pytest.raises(Exception, match="send_roadmap"):      # found before work goes out, with no task finished
            _assign(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        assert not _cards(org), "it may be half written"
        roadmaps.tick(org, time.time() + roadmaps.SEND_AFTER_S + 5)
        text = _card(org).text
        assert "- Built first: Milestone 1: Prototype: one playable round, one hint pack." in text
        assert "- After that: Milestone 2: Vertical slice\n" in text
        assert "- Key choices: Engine choice: Phaser 4 + TypeScript; Choice: Phaser 4.x, TypeScript. Free" in text
        await org.stop()
    run(go())


def test_held_work_starts_after_the_go(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        t = _assign(org, ceo, w, d)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        org.runtimes[w.id].resume()
        assert await wait_for(lambda: w.activity == "Waiting for your Go on the roadmap")
        assert t.status == "queued" and not t.first_started_ts
        org.answer(_card(org).id, by="human", answer="Yes, go ahead")
        assert await wait_for(lambda: t.first_started_ts > 0)
        await org.stop()
    run(go())


def test_what_is_a_change_in_substance():
    same = [MAP.replace("- [ ] Player", "- [x] Player"), MAP.replace("Nothing yet.", "Player done. 300 words on 2026-12-20."),
            MAP.replace("polished", "polishd"), MAP.replace("## Milestone 1: Prototype", "## Milestone 1: Prototype (done 2026-12-20)"),
            MAP + "\n## Sources\nhttps://example.com/phaser checked 18 December 2026\n", MAP.replace("\n\n", "\n"),
            MAP.replace("One polished area", "**Status:** in progress\nOne polished area")]
    for text in same:
        assert not roadmaps.changed(MAP, text), text
    real = [MAP.replace("Phaser 4", "Unity 6"), MAP.replace("$100", "$1000"), MAP.replace("one hint pack", "three hint packs"),
            MAP.replace("500 words", "50 words"), MAP + "\n## Milestone 3: Multiplayer\nOnline co-op.\n",
            MAP.replace("- [ ] Player drags letters\n", ""), MAP.replace("Free, and good", "Not free, and good")]
    for text in real:
        assert roadmaps.changed(MAP, text), text


def test_a_change_gets_a_card_that_says_what_changed(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        running = _assign(org, ceo, w, d, title="Already given out")
        head = org.hire(kind="leader", tier="manager", title="Head of Art", specialty="", parent_id=ceo.id, by="human")
        art = org.hire(kind="worker", tier="junior", title="Artist", specialty="", parent_id=head.id, by="human")
        job = _assign(org, ceo, head, d, title="Make the art")
        n = len(org.questions)
        _draft(org, ceo, w, d, MAP.replace("- [ ] Player", "- [x] Player"))
        assert len(org.questions) == n and _assign(org, ceo, w, d).open, "a tick isn't a change"

        _draft(org, ceo, w, d, MAP.replace("one hint pack", "three hint packs"))
        roadmaps.after_turn(org, ceo)
        q = _card(org)
        assert q.text.startswith(f"The roadmap changed: {REL}\n- Changed: ") and "three hint packs" in q.text.split("\n")[1]
        assert q.text.endswith("C) Keep the old one")
        assert not roadmaps.holds_start(org, running), "work given out under the approved version carries on"
        assert org.assign(by=head.id, assignee_id=art.id, title="Photos", instructions="x", parent_task_id=job.id).open
        with pytest.raises(Exception, match="waits for the boss's Go"):
            _assign(org, ceo, w, d)

        # Another edit while the card is open: one card, the newest.
        _draft(org, ceo, w, d, MAP.replace("one hint pack", "four hint packs"))
        roadmaps.after_turn(org, ceo)
        assert q.status == "cancelled" and len(_cards(org)) == 1 and "four hint packs" in _card(org).text
        # Keep the old one: the file goes back to what the boss approved.
        org.answer(_card(org).id, by="human", answer="Keep the old one")
        assert "one hint pack" in (org.root / REL).read_text(encoding="utf-8") and not _cards(org)
        assert _assign(org, ceo, w, d).open
        # Put back by hand while a card is open: the card goes away by itself.
        _draft(org, ceo, w, d, MAP.replace("$100", "$500"))
        roadmaps.after_turn(org, ceo)
        assert len(_cards(org)) == 1
        _write(org)
        assert _assign(org, ceo, w, d).open and not _cards(org)
        await org.stop()
    run(go())


def test_a_fact_brought_up_to_date_neednt_go_to_the_boss(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        n = len(org.questions)
        _draft(org, ceo, w, d, MAP.replace("- [ ] 500 words load in a second", "- [ ] 500 words load; the slow start is fixed"))
        with pytest.raises(OrgError) as e:
            _assign(org, ceo, w, d)
        said = str(e.value)
        assert "As approved: - [ ] 500 words load in a second" in said and "'## Progress'" in said
        assert "Player drags" not in said, "only the lines that differ"
        _draft(org, ceo, w, d, MAP.replace("Nothing yet.", "The slow start is fixed: 500 words load in half a second."))
        assert org.roadmaps["files"][REL]["state"] == "approved" and len(org.questions) == n and _assign(org, ceo, w, d).open
        _draft(org, ceo, w, d, "# Another plan\n\n" + "\n".join(f"- Step {i} is new here" for i in range(9)))
        with pytest.raises(OrgError) as e:
            _assign(org, ceo, w, d)
        assert "send_roadmap" in str(e.value) and "As approved" not in str(e.value), "a rewrite is the boss's to see"
        await org.stop()
    run(go())


def test_change_it_and_stop(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        org.answer(_card(org).id, by="human", answer="B) Change it: no Storefront yet")
        assert "no Storefront yet" in [e for e in ceo.inbox if e["kind"] == "plan"][-1]["text"]
        with pytest.raises(ToolError, match="no Storefront yet"):
            await _call(org, ceo, "assign_task", {"agent_id": w.id, "title": "Build", "instructions": "x"})
        with pytest.raises(ToolError, match="turned down: no Storefront yet"):
            await _call(org, ceo, "send_roadmap", {"path": REL, "first": "a", "next": "b", "key_choices": "c"})
        # Nobody makes the change: reminded a few times, then the boss hears about it.
        now = time.time()
        for i in range(1, 6):
            roadmaps.tick(org, now + i * (roadmaps.NUDGE_S + 60))
        assert len([e for e in ceo.inbox if e["kind"] == "nudge"]) == roadmaps.NUDGES
        assert "Nobody has made the changes" in org.feed[-1].text and not _cards(org)
        _draft(org, ceo, w, d, MAP.replace("- Storefront costs $100 per game.\n", "- Sold on itch first.\n"))
        roadmaps.after_turn(org, ceo)
        waiting = org.assign(by="human", assignee_id=w.id, title="Mine", instructions="x")
        org.answer(_card(org).id, by="human", answer="C")
        assert d.status == "closed" and waiting.open and not roadmaps.waiting(org)
        await org.stop()
    run(go())


def test_one_card_with_the_plan_and_the_same_content_isnt_asked_twice(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id, plan=True)
        _draft(org, ceo, w, d)
        assert "call submit_plan" in [e for e in ceo.inbox if e["kind"] == "task_done"][-1]["text"]
        roadmaps.after_turn(org, ceo)
        roadmaps.tick(org, time.time() + 2000)
        assert not _cards(org), "it goes with the plan"
        q = plans.submit(org, ceo.id, d.id, steps=STEPS)
        assert f"With this roadmap: {REL}\n- Built first: Milestone 1" in q.text and plans.view(org, d.id)["roadmap"]
        roadmaps.scan(org)
        org.answer(q.id, by="human", answer="A")
        assert org.roadmaps["files"][REL]["state"] == "approved" and _assign(org, ceo, w, d).open and not _cards(org)

        # Edited after the plan's card went out: the Go is for what the boss saw, the rest is a change to it.
        e = org.directive("Make the demo.", to_id=ceo.id, plan=True)
        _draft(org, ceo, w, e, rel="demo/roadmap.md")
        q = plans.submit(org, ceo.id, e.id, steps=STEPS)
        _draft(org, ceo, w, e, MAP.replace("$100", "$900"), "demo/roadmap.md")
        org.answer(q.id, by="human", answer="A")
        roadmaps.tick(org, time.time() + 99999)
        assert "The roadmap changed" in _card(org, "demo/roadmap.md").text and "$900" in _card(org, "demo/roadmap.md").text
        org.answer(_card(org, "demo/roadmap.md").id, by="human", answer="A")

        # A file that only says what the approved plan says.
        _draft(org, ceo, w, d, "# Roadmap\n1. One-page concept in design/\n2. A playable round in game/\n3. Review and report\n",
               "docs/product_roadmap.md")
        assert org.roadmaps["files"]["docs/product_roadmap.md"]["state"] == "approved"
        # And one that says more: asked.
        _draft(org, ceo, w, d, "# Roadmap\n1. One-page concept\n2. Buy ads for $500\n3. Hire a composer\n", "docs/ads_roadmap.md")
        assert [r for r, _ in roadmaps.waiting(org)] == ["docs/ads_roadmap.md"]

        # A plan the boss wants changed takes its roadmap along again.
        e = org.directive("Make the trailer.", to_id=ceo.id, plan=True)
        _draft(org, ceo, w, e, MAP.replace("word puzzle", "trailer"), "trailer/roadmap_trailer_roadmap.md")
        q = plans.submit(org, ceo.id, e.id, steps=STEPS)
        org.answer(q.id, by="human", answer="B: shorter")
        q = plans.submit(org, ceo.id, e.id, steps=STEPS)
        assert "With this roadmap: trailer/" in q.text
        await org.stop()
    run(go())


def test_what_counts_as_a_roadmap(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        for rel in ("roadmap.md", "ROADMAP.md", "BUSINESS_PLAN.md", "plan/roadmap_v2.md", "docs/plan/Product Road Map 2027.txt",
                    "business-plan-draft.md"):
            assert roadmaps.is_roadmap(org, rel), rel
        for rel in ("plan.md", "docs/PLAN_art_batch.md", "docs/roadmap_review.md", "roadmap.png", "a/b/c/roadmap.md",
                    "docs/launch_plan.md"):
            assert not roadmaps.is_roadmap(org, rel), rel
        d = org.directive("We make phone games.", to_id=ceo.id)
        _draft(org, ceo, w, d, rel="docs/PLAN_art_batch.md")
        _write(org, rel="vendor/roadmap.md")
        assert not roadmaps.waiting(org), "a plan for one task, or somebody else's project"
        await _call(org, ceo, "send_roadmap", {"path": "docs/PLAN_art_batch.md", "first": "a", "next": "b", "key_choices": "c"})
        assert len(_cards(org)) == 1, "a leader can mark any file"
        with pytest.raises(ToolError, match="isn't a written text file"):
            await _call(org, ceo, "send_roadmap", {"path": "nope.md", "first": "a", "next": "b", "key_choices": "c"})
        assert "send_roadmap" in [t["name"] for t in org.runtimes[ceo.id].tool_specs()]
        assert "every real change" in prompts.leader_system(org, ceo)
        # Moved or renamed: still the roadmap they know.
        org.answer(_cards(org)[0].id, by="human", answer="A")
        _approved_rel = org.root / "roadmap.md"
        (org.root / "docs/PLAN_art_batch.md").rename(_approved_rel)
        roadmaps.scan(org)
        assert not roadmaps.waiting(org) and org.roadmaps["files"]["roadmap.md"]["state"] == "approved"
        await org.stop()
    run(go())


def test_nothing_gets_stuck(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        # Withdrawn or expired: sent again.
        first = _card(org)
        org.withdraw_question(first.id, by=ceo.id, reason="never mind")
        roadmaps.after_turn(org, ceo)
        org.expire_question(_card(org).id)
        roadmaps.tick(org, time.time() + 9999)
        # Dismissed: back after an hour, and nothing goes out meanwhile.
        q = _card(org)
        assert q.id != first.id and "comes back in an hour" in decisions.dismiss_effect(org, q, "plain", decisions._handled(org))[1]
        decisions.dismiss(org, q.id)
        org.__dict__.pop("_roadmap_tick")
        roadmaps.tick(org, time.time() + roadmaps.SEND_AFTER_S + 60)
        assert not _cards(org) and roadmaps.waiting(org)
        roadmaps.tick(org, time.time() + roadmaps.REASK_S + 60)
        assert len(_cards(org)) == 1
        # The leader who asked is fired: their successor's card.
        org.fire(ceo.id, by="human", reason="test", replace=True)
        roadmaps.tick(org, time.time() + 99999)
        boss2 = org.agents[ceo.replaced_by]
        assert _card(org).from_id == boss2.id
        # Deleted: nothing to wait for.
        (org.root / REL).unlink()
        assert org.assign(by=boss2.id, assignee_id=w.id, title="Build", instructions="x", directive_id=d.id).open
        assert not _cards(org) and REL not in org.roadmaps["files"]
        await org.stop()
    run(go())


def test_restart_pause_and_old_businesses(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        qid = _card(org).id
        await org.stop()

        org = Org(make_cfg(tmp_path))
        await org.start(halted=True)                   # paused: it can be answered, and the answer counts later
        assert _card(org).id == qid and roadmaps.waiting(org)
        org.answer(qid, by="human", answer="A")
        assert not roadmaps.waiting(org)
        await org.stop()

        # Saved before this existed: its roadmap is taken as it is, and only a later change asks.
        path = org.meta / "state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("roadmaps")
        for q in data["questions"]:
            q.pop("roadmap_for")
        path.write_text(json.dumps(data), encoding="utf-8")
        _write(org, MAP.replace("Prototype", "Demo"))
        org, ceo, w = await _org(tmp_path, load=True)
        d = next(iter(org.directives.values()))
        assert org.roadmaps["files"][REL]["state"] == "approved" and _assign(org, ceo, w, d).open
        _write(org, MAP.replace("Phaser", "Unity"))
        with pytest.raises(Exception, match="has changed since"):
            _assign(org, ceo, w, d)
        await org.stop()

        org, ceo, w = await _org(tmp_path, load=True, roadmap_approval=False)
        assert _assign(org, ceo, w, d).open and not org.roadmaps, "switched off"
        assert "send_roadmap" not in [t["name"] for t in org.runtimes[ceo.id].tool_specs()]
        assert "send_roadmap" not in prompts.leader_system(org, ceo)
        await org.stop()
    run(go())


def test_the_boss_asks_for_an_existing_roadmap_and_edits_it(tmp_path):
    cfg = make_cfg(tmp_path)
    with TestClient(create_app(cfg)) as c:
        org = c.app.state.companies.orgs[c.app.state.companies.default_id]
        c.post(f"/api/companies/{org.company_id}/pause")
        _write(org)
        org.roadmaps = {}
        roadmaps.begin(org)                 # as when Workforce first opens with this: taken as it is
        assert org.halted and org.roadmaps["files"][REL]["state"] == "approved" and not _cards(org)
        ceo = next(a for a in org.top_leaders() if a.role_tag != "comms")
        d = org.directive("We make phone games.", to_id=ceo.id)
        w = org.hire(kind="worker", tier="junior", title="Engineer", specialty="", parent_id=ceo.id, by="human")
        running, queued = _assign(org, ceo, w, d), _assign(org, ceo, w, d, title="Next")
        running.first_started_ts = time.time()

        r = c.post("/api/files/ask_approval", json={"path": REL})
        assert r.status_code == 200 and r.json()["question_id"] == _card(org).id
        assert _card(org).text.startswith(f"A roadmap to approve: {REL}\n- Built first: Milestone 1: Prototype")
        assert c.post("/api/files/ask_approval", json={"path": REL}).json()["question_id"] == _card(org).id, "one card"
        assert not roadmaps.holds_start(org, running) and roadmaps.holds_start(org, queued)
        with pytest.raises(Exception, match="waits for the boss's Go"):
            _assign(org, ceo, w, d)
        assert c.post(f"/api/questions/{_card(org).id}/answer", json={"answer": "A: Go"}).status_code == 200
        assert not roadmaps.holds_start(org, queued) and _assign(org, ceo, w, d).open

        # The boss's own edit in the Files tab is approved as it stands.
        r = c.post("/api/files/write", json={"path": REL, "text": MAP.replace("Phaser", "Unity")})
        assert r.status_code == 200 and _assign(org, ceo, w, d).open and not _cards(org)
        assert c.post("/api/files/ask_approval", json={"path": "nope.md"}).status_code == 404


# ------------------------------------------------------------------ found in review
BIG = MAP.replace("one hint pack", "three hint packs")


def _start(org, ceo, w, d, title):
    t = _assign(org, ceo, w, d, title=title)
    w.queue.remove(t.id)
    org.start_task(t, w)
    return t


def _hire(org, ceo, title):
    return org.hire(kind="worker", tier="junior", title=title, specialty="", parent_id=ceo.id, by="human")


def _tick(org, after=None):
    org.__dict__.pop("_roadmap_tick", None)
    roadmaps.tick(org, time.time() + (roadmaps.SEND_AFTER_S + 5 if after is None else after))


def test_a_roadmap_belongs_to_the_task_that_wrote_it(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        shop = _hire(org, ceo, "Web developer")
        game, checkout = org.directive("Make the game.", to_id=ceo.id), org.directive("Fix the website checkout.", to_id=ceo.id)
        writing, cart = _start(org, ceo, w, game, "Plan the game"), _start(org, ceo, shop, checkout, "Fix cart")
        _write(org)
        org.complete(cart.id, by=shop.id, result="ok", ok=True)
        rec = org.roadmaps["files"][REL]
        assert not rec["directive"] and not rec["settled"], "both were running: nobody knows yet whose it is"
        roadmaps.after_turn(org, ceo)
        assert not _cards(org), "the writer is still at it"
        org.complete(writing.id, by=w.id, result="ok", ok=True)
        assert not rec["directive"]
        _tick(org)
        queued = [_queued(org, ceo, w, d, n) for d, n in ((game, "Build"), (checkout, "Cart two"))]
        org.answer(_card(org).id, by="human", answer="C")
        assert game.status == checkout.status == "open" and all(t.status == "queued" for t in queued), "a guess closes nothing"
        assert not any(roadmaps.holds_start(org, t) for t in queued) and _assign(org, ceo, w, game, title="Sound").open
        with pytest.raises(Exception, match="The boss stopped the roadmap plan/roadmap.md"):
            _assign(org, ceo, w, game, title="Build what plan/roadmap.md says")
        assert _assign(org, ceo, w, game, title="Build from puzzle/roadmap.md").open
        again = org.directive("Build plan/roadmap.md after all.", to_id=ceo.id)
        assert _assign(org, ceo, w, again, title="Build plan/roadmap.md").open, "the boss asked for it again"

        # The task that says so in its brief is the writer: its card goes out, but with others busy it's only a guess.
        named, other = _start(org, ceo, w, game, "Write art/roadmap.md"), _start(org, ceo, shop, checkout, "More cart")
        _write(org, MAP.replace("word puzzle", "art"), "art/roadmap.md")
        org.complete(other.id, by=shop.id, result="ok", ok=True)
        org.complete(named.id, by=w.id, result="ok", ok=True)
        rec = org.roadmaps["files"]["art/roadmap.md"]
        assert rec["directive"] == game.id and not rec["sure"] and rec["settled"]
        await org.stop()
    run(go())


def test_a_task_that_starts_right_after_a_write_doesnt_take_it_over(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        game, site = org.directive("Make the game.", to_id=ceo.id), org.directive("Make the site.", to_id=ceo.id)
        _draft(org, ceo, w, game)
        later = _start(org, ceo, w, site, "Notes")           # well within the slack a coarse file time gets
        org.complete(later.id, by=w.id, result="ok", ok=True)
        assert org.roadmaps["files"][REL]["directive"] == game.id
        await org.stop()
    run(go())


def test_a_reviewer_who_starts_just_after_the_write_doesnt_claim_it(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        game, site = org.directive("Make the game.", to_id=ceo.id), org.directive("Make the site.", to_id=ceo.id)
        writer = _start(org, ceo, w, game, "Plan the game")
        reader = _hire(org, ceo, "Reader")
        review = _assign(org, ceo, reader, site, f"Review {REL}", research_only=True)
        _write(org)
        time.sleep(0.1)
        org.start_task(review, reader)
        org.complete(review.id, by=reader.id, result="ok", ok=True)
        org.complete(writer.id, by=w.id, result="ok", ok=True)
        assert org.roadmaps["files"][REL]["directive"] == game.id
        await org.stop()
    run(go())


def _queued(org, ceo, w, d, title):
    """Queued before any roadmap: made behind the gate's back."""
    t = org.assign(by="human", assignee_id=w.id, title=title, instructions="x", directive_id=d.id if d else None)
    t.assigned_by = ceo.id
    return t


def test_stopping_one_roadmap_leaves_the_others_work_alone(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        one, two = org.directive("Game one.", to_id=ceo.id), org.directive("Game two.", to_id=ceo.id)
        _draft(org, ceo, w, one, rel="one/roadmap.md")
        _draft(org, ceo, w, two, MAP.replace("word puzzle", "puzzles"), "two/roadmap.md")
        roadmaps.after_turn(org, ceo)
        first, second, loose = _queued(org, ceo, w, one, "A"), _queued(org, ceo, w, two, "B"), _queued(org, ceo, w, None, "C")
        assert all(roadmaps.holds_start(org, t) for t in (first, second, loose))
        assert _card(org, "two/roadmap.md").text.startswith("A roadmap to approve"), "another project's, not a change to the first"
        org.answer(_card(org, "one/roadmap.md").id, by="human", answer="C")
        assert one.status == "closed" and first.status == "cancelled"
        assert two.status == "open" and second.status == loose.status == "queued" and _card(org, "two/roadmap.md")
        assert roadmaps.holds_start(org, second)
        await org.stop()
    run(go())


def test_a_change_after_its_directive_closed_holds_the_next_one(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        org._close_directive(d, "human")
        nxt = org.directive("Carry on with the game.", to_id=ceo.id)
        _write(org, BIG)
        with pytest.raises(Exception, match="has changed since"):
            _assign(org, ceo, w, nxt)
        assert "Sent to the boss" in roadmaps.submit(org, ceo.id, REL, "a", "b", "c", "d")
        with pytest.raises(Exception, match="waits for the boss's Go"):
            _assign(org, ceo, w, nxt)
        org.answer(_card(org).id, by="human", answer="A")
        assert _assign(org, ceo, w, nxt).open
        await org.stop()
    run(go())


def test_keep_the_old_one_keeps_progress_and_bytes(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        p = org.root / REL
        p.parent.mkdir(parents=True)
        start = (MAP + "\n## Sources\n" + "caf\u00e9 " * 60_000).encode("cp1252")      # over 200 KB, and not UTF-8
        p.write_bytes(start)
        roadmaps.scan(org)
        roadmaps.review(org, REL)
        org.answer(_card(org).id, by="human", answer="A")
        ticked = start.replace(b"- [ ] Player", b"- [x] Player").replace(b"Nothing yet.", b"Week 1: it moves. Week 2: it shoots.")
        p.write_bytes(ticked)
        _tick(org)
        assert not _cards(org)
        p.write_bytes(ticked.replace(b"one hint pack", b"nine hint packs"))
        _tick(org)
        org.answer(_card(org).id, by="human", answer="C")
        assert p.read_bytes() == ticked and not roadmaps.waiting(org)
        # Harmless edits are compared with what the boss approved, not with each other.
        assert roadmaps._text(roadmaps._bytes(roadmaps._copy(org, REL, "ok"))).startswith(MAP[:40])
        assert "- [ ] Player" in roadmaps._kept(org, REL, "ok") and "- [x] Player" in roadmaps._kept(org, REL, "good")
        await org.stop()
    run(go())


def test_a_locked_file_keeps_the_answer_and_is_put_back_later(tmp_path, monkeypatch):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        _draft(org, ceo, w, d, BIG)
        roadmaps.after_turn(org, ceo)
        from pathlib import Path
        write, locked = Path.write_bytes, [True]
        monkeypatch.setattr(Path, "write_bytes", lambda self, b: (_ for _ in ()).throw(PermissionError(13, "locked"))
                            if locked[0] and self.name == "roadmap.md" else write(self, b))
        q = _card(org)
        org.answer(q.id, by="human", answer="C")
        assert q.status == "answered" and "locked" in org.feed[-1].text
        from workforce.decisions import receipt
        assert receipt(org, q).endswith("Workforce puts the old version back as soon as it can.")
        assert "don't build from it" in [e for e in ceo.inbox if e["kind"] == "plan"][-1]["text"]
        n = len(org.feed)
        _tick(org)
        assert not _cards(org) and len(org.feed) == n, "not asked again, and said once"
        locked[0] = False
        _tick(org)
        assert "one hint pack" in (org.root / REL).read_text(encoding="utf-8") and org.roadmaps["files"][REL]["state"] == "approved"
        await org.stop()
    run(go())


def test_the_change_the_boss_asked_for_always_comes_back(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        dated = MAP + "\nLaunch on 2027-03-01.\n"
        _draft(org, ceo, w, d, dated)
        roadmaps.after_turn(org, ceo)
        org.answer(_card(org).id, by="human", answer="B) Change it: launch by 2027-09-01")
        _draft(org, ceo, w, d, dated.replace("03-01", "09-01"))
        roadmaps.after_turn(org, ceo)
        assert len(_cards(org)) == 1
        org.answer(_card(org).id, by="human", answer="A")
        assert _assign(org, ceo, w, d).open
        # Also when the new version only moves a date of the approved one.
        _draft(org, ceo, w, d, dated.replace("03-01", "09-01").replace("one hint", "two hint"))
        roadmaps.after_turn(org, ceo)
        org.answer(_card(org).id, by="human", answer="B: no, only move the launch to October 1, 2027")
        _draft(org, ceo, w, d, dated.replace("2027-03-01", "2027-10-01"))
        roadmaps.after_turn(org, ceo)
        assert "2027-10-01" in _card(org).text.split("\n")[1]
        roadmaps._look_again(org, REL)
        assert len(_cards(org)) == 1, "looking again doesn't take it for a harmless edit"
        await org.stop()
    run(go())


def test_a_rewrite_under_a_new_name_replaces_the_old_card(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        waits = _queued(org, ceo, w, d, "Build")
        org.answer(_card(org).id, by="human", answer="B: no Storefront")
        _draft(org, ceo, w, d, "# Roadmap\n\n## Milestone 1\nA tiny web version on itch, nothing else.\n", "plan/roadmap_v2.md")
        roadmaps.after_turn(org, ceo)
        assert [q.roadmap_for for q in _cards(org)] == ["plan/roadmap_v2.md"]
        org.answer(_cards(org)[0].id, by="human", answer="A")
        roadmaps._look_again(org, REL)
        assert not roadmaps.waiting(org) and _assign(org, ceo, w, d).open and not roadmaps.holds_start(org, waits)
        # Another quarter's is another roadmap.
        assert not roadmaps._same_name("plan/roadmap_q1.md", "plan/roadmap_q2.md")
        assert roadmaps._same_name("plan/roadmap 2026-12-01.md", "plan/Roadmap_final.md")
        # The new one goes away before it's answered: the old one counts again.
        _write(org, MAP.replace("$100", "$700"), "art/roadmap.md")
        roadmaps.scan(org)
        _write(org, MAP.replace("$100", "$800"), "art/roadmap_v2.md")
        roadmaps.scan(org)
        assert [r for r, _ in roadmaps.waiting(org)] == ["art/roadmap_v2.md"]
        (org.root / "art/roadmap_v2.md").unlink()
        roadmaps.scan(org)
        assert [r for r, _ in roadmaps.waiting(org)] == ["art/roadmap.md"]
        await org.stop()
    run(go())


def test_an_emptied_roadmap_counts_as_deleted(tmp_path, monkeypatch):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        for stub in ("", "See docs/plan.md"):
            _draft(org, ceo, w, d)
            roadmaps.after_turn(org, ceo)
            assert _cards(org)
            monkeypatch.setattr(roadmaps, "_bytes", lambda p: None)      # locked for a moment isn't deleted
            org.__dict__.pop("_roadmap_seen")
            roadmaps.scan(org)
            assert _cards(org)
            monkeypatch.undo()
            _write(org, stub)
            assert _assign(org, ceo, w, d).open and not _cards(org) and not roadmaps.waiting(org)
        await org.stop()
    run(go())


def test_asking_for_an_old_roadmap_never_closes_anything(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        _write(org)
        org.roadmaps = {}
        roadmaps.begin(org)
        d = org.directive("Fix the website checkout.", to_id=ceo.id)
        cart = _start(org, ceo, w, d, "Fix cart")
        roadmaps.review(org, REL)
        org.answer(_card(org).id, by="human", answer="C")
        assert d.status == "open" and cart.status == "in_progress"
        # Not even when its own directive is known.
        game = org.directive("Make the game.", to_id=ceo.id)
        org.complete(cart.id, by=w.id, result="ok", ok=True)
        _draft(org, ceo, w, game, rel="game/roadmap.md")
        roadmaps.after_turn(org, ceo)
        org.answer(_card(org, "game/roadmap.md").id, by="human", answer="A")
        build = _start(org, ceo, w, game, "Build")
        roadmaps.review(org, "game/roadmap.md")
        org.answer(_card(org, "game/roadmap.md").id, by="human", answer="C")
        assert game.status == "open" and build.status == "in_progress"
        # A folder Workforce doesn't look in by itself.
        _write(org, rel="archive/roadmap.md")
        roadmaps.scan(org)
        assert "archive/roadmap.md" not in org.roadmaps["files"]
        assert roadmaps.review(org, "archive/roadmap.md").roadmap_for == "archive/roadmap.md"
        await org.stop()
    run(go())


def test_the_plans_card_stops_or_approves_its_roadmap_too(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        e = org.directive("Make it bigger.", to_id=ceo.id, plan=True)
        _draft(org, ceo, w, e, BIG)
        q = plans.submit(org, ceo.id, e.id, steps=STEPS)
        assert "With this roadmap (changed)" in q.text
        org.answer(q.id, by="human", answer="C")
        assert "one hint pack" in (org.root / REL).read_text(encoding="utf-8") and e.status == "closed"
        assert not roadmaps.waiting(org) and _assign(org, ceo, w, d).open
        # The directive closed while its card was open: the Go still counts.
        f = org.directive("Bigger still.", to_id=ceo.id, plan=True)
        _draft(org, ceo, w, f, BIG)
        q = plans.submit(org, ceo.id, f.id, steps=STEPS)
        f.status = "closed"
        org.answer(q.id, by="human", answer="A")
        _tick(org, 99999)
        assert org.roadmaps["files"][REL]["state"] == "approved" and not _cards(org)
        await org.stop()
    run(go())


def test_changes_that_used_to_slip_through():
    def diff(a, b):
        return roadmaps.changed(f"# Roadmap\n{a}\n", f"# Roadmap\n{b}\n")
    for a, b in (("Launch in 3 markets", "Launch in 10 markets"), ("Write 2 novels", "Write 9 novels"), ("2 junior devs", "12 junior devs"),
                 ("Phase 1 may start", "Phase 2 may start"), ("Limited levels", "Unlimited levels"), ("official art", "unofficial art"),
                 ("Online co-op", "~~Online co-op~~"), ("Online co-op", "<del>Online co-op</del>"), ("| Co-op | \u2713 |", "| Co-op | \u2717 |"),
                 ("Written in C#", "Written in C++"), ("Costs 100 \u20ac", "Costs 100 $"), ("macroeconomy", "microeconomy"),
                 ("Status: in progress", "Status: cancelled, no web version")):
        assert diff(a, b) and diff(b, a), (a, b)
    for head in ("Updates after launch", "Status effects", "Sources of income", "History mode", "Progress bar"):
        assert diff(f"## {head}\nNone.", f"## {head}\nNone.\nAds for $500 a month."), head
    for head in ("5. Progress", "Current status", "Overall progress", "Progress log", "Status (2026-12-18)", "Sources and references", "\U0001f4c8 Progress"):
        assert not diff(f"## {head}\nNone.", f"## {head}\nNone.\nPlayer done, 300 words."), head
    for a, b in (("Updated 2026-12-18 14:30", "Updated 2026-12-19 09:05"), ("Updated December 2026", "Updated January 2027"),
                 ("Updated 2026-12-18T14:30:00Z", "Updated 18 December 2026, 3 pm"), ("Seperate levels", "Separate levels"),
                 ("A polishd level", "A polished level"), ("**Status:** waiting for review", "**Status:** in progress")):
        assert not diff(a, b), (a, b)


def test_a_plan_covers_a_roadmap_only_line_by_line(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id, plan=True)
        q = plans.submit(org, ceo.id, d.id, steps=STEPS + ["Engineer: a web build, not a Storefront page"])
        org.answer(q.id, by="human", answer="A")
        same = "# Roadmap\n## Phase 1\n- One-page concept in design/\n## Phase 2\n- A playable round in game/\n"
        _draft(org, ceo, w, d, same, "a/roadmap.md")
        assert org.roadmaps["files"]["a/roadmap.md"]["state"] == "approved"
        for i, more in enumerate(("- iOS and web ads\n", "- A Storefront page\n", "- A playable concept\n")):
            _draft(org, ceo, w, d, same + more, f"b{i}/roadmap.md")
            assert org.roadmaps["files"][f"b{i}/roadmap.md"]["state"] == "new", more
        await org.stop()
    run(go())


def test_only_a_whole_answer_keeps_the_old_one():
    for a in ("Keep the old one", "keep the old one, please.", "Leave it as it was", "Keep old", "keep the approved version"):
        assert roadmaps._KEEP_OLD.fullmatch(a), a
    for a in ("Keep the old engine, the three upgrades are fine", "Keep the old one but add co-op", "Keep the old logo"):
        assert not roadmaps._KEEP_OLD.fullmatch(a) and plans.verdict(a) == ("change", a), a


def test_the_bosss_own_task_and_routines(tmp_path):
    async def go():
        from workforce import routines
        org, ceo, w = await _org(tmp_path)
        org.runtimes[w.id].paused, w.status = False, "idle"      # nothing below gives them a moment to start
        d = org.directive("Make the game.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        build = routines.create(org, by=ceo.id, title="Build", brief="Build the next open item in plan/roadmap.md.",
                                assignee_id=w.id, schedule="daily 09:00")
        mail = routines.create(org, by=ceo.id, title="Inbox", brief="Check the inbox.", assignee_id=w.id, schedule="daily 09:00")
        early = routines.run_now(org, build.id, by=ceo.id)
        early.created_ts -= 60
        poster = org.assign(by="human", assignee_id=ceo.id, title="Birthday poster", instructions="A poster.")
        _draft(org, ceo, w, d, BIG)
        assert not roadmaps.holds_start(org, early), "given out before the change"
        org.cancel_task(early.id, by="human", reason="test")
        late, other = routines.run_now(org, build.id, by=ceo.id), routines.run_now(org, mail.id, by=ceo.id)
        assert roadmaps.holds_start(org, late) and not roadmaps.holds_start(org, other)
        with pytest.raises(Exception, match="give its for_task_id"):
            _assign(org, ceo, w, None)
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Draw it", instructions="x", parent_task_id=poster.id)
        assert t.open and not t.directive_id and not roadmaps.holds_start(org, t)
        roadmaps.after_turn(org, ceo)
        org.answer(_card(org).id, by="human", answer="A")
        assert not roadmaps.holds_start(org, late)
        # Stopped: the routine says why it doesn't run, and nothing sits in a queue.
        org.cancel_task(late.id, by="human", reason="test")
        roadmaps.review(org, REL)
        org.answer(_card(org).id, by="human", answer="C")
        with pytest.raises(Exception, match="you stopped the roadmap plan/roadmap.md"):
            routines.run_now(org, build.id, by=ceo.id)
        await org.stop()
    run(go())


def test_the_ceo_isnt_stuck_while_the_boss_thinks(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        assert org.directive_moving(d)
        decisions.dismiss(org, _card(org).id)
        assert org.directive_moving(d) and not org.stalled_directives(ceo)
        org.roadmaps["files"][REL]["after"] = time.time() - 1
        assert not org.directive_moving(d)
        await org.stop()
    run(go())


def test_switching_it_off_takes_its_cards_away(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        _draft(org, ceo, w, org.directive("Make the game.", to_id=ceo.id))
        roadmaps.after_turn(org, ceo)
        qid = _card(org).id
        await org.stop()
        org, ceo, w = await _org(tmp_path, load=True, roadmap_approval=False)
        assert org.questions[qid].status == "cancelled" and "switched off" in org.questions[qid].withdraw_reason
        await org.stop()
    run(go())


def test_changes_nobody_makes_are_chased_even_with_research_open(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        _assign(org, ceo, w, d, title="Old research", research_only=True)
        org.answer(_card(org).id, by="human", answer="B: smaller")
        n = len([e for e in ceo.inbox if e["kind"] == "nudge"])
        _tick(org, roadmaps.NUDGE_S + 60)
        assert len([e for e in ceo.inbox if e["kind"] == "nudge"]) == n + 1
        await org.stop()
    run(go())


# ------------------------------------------------------------------ found in the second review
def _routine(org, ceo, w, brief, title="Daily build"):
    from workforce import routines
    r = routines.create(org, by=ceo.id, title=title, brief=brief, assignee_id=w.id, schedule="daily 09:00")
    return routines._deliver(org, r, w, time.time())


def test_a_held_worker_never_wakes_itself(tmp_path, monkeypatch):
    async def go():
        org, ceo, w = await _org(tmp_path)
        _write(org, MAP.replace("word puzzle", "business"), "BUSINESS_PLAN.md")
        org.roadmaps = {}
        roadmaps.begin(org)
        d = org.directive("Make the game.", to_id=ceo.id)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        t = _routine(org, ceo, w, "Build the next item in plan/roadmap.md")
        (org.root / "BUSINESS_PLAN.md").unlink()
        calls = []
        for name in ("scan", "_release"):
            real = getattr(roadmaps, name)
            monkeypatch.setattr(roadmaps, name, lambda *a, _n=name, _f=real, **k: (calls.append(_n), _f(*a, **k))[1])
        assert roadmaps.holds_start(org, t) and not calls, "asking only looks"
        for _ in range(3):
            roadmaps.scan(org)
        assert "_release" not in calls, "a file that's still gone is no news"
        org.runtimes[w.id].resume()
        assert await wait_for(lambda: w.activity == "Waiting for your Go on the roadmap")
        assert t.status == "queued"
        await org.stop()
    run(go())


def test_numbered_games_have_their_own_roadmaps(tmp_path):
    same, other = roadmaps._same_name, [("game1_roadmap.md", "game2_roadmap.md"), ("phase 1 roadmap.md", "phase 2 roadmap.md"),
                                        ("roadmap_2026.md", "roadmap_2027.md"), ("a/roadmap.md", "b/roadmap.md")]
    assert not any(same(a, b) for a, b in other)
    assert all(same("roadmap.md", b) for b in ("roadmap_v2.md", "Roadmap (draft 3).md", "roadmap_2.md", "roadmap-2026-12-01.md", "roadmap v1.2 final.md"))

    async def go():
        org, ceo, w = await _org(tmp_path)
        one, two = org.directive("Game one.", to_id=ceo.id), org.directive("Game two.", to_id=ceo.id)
        _draft(org, ceo, w, one, rel="plan/game1_roadmap.md")
        roadmaps.after_turn(org, ceo)
        t = _start(org, ceo, w, two, "Plan game two")
        _write(org, MAP.replace("word puzzle", "puzzles"), "plan/game2_roadmap.md")
        roadmaps.scan(org)
        org.complete(t.id, by=w.id, result="ok", ok=True)
        roadmaps.after_turn(org, ceo)
        assert {q.roadmap_for for q in _cards(org)} == {"plan/game1_roadmap.md", "plan/game2_roadmap.md"}
        org.answer(_card(org, "plan/game2_roadmap.md").id, by="human", answer="C")
        assert two.status == "closed" and one.status == "open" and _card(org, "plan/game1_roadmap.md")
        # Same names, other words, before any answer: both are asked.
        _draft(org, ceo, w, one, "# Roadmap\nA cooking show on video, weekly, with guests.\n", "plan/game1_roadmap_v2.md")
        roadmaps.after_turn(org, ceo)
        assert len(_cards(org)) == 2
        await org.stop()
    run(go())


@pytest.mark.parametrize("tick_first", [True, False])
def test_a_change_made_for_another_directive_holds_both(tmp_path, tick_first):
    async def go():
        org, ceo, w = await _org(tmp_path)
        one = org.directive("Make the game.", to_id=ceo.id)
        _approved(org, ceo, w, one)
        two = org.directive("Add multiplayer.", to_id=ceo.id)
        t = _start(org, ceo, w, two, "Think about servers")
        _write(org, BIG)
        if tick_first:
            roadmaps.scan(org)
        org.complete(t.id, by=w.id, result="ok", ok=True)
        for d in (one, two):
            with pytest.raises(Exception, match="new building work|New building work"):
                _assign(org, ceo, w, d)
        assert not org.roadmaps["files"][REL]["sure"]
        await org.stop()
    run(go())


def test_a_second_edit_doesnt_release_a_held_routine(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        _write(org, BIG)
        t = _routine(org, ceo, w, "Build the next item of the roadmap")      # nothing had looked at the file yet
        assert roadmaps.holds_start(org, t)
        _tick(org)
        org.answer(_card(org).id, by="human", answer="B: make it four")
        _draft(org, ceo, w, d, MAP.replace("one hint pack", "four hint packs"))
        roadmaps.after_turn(org, ceo)
        assert _card(org) and roadmaps.holds_start(org, t)
        org.answer(_card(org).id, by="human", answer="A")
        assert not roadmaps.holds_start(org, t)
        await org.stop()
    run(go())


def test_stop_on_a_roadmap_nobody_linked(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        build = _queued(org, ceo, w, d, "Build prototype")
        writing = _hire(org, ceo, "Writer")
        _start(org, ceo, writing, d, "Notes")
        _write(org)
        _tick(org)
        later = org.directive("Make a poster.", to_id=ceo.id)
        assert roadmaps.holds_start(org, build)
        org.answer(_card(org).id, by="human", answer="C")
        assert d.status == "closed" and build.status == "cancelled" and later.status == "open", "only one request it can be"

        # Two it can be: only work that names the file is cancelled, and the boss hears what's still open.
        more = org.directive("Fix the checkout.", to_id=ceo.id)
        named, cart = _queued(org, ceo, w, more, "Build milestone 1 of art/roadmap.md"), _queued(org, ceo, w, more, "Cart")
        mine = org.assign(by="human", assignee_id=w.id, title="Mine", instructions="Use art/roadmap.md")
        _write(org, MAP.replace("word puzzle", "art"), "art/roadmap.md")
        _tick(org)
        org.answer(_card(org, "art/roadmap.md").id, by="human", answer="C")
        assert named.status == "cancelled" and cart.status == mine.status == "queued" and not roadmaps.holds_start(org, cart)
        assert later.status == more.status == "open"
        line = next(f.text for f in reversed(org.feed) if "art/roadmap.md is stopped" in f.text)
        assert "No request was closed" in line and later.id in line and more.id in line and d.id not in line

        # A card the boss asked for: the same, with one request open.
        org._close_directive(later, "human")
        _write(org, rel="shop/roadmap.md")
        org.roadmaps["files"].pop("shop/roadmap.md", None)
        roadmaps.boss_wrote(org, "shop/roadmap.md")
        shop = _queued(org, ceo, w, more, "Build shop/roadmap.md")
        roadmaps.review(org, "shop/roadmap.md")
        org.answer(_card(org, "shop/roadmap.md").id, by="human", answer="C")
        assert shop.status == "cancelled" and more.status == "open" and "you asked for this card yourself" in org.feed[-1].text
        await org.stop()
    run(go())


def test_mentioning_the_roadmap_isnt_writing_it(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        shop = _hire(org, ceo, "Web developer")
        game, checkout = org.directive("Make the game.", to_id=ceo.id), org.directive("Fix the checkout.", to_id=ceo.id)
        writer = _start(org, ceo, w, game, "Plan the game: milestones into plan/")
        cart = _start(org, ceo, shop, checkout, "Fix cart, in the order the roadmap gives")
        _write(org)
        org.complete(cart.id, by=shop.id, result="ok", ok=True)
        org.complete(writer.id, by=w.id, result="ok", ok=True)
        assert not org.roadmaps["files"][REL]["sure"]
        with pytest.raises(Exception, match="ew building work"):
            _assign(org, ceo, w, game)
        roadmaps.after_turn(org, ceo)
        org.answer(_card(org).id, by="human", answer="C")
        assert game.status == checkout.status == "open"
        await org.stop()
    run(go())


@pytest.mark.parametrize("rel", ["docs/roadmap.md", "plan/mvp_roadmap.md"])
@pytest.mark.parametrize("aside", [False, True])
def test_a_go_on_the_rewrite_settles_the_old_file(tmp_path, rel, aside):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d, e = org.directive("Make the game.", to_id=ceo.id), org.directive("Make the site.", to_id=ceo.id)
        _draft(org, ceo, w, d)
        _draft(org, ceo, w, e, MAP.replace("word puzzle", "site"), "site/roadmap.md")
        roadmaps.after_turn(org, ceo)
        for r in (REL, "site/roadmap.md"):
            org.answer(_card(org, r).id, by="human", answer="B: simpler")
        if aside:                        # something of the boss's own is under way meanwhile
            helper = _hire(org, ceo, "Helper")
            org.start_task(org.assign(by="human", assignee_id=helper.id, title="Ideas", instructions="Anything."), helper)
        _draft(org, ceo, w, d, "# Roadmap\n\n## Milestone 1\nA tiny web version on itch, nothing else.\n", rel)
        _tick(org)
        assert org.roadmaps["files"][REL]["state"] == "changes", "not before the Go"
        org.answer(_card(org, rel).id, by="human", answer="A")
        roadmaps._look_again(org, REL)
        assert [r for r, _ in roadmaps.waiting(org)] == ["site/roadmap.md"] and _assign(org, ceo, w, d).open
        assert any(f"takes the place of {REL}" in f.text for f in org.feed)
        await org.stop()
    run(go())


def test_more_changes_that_slipped_through():
    def diff(a, b):
        return roadmaps.changed(f"# Roadmap\n{a}\n", f"# Roadmap\n{b}\n")
    for s in ("cut from the launch", "scrapped, ship the prototype", "out of scope", "postponed until after launch", "on hold", "cut"):
        assert diff("**Status:** planned", f"**Status:** {s}"), s
    for a, b in (("Levels\nMore levels", "<!-- Levels\nMore levels -->"), ("- [ ] Co-op", "- [-] Co-op"), ("## March\n10 levels", "## March\n20 levels"),
                 ("Levels: 3\nJune launch", "Levels: 30\nJune launch"), ("Ad split 1:10", "Ad split 1:50"), ("Launch in March\n\n3 levels", "Launch in March\n\n30 levels")):
        assert diff(a, b), (a, b)
    for a, b in (("**Status:** planned", "**Status:** in progress"), ("Status: blocked", "Status: done"), ("On June 3 at 10:30", "On June 4, 2027 at 14:00")):
        assert not diff(a, b), (a, b)
    for head in ("Progress (updated 2026-12-20)", "Status (as of Dec 18)", "Progress to date", "Weekly progress", "Project status", "Progress - Week 3", "Change log"):
        assert not diff("## Progress\nNone.", f"## {head}\nPlayer done, 300 words."), head


def test_the_plans_risks_and_what_the_boss_ruled_out_dont_cover(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make a puzzle game. Avoid ads and subscriptions.", to_id=ceo.id, plan=True)
        q = plans.submit(org, ceo.id, d.id, steps=STEPS, risks="Scope creep from multiplayer servers")
        org.answer(q.id, by="human", answer="A")
        for i, more in enumerate(("Ads and subscriptions", "Multiplayer servers", "")):
            _draft(org, ceo, w, d, f"# Roadmap\n1. One-page concept in design/\n2. A playable round in game/\n{more}\n", f"r{i}/roadmap.md")
            assert org.roadmaps["files"][f"r{i}/roadmap.md"]["state"] == ("new" if more else "approved"), more
        await org.stop()
    run(go())


def test_an_html_export_isnt_a_second_roadmap(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        html = "<html><body><h2>Milestone 1</h2><p>One playable round, and one hint pack.</p></body></html>"
        _write(org, html, "plan/roadmap.html")
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        assert [q.roadmap_for for q in _cards(org)] == [REL]
        assert roadmaps.review(org, "plan/roadmap.html").roadmap_for == REL
        org.answer(_card(org).id, by="human", answer="A")
        _write(org, html.replace("one hint", "two hint"), "plan/roadmap.html")
        _draft(org, ceo, w, d, BIG)
        roadmaps.after_turn(org, ceo)
        assert len(_cards(org)) == 1
        org.answer(_card(org).id, by="human", answer="C")
        assert (org.root / REL).read_text(encoding="utf-8") == MAP and d.status == "open"
        _write(org, html, "site/roadmap.html")       # on its own it counts
        roadmaps.scan(org)
        assert "site/roadmap.html" in org.roadmaps["files"]
        await org.stop()
    run(go())


def test_looking_for_roadmaps_skips_other_files_by_name(tmp_path, monkeypatch):
    async def go():
        org, ceo, w = await _org(tmp_path)
        for i in range(50):
            _write(org, "x", f"assets/frames/roadmap_{i}.png")
        _write(org, rel="a/b/roadmap.md")
        _write(org, rel="a/b/c/roadmap.md")
        looked, real = [], roadmaps.is_roadmap
        monkeypatch.setattr(roadmaps, "is_roadmap", lambda o, rel: (looked.append(rel), real(o, rel))[1])
        assert [r for r, _ in roadmaps._find(org)] == ["a/b/roadmap.md"] and not any(x.endswith(".png") for x in looked)
        await org.stop()
    run(go())


def test_the_boss_changes_their_mind_about_a_stopped_roadmap(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        _draft(org, ceo, w, org.directive("Make the game.", to_id=ceo.id))
        roadmaps.after_turn(org, ceo)
        org.answer(_card(org).id, by="human", answer="C")
        other, again = org.directive("Make a new roadmap for a shop.", to_id=ceo.id), org.directive("Build the roadmap after all.", to_id=ceo.id)
        with pytest.raises(Exception, match="The boss stopped"):
            _assign(org, ceo, w, other, title="Build plan/roadmap.md")
        assert _assign(org, ceo, w, again, title="Build plan/roadmap.md").open
        await org.stop()
    run(go())


def test_the_leader_hears_which_ticks_went_with_the_change(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the game.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        _draft(org, ceo, w, d, BIG)
        roadmaps.after_turn(org, ceo)
        _write(org, BIG.replace("- [ ] Player", "- [x] Player").replace("Nothing yet.", "Week 1: player done."))
        _tick(org)
        org.answer(_card(org).id, by="human", answer="C")
        said = next(e["text"] for e in reversed(ceo.inbox) if e["kind"] == "fyi")
        assert "- [x] Player drags letters\nWeek 1: player done." in said
        path = said.rsplit(": ", 1)[1]
        assert "Week 1" in (org.root / path).read_text(encoding="utf-8")
        assert (org.root / REL).read_text(encoding="utf-8") == MAP
        await org.stop()
    run(go())


def test_stop_after_the_roadmap_s_own_request_was_closed(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        app, shop = org.directive("Make the app", to_id=ceo.id), org.directive("Write me a roadmap for a shop", to_id=ceo.id)
        job = _assign(org, ceo, w, app, "Build the menu")
        _draft(org, ceo, w, shop, rel="shop/roadmap.md")
        if not _cards(org):
            _tick(org)
        assert org.roadmaps["files"]["shop/roadmap.md"]["sure"]
        org._close_directive(shop, ceo.id)
        org.answer(_card(org, "shop/roadmap.md").id, by="human", answer="C) Stop this work")
        assert app.status == "open" and job.open
        assert org.roadmaps["files"]["shop/roadmap.md"]["state"] == "stopped"
        assert "stopped the roadmap shop/roadmap.md" in [e for e in ceo.inbox if e["kind"] == "plan"][-1]["text"]
        await org.stop()
    run(go())


@pytest.mark.parametrize("by", ["human", "routine"])
def test_stop_never_closes_a_request_the_roadmap_wasnt_for(tmp_path, by):
    async def go():
        org, ceo, w = await _org(tmp_path)
        other = _hire(org, ceo, "Marketer")
        d = org.directive("Make the app", to_id=ceo.id)
        job = _start(org, ceo, w, d, "Build the menu")
        t = org.assign(by="human", assignee_id=other.id, title="Ideas", instructions="Write a roadmap for the shop.")
        if by == "routine":
            t.assigned_by, t.routine_id = ceo.id, "rt_1"
        org.start_task(t, other)
        _write(org, rel="shop/roadmap.md")
        org.complete(t.id, by=other.id, result="Written.", ok=True)
        if not _cards(org):
            _tick(org)
        org.answer(_card(org, "shop/roadmap.md").id, by="human", answer="C) Stop this work")
        assert d.status == "open" and job.status == "in_progress"
        await org.stop()
    run(go())


def test_stopping_a_second_roadmap_leaves_the_approved_one_going(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("Make the app", to_id=ceo.id)
        _approved(org, ceo, w, d)
        job = _start(org, ceo, w, d, "Build the menu")
        other = _hire(org, ceo, "Marketer")
        _draft(org, ceo, other, d, MAP.replace("word puzzle", "marketing"), "marketing/marketing_roadmap.md")
        if not _cards(org):
            _tick(org)
        org.answer(_card(org, "marketing/marketing_roadmap.md").id, by="human", answer="C) Stop this work")
        assert d.status == "open" and job.status == "in_progress"
        assert "another roadmap" in [f for f in org.feed if f.kind == "system"][-1].text
        await org.stop()
    run(go())


def test_progress_in_a_table_is_not_a_change():
    row = "| Milestone | What | Status |\n|---|---|---|\n| 1 | Prototype, one playable round | {} |\n"
    for s in ("In progress", "Done", "Pending", "Blocked"):
        assert not roadmaps.changed(row.format("Planned"), row.format(s)), s
    for s in ("Cut", "On hold", "Dropped", "[-]", "\u274c"):
        assert roadmaps.changed(row.format("Planned"), row.format(s)), s
    assert roadmaps.changed(row.format("Planned"), row.format("Planned").replace("one playable", "two playable"))


@pytest.mark.parametrize("how", ["had it before", "boss wrote it", "earlier request"])
@pytest.mark.parametrize("finished", [False, True])
def test_stop_never_cancels_work_from_a_roadmap_the_boss_approved_before(tmp_path, how, finished):
    async def go():
        org, ceo, w = await _org(tmp_path)
        if how == "earlier request":
            first = org.directive("Make the app", to_id=ceo.id)
            _approved(org, ceo, w, first)
            org._close_directive(first, ceo.id)
        else:
            _write(org)
            if how == "boss wrote it":
                roadmaps.boss_wrote(org, REL)
            else:
                org.roadmaps = {}
                roadmaps.begin(org)
        assert org.roadmaps["files"][REL]["state"] == "approved"
        d = org.directive("Next milestone please", to_id=ceo.id)
        job, queued = _start(org, ceo, w, d, "Build milestone 2"), _queued(org, ceo, w, d, "Build milestone 3")
        other = _hire(org, ceo, "Marketer")
        _draft(org, ceo, other, d, MAP.replace("word puzzle", "marketing"), "marketing/marketing_roadmap.md")
        if not _cards(org):
            _tick(org)
        if finished:                     # while the card waited
            org.complete(job.id, by=w.id, result="Built.", ok=True)
        org.answer(_card(org, "marketing/marketing_roadmap.md").id, by="human", answer="C) Stop this work")
        assert d.status == "open" and job.status == ("done" if finished else "in_progress") and queued.open
        assert f"another roadmap you approved, {REL}" in [f for f in org.feed if f.kind == "system"][-1].text
        await org.stop()
    run(go())


def test_stop_cancels_the_waiting_build_also_when_something_else_was_going_on(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        helper = _hire(org, ceo, "Helper")
        org.start_task(org.assign(by="human", assignee_id=helper.id, title="Ideas", instructions="Anything."), helper)
        d = org.directive("Make the app", to_id=ceo.id)
        build = _queued(org, ceo, w, d, "Build the prototype")
        _draft(org, ceo, w, d)
        if not _cards(org):
            _tick(org)
        org.answer(_card(org).id, by="human", answer="C) Stop this work")
        assert build.status == "cancelled" and d.status == "open"
        await org.stop()
    run(go())


def test_recording_progress_is_not_a_change():
    item, head = "- [ ] Player drags letters\n", "## Milestone 1: Prototype\n"
    for text in (
            MAP.replace(item, "- [x] Player drags letters (done 2026-12-20, see [report](notes/drag.md))\n"),
            MAP.replace(item, "- [x] Player drags letters \u2014 done: notes/drag.md\n"),
            MAP.replace(item, "- [x] Player drags letters (see notes/drag.md)\n"),
            MAP.replace(head, head + "Status today (2026-12-20): built, not passed.\n"),
            MAP.replace(head, head + "- Done 2026-12-20: see notes/drag.md\n"),
            MAP.replace("## Progress", "## Where we are\n- Built, not passed yet.\n\n## Progress")):
        assert not roadmaps.changed(MAP, text), text
    for text in (
            MAP.replace(item, "- [ ] Player drags letters (and words)\n"),
            MAP.replace(item, "- [x] Player drags letters (done, but no sound)\n"),
            MAP.replace(item, "- [ ] Player drags letters - finished art for ten levels\n"),
            MAP.replace(head, head + "Status (2026-12-20): hint pack cut.\n"),
            MAP.replace(head, head + "Done: ten rounds playable.\n"),
            MAP.replace(head, head + "Status 2026-12-20: engine is now Unity, budget is $5000\n"),
            MAP.replace(head, head + "Update 2026-12-20: hint pack no longer planned\n"),
            MAP.replace(item, "- [ ] Player drags letters (done; next also build 40 levels and a shop for $500)\n"),
            MAP.replace(item, "- [ ] Player drags letters - done in Unity with online multiplayer\n"),
            MAP.replace(item, "- [ ] Player drags letters (see notes/x.md: now 40 levels)\n"),
            MAP.replace("## Progress", "## Where we are\nMilestone 2 now is an online shop for $500\n\n## Progress")):
        assert roadmaps.changed(MAP, text), text


def test_writing_in_what_the_boss_said_is_not_asked_again(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        org.directive("Use a paper look for the letters. No online scores.", to_id=ceo.id)
        head = "## Milestone 2: Vertical slice\n"
        wrote = MAP.replace(head, head + "- Use a paper look for the letters.\n")
        _draft(org, ceo, w, d, wrote)
        roadmaps.after_turn(org, ceo)
        assert not _cards(org) and org.roadmaps["files"][REL]["state"] == "approved"
        assert _assign(org, ceo, w, d).open
        _draft(org, ceo, w, d, wrote.replace(head, head + "- Online scores.\n- A daily puzzle.\n"))
        roadmaps.after_turn(org, ceo)
        said = _card(org).text.split("\n")[1]
        assert "Online scores" in said and "daily puzzle" in said and "paper" not in said
        await org.stop()
    run(go())


def test_what_the_boss_said_counts_only_word_for_word():
    def said(text):
        return [ln for ln in roadmaps._lines(text) if len(ln) >= 3]
    for boss, wrote in (("3 levels free and 10 paid", "10 free and 3 paid"), ("Phaser, not Unity", "Unity, not Phaser"),
                        ("Avoid online scores", "Add online scores"), ("Avoid online scores", "Online scores")):
        assert roadmaps.changed("# Roadmap\n", f"# Roadmap\n{wrote}\n", said(boss)), wrote
    assert not roadmaps.changed("# Roadmap\n", "# Roadmap\n- Phaser, not Unity.\n", said("Phaser, not Unity"))


def test_a_boss_question_is_never_written_into_the_plan(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        org.directive("Could we show online scores? Show a daily puzzle.", to_id=ceo.id)
        assert roadmaps._said(org, REL) == [["show", "daily", "puzzle"]]
        await org.stop()
    run(go())


def test_changes_a_plain_word_list_would_miss():
    def diff(a, b):
        return roadmaps.changed(f"# Roadmap\n{a}\n", f"# Roadmap\n{b}\n")
    table = "| Item | Now | Later |\n|---|---|---|\n| Art | {} | {} |\n"
    for a, b in ((table.format("$500", ""), table.format("", "$500")), (table.format("\u2713", ""), table.format("", "\u2713")),
                 (table.format("x", ""), table.format("", "x")), ("1. Paper\n2. App", "2. Paper\n1. App"),
                 ("Packs of 10/20/50", "Packs of 10/20/90"), ("Print in March 20 copies", "Print in March 90 copies"),
                 ("One county fair", "One country fair"), ("Sign the contact", "Sign the contract"),
                 ("Spend < $500", "Spend > $500")):
        assert diff(a, b) and diff(b, a), (a, b)
    for a, b in ((table.format("$500", ""), table.format("$500", "\u2705 2026-12-20")),
                 (table.format("$500", ""), "|Item|Now|Later|\n|:--|--:|--|\n|  Art  |  $500  |  |\n"),
                 ("1. Paper\n2. App\n3. Shop", "- [x] Paper\n1. App\n2. Shop"), ("1. Paper\n1. App", "1. Paper\n2. App"),
                 ("Print on March 20.", "Print on April 3, 2027."), ("Ship 3/12/2026", "Ship 4/1/2027"),
                 ("Seperate levels", "Seperate  levels"), ("Comming soon, form the team", "Coming soon, form the team")):
        assert not diff(a, b), (a, b)


def test_ordinary_ticks_and_dates_stay_quiet():
    def diff(a, b):
        return roadmaps.changed(f"# Roadmap\n{a}\n", f"# Roadmap\n{b}\n")
    row = "| Item | Planned | Done |\n|---|---|---|\n| App | {} | {} |\n"
    for a, b in ((("planned", ""), ("\u2705", "")), (("", ""), ("", "\u2705")), (("", "[ ]"), ("", "[x]"))):     # one filled cell
        assert not diff(row.format(*a), row.format(*b)), (a, b)
    for a, b in (("\u2705", "done"), ("done", "\u2705")):
        assert not diff(row.format("$5", a), row.format("$5", b)), (a, b)
    for a, b in (("Launch June 3 in shops", "Launch June 9 in shops"), ("June 3 launch", "June 9 launch"),
                 ("App by 3/6/26", "App by 9/6/26"), ("App (done 3/6/26)", "App (done 9/6/26)"),
                 ("App (done June 3)", "App (done June 9)")):
        assert not diff(a, b), (a, b)
    for a, b in (("Print in March 20 copies", "Print in March 90 copies"), ("Packs of 10/20/50", "Packs of 10/20/90")):
        assert diff(a, b), (a, b)


def test_approved_work_goes_on_while_a_change_to_the_roadmap_waits(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        _write(org, MAP.replace("one hint pack", "three hint packs"))
        roadmaps.scan(org)
        say = lambda line, title="Build it": org.assign(by=ceo.id, assignee_id=w.id, title=title, directive_id=d.id,
                                                        instructions=f"Do it.\nApproved roadmap: {line}")
        with pytest.raises(Exception, match="Call send_roadmap"):       # the boss has no card yet
            say("- [ ] Player drags letters")
        out = await _call(org, ceo, "send_roadmap", {"path": REL, "first": "a", "next": "b", "choices": "c", "changes": "More hints."})
        assert "Approved roadmap: " in out and "Approved roadmap: " in roadmaps.note(org, ceo)
        with pytest.raises(Exception, match="Approved roadmap: "):
            _assign(org, ceo, w, d)
        for line in ("Scope: one playable round, three hint packs.", "Scope: one playable round, one hint pack.", "Player", "A shop with coins",
                     "## Milestone 2: Vertical slice", "Milestone 2: Vertical slice", "- [ ] Player drags letters"):
            with pytest.raises(Exception, match="waits for the boss's Go"):
                say(line)
        with pytest.raises(Exception, match="waits for the boss's Go"):
            say("One polished area with a bonus round.", title="Build three hint packs")
        with pytest.raises(Exception, match="mentions what only the change has .packs, three"):
            say("One polished area with a bonus round.\nLeave the three packs out.")
        with pytest.raises(Exception, match="isn't one from an unchanged section"):      # one good quote doesn't carry a second item
            say("One polished area with a bonus round.\nApproved roadmap: Scope: one playable round, three hint packs.")
        assert say('"One polished area with a bonus round."').open and say("- Storefront costs $100 per game.").open
        org.answer(_card(org).id, by="human", answer="B more fun")
        with pytest.raises(Exception, match="wants changes"):
            say("- [ ] Player drags letters")
        await org.stop()
    run(go())


@pytest.mark.parametrize("before, after", [
    ("| Feature | In | Out |\n| --- | --- | --- |\n| Build bonus levels | yes | no |", "| Feature | Out | In |\n| --- | --- | --- |\n| Build bonus levels | yes | no |"),
    ("## In\n### Extras\nBuild bonus levels now", "## Out\n### Extras\nBuild bonus levels now"),
    ("## Limits\nOnly for Android.\n### Package\nBuild bonus levels now", "## Limits\nOnly for iOS.\n### Package\nBuild bonus levels now"),
    ("## One\nBuild bonus levels now\n## Two\nBuild a small shop", "## Two\nBuild a small shop\n## One\nBuild bonus levels now")])
def test_a_line_whose_meaning_the_change_moved_isnt_approved_work(tmp_path, before, after):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _draft(org, ceo, w, d, MAP + "\n" + before + "\n" if before.startswith("#") else MAP.replace("## Progress", before + "\n\n## Progress"))
        roadmaps.after_turn(org, ceo)
        org.answer(_card(org).id, by="human", answer="A")
        now = (org.root / REL).read_text(encoding="utf-8")
        _draft(org, ceo, w, d, now.replace(before, after) + "\n")
        roadmaps.after_turn(org, ceo)
        assert _card(org)
        with pytest.raises(Exception, match="waits for the boss's Go"):
            org.assign(by=ceo.id, assignee_id=w.id, title="Go on", directive_id=d.id,
                       instructions="Do it.\nApproved roadmap: " + next(x for x in before.splitlines() if "bonus" in x))
        await org.stop()
    run(go())


def test_a_rule_under_the_title_holds_for_every_section():
    from types import SimpleNamespace as NS
    text = "# Roadmap: app\nRevised {}.\n{}\n## Package\nBuild the release package for the target platform.\n"
    def may(monkey, *new):
        kept = {"ok": text.format("for design v2.5", "Only build for Android."), "sent": text.format(*new)}
        monkey.setattr(roadmaps, "_kept", lambda org, rel, kind: kept[kind])
        return roadmaps._agreed(NS(questions={"q": NS(status="open")}), REL, {"ok": True, "state": "pending", "qid": "q"},
                                "Go on.\nApproved roadmap: Build the release package for the target platform.")[0]
    with pytest.MonkeyPatch.context() as monkey:
        assert may(monkey, "for design v2.6", "Only build for Android.")
        for now in (("for design v2.5", "Only build for iOS."), ("for design v2.5, iOS only", "Only build for Android."),
                    ("for design v2.5", "Only build for Android.\nVersion 1 ships on iOS only.")):
            assert not may(monkey, *now)


def _ops(diff):
    return [(r["op"], r["section"], " ".join(t for t, d in r["was"] if d), " ".join(t for t, d in r["now"] if d)) for r in diff["rows"]]


def test_the_changes_are_listed_one_by_one_with_the_different_words_marked():
    new = MAP.replace("one hint pack", "three hint packs").replace("- [ ] 500 words load in a second\n", "") \
        .replace("One polished area", "- Weekly puzzle by email\n\nOne polished area").replace("- [ ] Player", "- [x] Player") \
        .replace("Nothing yet.", "The engine is chosen and the first screen works.")
    diff = roadmaps.changes(MAP, new)
    assert _ops(diff) == [("changed", "Milestone 1: Prototype", "one hint pack.", "three hint packs."),
                          ("gone", "Milestone 1: Prototype", "", ""), ("new", "Milestone 2: Vertical slice", "", "")], \
        "a tick and the progress log aren't changes"
    assert diff["rows"][1]["was"] == [["500 words load in a second", False]] and not diff["more"] and not diff["long"]


def test_a_difference_far_into_a_long_line_is_still_shown():
    line = "Scope: " + "a calm puzzle for the evening with friends and family at home " * 12
    diff = roadmaps.changes("# Roadmap\n" + line + "for $5.\n", "# Roadmap\n" + line + "for $900.\n")
    (row,) = diff["rows"] or [None]
    assert row["was"][-1] == ["$5.", True] and row["now"][-1] == ["$900.", True]
    assert row["was"][0][0] == line + "for"
    (said,) = roadmaps.what_changed(diff)
    assert "$5." in said and "$900." in said and len(said) < 260


def test_moved_wrapped_struck_and_secret_lines():
    base = "# Roadmap\n\n## First\n- Build the kite frame\n- Sew the long tail\n- Paint the paper sail\n\nWe sell to families who\nfly kites at the beach.\n"
    assert roadmaps.changes(base, base.replace("families who\nfly", "families\nwho fly"))["rows"] == [], "only wrapped elsewhere"
    swapped = base.replace("- Build the kite frame\n", "").replace("- Paint the paper sail\n", "- Paint the paper sail\n- Build the kite frame\n")
    assert [r["op"] for r in roadmaps.changes(base, swapped)["rows"]] == ["moved"]
    struck = roadmaps.changes(base, base.replace("Sew the long tail", "~~Sew the long tail~~"))["rows"]
    assert len(struck) == 1 and "crossed out" in str(struck[0]["now"])
    key = "sk-ant-api03-" + "Ab3" * 30
    assert key not in str(roadmaps.changes(base, base + f"\n- Use the key {key}\n"))


def test_many_changes_are_counted_and_a_huge_file_says_so():
    more = MAP + "\n".join(f"- Puzzle pack {i} about {w}" for i, w in enumerate(["birds", "trains", "soup"] * 20)) + "\n"
    diff = roadmaps.changes(MAP.replace("## Progress\nNothing yet.\n", ""), more.replace("## Progress\nNothing yet.\n", ""))
    assert len(diff["rows"]) == roadmaps.MAX_ROWS and diff["more"] == 60 - roadmaps.MAX_ROWS
    huge = roadmaps.changes(MAP, MAP + "- one more line\n" * roadmaps.MAX_LINES)
    assert huge == {"rows": [], "more": 0, "long": True} and roadmaps.what_changed(huge)


def test_the_card_carries_its_changes_through_a_restart_an_edit_and_the_answer(tmp_path):
    async def main():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _approved(org, ceo, w, d)
        _draft(org, ceo, w, d, MAP.replace("one hint pack", "three hint packs"))
        await _call(org, ceo, "send_roadmap", {"path": REL, "first": "A round", "next": "Bonus", "key_choices": "Phaser",
                                               "changes": "Players ran out of hints."})
        q = _card(org)
        (diff,) = q.to_dict()["roadmap_changes"]
        assert diff["path"] == REL and diff["why"] == "Players ran out of hints." and _ops(diff)[0][3] == "three hint packs."

        q.roadmap_changes = []       # a card from before this
        roadmaps.begin(org)
        assert q.roadmap_changes == [diff]
        (row,) = decisions.inbox([org])["questions"]
        assert row["roadmap_for"] == REL and row["roadmap_changes"] == [diff]

        (org.root / REL).write_text(MAP.replace("one hint pack", "nine hint packs"), encoding="utf-8")
        roadmaps.boss_wrote(org, REL)
        assert _ops(q.roadmap_changes[0])[0][3] == "nine hint packs.", "the boss's own edit is what a Go approves now"
        org.answer(q.id, by="human", answer="A) Go")
        assert decisions.history([org], {})["questions"][0]["roadmap_changes"][0]["rows"]
        await org.stop()
    run(main())


def test_a_plans_card_lists_what_its_roadmap_changes(tmp_path):
    async def main():
        org, ceo, w = await _org(tmp_path)
        _approved(org, ceo, w, org.directive("We make phone games.", to_id=ceo.id))
        d = org.directive("Plan the second game with a bigger budget.", to_id=ceo.id, plan=True)
        _draft(org, ceo, w, d, MAP.replace("$100 per game", "$250 per game"))
        await _call(org, ceo, "submit_plan", {"directive_id": d.id, "steps": STEPS})
        q = org.questions[d.plan["qid"]]
        assert q.plan_for == d.id and _ops(q.roadmap_changes[0])[0][2:] == ("$100", "$250")
        await org.stop()
    run(main())


def _seen(old, new):
    text = lambda parts: " ".join(t for t, _ in parts)
    return [(r["op"], text(r["was"]), text(r["now"])) for r in roadmaps.changes(old, new)["rows"]]


def test_reordered_repeated_table_and_empty_lines_are_all_listed():
    assert _seen("1. Launch\n2. Test\n- Buy ads", "2. Launch\n1. Test\n- Stop ads") == \
        [("changed", "1. Launch", "2. Launch"), ("changed", "2. Test", "1. Test"), ("changed", "Buy ads", "Stop ads")]
    assert _seen("1. Launch\n2. Test\n- Buy ads", "3. Launch\n2. Test\n- Stop ads") == \
        [("changed", "1. Launch", "3. Launch"), ("changed", "Buy ads", "Stop ads")]
    twice = _seen("- Buy ads\n- Buy ads\n- Test release\n- Test shipping", "- Test release\n- Test shipping\n- Buy ads")
    assert sorted(op for op, *_ in twice) == ["gone", "moved"]
    head = "| Item | Now | Later |\n|---|---|---|\n"
    assert _seen(head + "| Ads | $50 | |\n", head + "| Ads | | $75 |\n") == \
        [("changed", "Ads \u00b7 Now: $50 \u00b7 Later: (empty)", "Ads \u00b7 Now: (empty) \u00b7 Later: $75")]
    assert len(_seen("- Start", "- Start\n- ``")) == 1


def test_a_go_with_a_remark_approves_the_roadmap(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("We make phone games.", to_id=ceo.id)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        ceo.inbox.clear()
        org.answer(_card(org).id, by="human", answer="A) Go, gamepad support isn't a priority")
        assert org.roadmaps["files"][REL]["state"] == "approved" and not _cards(org)
        text = [e for e in ceo.inbox if e["kind"] == "plan"][-1]["text"]
        assert "gamepad support isn't a priority" in text and "don't rewrite or resend the roadmap" in text
        assert "Your remark was passed to" in org.feed[-1].text
        await org.stop()
    run(go())


DRAFT = "plan/roadmap-draft.md"
BIGGER = MAP.replace("one hint pack", "two hint packs").replace("One polished area with a bonus round.", "Three areas and a shop.")


def test_a_draft_they_approved_counts_when_it_is_copied_into_the_main_file(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("A word puzzle", to_id=ceo.id)
        _approved(org, ceo, w, d)
        _draft(org, ceo, w, d, BIGGER, DRAFT)
        await _call(org, ceo, "send_roadmap", {"path": DRAFT})
        org.answer(_card(org, DRAFT).id, by="human", answer="A) Go")
        cards = len(_cards(org))
        _draft(org, ceo, w, d, BIGGER)                       # copied as it is: nothing to ask
        assert org.roadmaps["files"][REL]["state"] == "approved" and len(_cards(org)) == cards
        _draft(org, ceo, w, d, BIGGER.replace("500 words", "900 words"))
        await _call(org, ceo, "send_roadmap", {"path": REL})
        rows = _card(org).roadmap_changes[0]["rows"]
        assert len(rows) == 1 and "900" in str(rows), "only what they haven't approved"
        org.answer(_card(org).id, by="human", answer="C) Keep the old one")
        assert "Three areas" in (org.root / REL).read_text(encoding="utf-8"), "the old one is what they approved last"
        await org.stop()
    run(go())


def test_an_older_draft_never_undoes_a_newer_approval(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("A word puzzle", to_id=ceo.id)
        _approved(org, ceo, w, d)
        _draft(org, ceo, w, d, BIGGER, DRAFT)
        await _call(org, ceo, "send_roadmap", {"path": DRAFT})
        org.answer(_card(org, DRAFT).id, by="human", answer="A) Go")
        final = BIGGER.replace("Three areas and a shop.", "Three areas, no shop.")
        _draft(org, ceo, w, d, final)
        await _call(org, ceo, "send_roadmap", {"path": REL})
        org.answer(_card(org).id, by="human", answer="A) Go")
        _draft(org, ceo, w, d, BIGGER)                       # back to the older draft: that is a change
        assert org.roadmaps["files"][REL]["state"] == "new"
        await org.stop()
    run(go())


def test_after_change_it_the_card_leads_with_what_is_new(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("A word puzzle", to_id=ceo.id)
        _approved(org, ceo, w, d)
        _draft(org, ceo, w, d, BIGGER)
        await _call(org, ceo, "send_roadmap", {"path": REL})
        first = _card(org)
        assert len(first.roadmap_changes[0]["rows"]) == 3 and not any(r.get("seen") for r in first.roadmap_changes[0]["rows"])
        org.answer(first.id, by="human", answer="B) Change it: load faster")
        _draft(org, ceo, w, d, BIGGER.replace("load in a second", "load in half a second"))
        await _call(org, ceo, "send_roadmap", {"path": REL})
        rows = _card(org).roadmap_changes[0]["rows"]
        assert [bool(r.get("seen")) for r in rows] == [False, True, True, True] and "half" in str(rows[0])
        org.answer(_card(org).id, by="human", answer="A) Go")
        _draft(org, ceo, w, d, BIGGER.replace("load in a second", "load in two seconds"))
        await _call(org, ceo, "send_roadmap", {"path": REL})
        rows = _card(org).roadmap_changes[0]["rows"]
        assert len(rows) == 1 and not rows[0].get("seen"), "a Go settles all of it"
        await org.stop()
    run(go())


def test_the_same_line_added_once_more_is_new(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        d = org.directive("A word puzzle", to_id=ceo.id)
        _approved(org, ceo, w, d)
        end = "- [ ] 500 words load in a second\n"
        once = MAP.replace(end, end + "- Buy one server.\n- Test performance.\n")
        _draft(org, ceo, w, d, once)
        await _call(org, ceo, "send_roadmap", {"path": REL})
        org.answer(_card(org).id, by="human", answer="B) Change it: load faster")
        _draft(org, ceo, w, d, once.replace("- Test perf", "- Buy one server.\n- Hire a designer.\n- Test perf"))
        await _call(org, ceo, "send_roadmap", {"path": REL})
        rows = [(str(r["now"]), bool(r.get("seen"))) for r in _card(org).roadmap_changes[0]["rows"]]
        assert sorted(seen for text, seen in rows if "server" in text) == [False, True]
        assert [seen for text, seen in rows if "designer" in text] == [False]
        await org.stop()
    run(go())


def test_the_receipt_for_keeping_the_old_roadmap(tmp_path):
    async def go():
        from workforce.decisions import receipt
        org, ceo, w = await _org(tmp_path)
        d = org.directive("A word puzzle", to_id=ceo.id)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        q = org.answer(_card(org).id, by="human", answer="A")
        assert receipt(org, q).startswith("Roadmap approved.")
        _draft(org, ceo, w, d, MAP.replace("- [ ] Player", "- [ ] Sell mugs too\n- [ ] Player"))
        await _call(org, ceo, "send_roadmap", {"path": REL})
        q = org.answer(_card(org).id, by="human", answer="C) Keep the old one")
        assert receipt(org, q) == "You kept the old roadmap. The change is dropped."
        await org.stop()
    run(go())


def test_the_receipt_when_the_file_changed_before_the_go(tmp_path):
    async def go():
        from workforce.decisions import receipt
        org, ceo, w = await _org(tmp_path)
        d = org.directive("A word puzzle", to_id=ceo.id)
        _draft(org, ceo, w, d)
        roadmaps.after_turn(org, ceo)
        card = _card(org)
        _write(org, BIGGER, REL)
        q = org.answer(card.id, by="human", answer="A")
        assert org.roadmaps["files"][REL]["state"] != "approved"
        assert receipt(org, q).startswith("You approved the version on the card. The file has changed since")
        await org.stop()
    run(go())


def test_card_summary_keeps_sentences_and_counts_omitted_rows(monkeypatch):
    sentence = "Keep the first version small; " + "include every step in the checklist " * 8 + "until launch."
    assert roadmaps._line(sentence + " Later work follows.") == sentence
    assert roadmaps._line(sentence) == sentence
    monkeypatch.setattr(roadmaps, "MAX_CARD_CHARS", 30)
    diff = roadmaps.changes("# Roadmap\n", "# Roadmap\n- Make a map.\n- " + sentence)
    assert len(diff["rows"]) == 1 and diff["more"] == 1
    assert roadmaps.what_changed(diff)[-1] == "and 1 more"
