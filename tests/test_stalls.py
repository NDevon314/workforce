"""Stalls: a leader that leaves an open directive with nothing moving is woken again, then escalated; an idle company
with an open directive gets its owner woken; the CEO hears about briefs the Chief of Staff sends below it."""
from types import SimpleNamespace

import asyncio
import time

import pytest

from conftest import make_cfg, run, wait_for

from workforce import artifacts
from workforce.models import Agent, Directive, Question, Task
from workforce.org import Org
from workforce.providers.base import Provider, ProviderError, Reply, ToolCall
from workforce.tools import ToolError
from workforce.tools.improve import COMMS_TOOLS


class Scripted(Provider):
    """A brain that plays back replies: None = an empty reply (no text, no tool calls)."""
    name = "scripted"

    def __init__(self, replies):
        super().__init__({"model": "scripted"})
        self.replies = list(replies)
        self.seen: list[str] = []

    async def chat(self, system, messages, tools):
        self.seen.append(messages[-1].get("content") or "")
        r = self.replies.pop(0) if self.replies else None
        if r is None:
            return Reply()
        return Reply(text="ok", tool_calls=[ToolCall(f"s{len(self.seen)}", n, a) for n, a in r])


async def _setup(tmp_path, replies, **limits):
    cfg = make_cfg(tmp_path)
    cfg["limits"].update(limits)
    org = Org(cfg)
    await org.start(load=False)
    ceo, comms = org.top_leaders()[0], org.comms_agent()
    lead = org.hire(kind="leader", tier="local_lead", title="Documentation Lead", specialty="Docs",
                    parent_id=ceo.id, by="human")
    brain = Scripted(replies)
    org.runtimes[lead.id]._providers["local_lead"] = brain
    org.cfg["tiers"]["local_lead"]["real_provider"] = "ollama"   # mock mode hides it; the escalation text reads it
    # the boss's own words, held by the Chief of Staff (not delivered, so it doesn't take a turn)
    org.directives["dr_boss"] = Directive("dr_boss", "Go ahead.", comms.id)
    return org, ceo, comms, lead, brain


def test_stalled_leader_is_woken_then_escalated(tmp_path):
    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [], stall_retries=2)
        d = org.directive("Green light: publish the colouring book.", to_id=lead.id, by=comms.id, origin_id="dr_boss")
        # flagged stuck (the demo CEO may fire it right away, which clears the flag, so read the log)
        assert await wait_for(lambda: lead.times_stuck >= 1)
        assert lead.turns == 3 and lead.stalls == 3, "first turn plus two retries"
        assert sum("SYSTEM CHECK" in m and d.id in m and comms.name in m for m in brain.seen) == 2
        why = next(e.text for e in lead.log if e.text.startswith("STUCK:"))
        assert "Stalled on directive" in why and "local model" in why
        # its boss gets the stuck alert and the usual flow acts on it (the demo CEO fires and replaces)
        assert await wait_for(lambda: bool(lead.replaced_by)), "its boss acted on the alert"
        assert org.directives[d.id].to_id == lead.replaced_by, "the replacement inherits the open directive"
        await org.stop()
    run(go())


def test_nudge_gets_the_report_out(tmp_path):
    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [None], stall_retries=2)
        brain.replies.append([("report_to_boss", {"message": "Docs are done.", "close_directive": True})])
        d = org.directive("Write the docs.", to_id=lead.id, by=comms.id, origin_id="dr_boss")
        assert await wait_for(lambda: d.status == "closed")
        assert sum("SYSTEM CHECK" in m for m in brain.seen) == 1 and not lead.stuck
        await org.stop()
    run(go())


def test_a_task_a_leader_says_it_handed_over_but_didnt(tmp_path):
    async def go():
        org, ceo, comms, lead, brain = await _setup(
            tmp_path, [[("end_turn", {"summary": "Gave the opening hours fix to the Writer."})]], stall_retries=2)
        writer = org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=lead.id, by="human")
        org.runtimes[writer.id].paused = True               # keeps what it's given
        org.runtimes[writer.id].resume_evt.clear()
        brain.replies.append([("assign_task", {"agent_id": writer.id, "title": "Fix the opening hours", "instructions": "One line."}),
                              ("end_turn", {"summary": "Handed over."})])
        t = org.assign(by=ceo.id, assignee_id=lead.id, title="Fix the opening hours", instructions="One sentence.")
        assert await wait_for(lambda: any(x.assignee_id == writer.id for x in org.tasks.values()))
        assert await wait_for(lambda: lead.turns == 2 and lead.status == "waiting")
        nudges = [m for m in brain.seen if "SYSTEM CHECK" in m]
        assert len(nudges) == 1 and t.id in nudges[0] and "nobody is working on it" in nudges[0]
        assert t.open and not lead.stalls and not org.stalled_tasks(lead), "its team has the work now"
        await org.stop()
    run(go())


def test_finished_parts_are_read_not_handed_out_again(tmp_path):
    """A lead that looks something up and ends its turn in the same step never sees the answer. It was then told to hand the
    task over, and had the same work done four times."""
    async def go():
        look = [("list_files", {}), ("end_turn", {"summary": "Reviewing the result."})]
        org, ceo, comms, lead, brain = await _setup(tmp_path, [], stall_retries=2)
        writer = org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=lead.id, by="human")
        t = Task("tk_1", "Opening hours", "Correct them everywhere.", ceo.id, lead.id, status="in_progress")
        org.tasks[t.id] = t
        assert "Hand it over now" in org.task_stall_note(lead, t)
        org.tasks["tk_2"] = Task("tk_2", "Correct the hours", "", lead.id, writer.id, status="done", parent_task_id=t.id,
                                 result="Corrected in three files.")
        brain.replies += [look, [("complete_task", {"task_id": t.id, "result": "Correct in three files."}),
                                 ("end_turn", {"summary": "Done."})]]
        org.notify(lead.id, {"kind": "task_done", "ref": "tk_2", "text": "Corrected."})
        assert await wait_for(lambda: t.status == "done")
        assert lead.turns == 1, "the same turn went on, with what it looked up in view"
        note = brain.seen[-1]
        assert "Corrected in three files." in note and "never the whole task again" in note and "Hand it over" not in note
        await org.stop()
    run(go())


def test_a_leader_that_never_hands_its_task_over_is_escalated(tmp_path):
    async def go():
        done = [("end_turn", {"summary": "The Writer has it."})]
        org, ceo, comms, lead, brain = await _setup(tmp_path, [done] * 9, stall_retries=2)
        t = org.assign(by=ceo.id, assignee_id=lead.id, title="Fix the opening hours", instructions="One sentence.")
        assert await wait_for(lambda: lead.times_stuck >= 1)
        assert lead.turns == 3 and f"Stalled on task {t.id}" in next(e.text for e in lead.log if e.text.startswith("STUCK:"))
        await org.stop()
    run(go())


def test_a_leaders_task_that_waits_is_left_alone(tmp_path):
    org = Org(make_cfg(tmp_path))
    boss = Agent(id="ag_ceo", name="Omar", kind="leader", title="CEO", tier="executive", provider="mock", model="m")
    lead = Agent(id="ag_doc", name="Dee", kind="leader", title="Lead", tier="lead", provider="mock", model="m", parent_id=boss.id)
    hand = Agent(id="ag_w", name="Wim", kind="worker", title="Writer", tier="worker", provider="mock", model="m", parent_id=lead.id)
    org.agents = {x.id: x for x in (boss, lead, hand)}
    t = org.tasks["tk_1"] = Task("tk_1", "Hours", "Fix", boss.id, lead.id)
    assert org.stalled_tasks(lead) == [t] and not org.stalled_tasks(boss) and not org.stalled_tasks(hand)
    lead.inbox.append({"kind": "assignment", "ref": t.id, "text": "Fix the hours"})
    org.after_turn(lead, ["end_turn"], False)
    assert len(lead.inbox) == 1 and not lead.stalls, "it arrived while another turn ended: the lead hasn't seen it yet"
    lead.inbox.clear()
    t.waiting_for = "the owner's pick"
    assert not org.stalled_tasks(lead)
    t.waiting_for = ""
    org.questions["q_1"] = Question("q_1", lead.id, boss.id, "Which hours?")
    assert not org.stalled_tasks(lead), "it asked its boss"
    org.questions.clear()
    hand.status = "acting"
    assert not org.stalled_tasks(lead)


def test_a_refused_report_is_not_a_report(tmp_path):
    async def go():
        asks = [("report_to_boss", {"message": "Print it?\nA) Yes (recommended)\nB) No"}), ("end_turn", {"summary": "sent"})]
        org, ceo, comms, lead, brain = await _setup(tmp_path, [asks], stall_retries=2)
        brain.replies.append([("report_to_boss", {"message": "Docs are done.", "close_directive": True})])
        d = org.directive("Write the docs.", to_id=lead.id, by=comms.id, origin_id="dr_boss")
        assert await wait_for(lambda: d.status == "closed"), "it read the refusal before its turn ended, and reported properly"
        assert not any("SYSTEM CHECK" in m for m in brain.seen)
        await org.stop()
    run(go())


def test_chief_of_staff_brief_below_ceo_tells_the_ceo(tmp_path):
    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [[("report_to_boss", {"message": "On it."})]])
        await wait_for(lambda: not ceo.inbox and ceo.status != "thinking", timeout=3)
        ceo.inbox.clear()
        d = org.directive("Approved: go ahead with the print run.", to_id=lead.id, by=comms.id, origin_id="dr_boss")
        fyi = [ev for ev in ceo.inbox if ev.get("kind") == "fyi"]   # checked before the CEO's turn takes it
        assert fyi and fyi[0]["ref"] == d.id and "don't wait for approval" in fyi[0]["text"]
        assert await wait_for(lambda: ceo.turns >= 1), "the CEO is woken to take it in"
        await org.stop()
    run(go())


def test_idle_company_wakes_the_directive_owner_then_alerts_once(tmp_path):
    org = Org(make_cfg(tmp_path))
    org.cfg["limits"]["directive_idle_after_s"] = 300
    boss = Agent(id="ag_ceo", name="Omar", kind="leader", title="CEO", tier="executive", provider="mock", model="m")
    lead = Agent(id="ag_doc", name="Dee", kind="leader", title="Documentation Lead", tier="local_lead",
                 provider="mock", model="m", parent_id=boss.id)
    org.agents = {boss.id: boss, lead.id: lead}
    origin = Directive("dr_origin", "Make the book", boss.id, ts=100.0)
    brief = Directive("dr_brief", "Write the docs", lead.id, from_id=boss.id, origin_id="dr_origin", ts=200.0)
    org.directives = {origin.id: origin, brief.id: brief}
    t0 = 10_000.0
    org.cfg["limits"]["directive_stale_after_s"] = 0
    org.check_idle_directives(t0)                     # starts the idle clock
    org.check_idle_directives(t0 + 299)
    assert not lead.inbox
    org.check_idle_directives(t0 + 301)               # the brief (no open briefs below it) is the one chased
    assert [ev["ref"] for ev in lead.inbox] == ["dr_brief"] and not boss.inbox
    org.check_idle_directives(t0 + 302)               # its owner hasn't taken its turn yet: not idle
    lead.inbox.clear()                                # ...took it, nothing moved
    org.check_idle_directives(t0 + 400)
    org.check_idle_directives(t0 + 701)
    alerts = [f for f in org.feed if f.kind == "alert" and f.directive_id == "dr_brief"]
    assert len(alerts) == 1
    org.check_idle_directives(t0 + 1100)
    org.check_idle_directives(t0 + 1500)
    assert len([f for f in org.feed if f.kind == "alert" and f.directive_id == "dr_brief"]) == 1, "one alert per directive"
    org.tasks = {}
    org.cfg["limits"]["directive_stale_after_s"] = 3600
    org._idle_since = None
    org.check_idle_directives(t0 + 5000)
    org.check_idle_directives(t0 + 9000)
    assert not lead.inbox and not boss.inbox, "directives older than directive_stale_after_s are left alone"


def test_idle_staff_with_no_directive_wake_the_top_leader(tmp_path):
    import time as _t
    from conftest import make_cfg, run
    from workforce.org import Org

    async def go():
        cfg = make_cfg(tmp_path)
        org = Org(cfg)
        await org.start(load=False)
        org.cfg["mock_mode"] = False                       # the check is off in demo mode
        org.claude_via = "login"                           # Claude has room (subscription, plan unknown)
        ceo = next(a for a in org.top_leaders() if a.role_tag != "comms")
        for rt in org.runtimes.values():
            rt.pause()
        for a in org.agents.values():
            a.status = "idle"
        org.hire(kind="worker", tier="local", title="A", specialty="", parent_id=ceo.id, by="human").status = "idle"
        org.hire(kind="worker", tier="local", title="B", specialty="", parent_id=ceo.id, by="human").status = "idle"
        ceo.inbox.clear()
        t0 = _t.time()
        org.check_idle_capacity(t0)
        assert not ceo.inbox
        org.check_idle_capacity(t0 + 1900)
        assert any("SYSTEM CHECK" in e.get("text", "") for e in ceo.inbox)
        ceo.inbox.clear()
        org.check_idle_capacity(t0 + 2000)
        assert not ceo.inbox, "at most once per self_direct_every_s"
        org.cfg["mock_mode"] = True
        await org.stop()
    run(go())


def test_a_refused_action_is_named_when_the_leader_is_woken(tmp_path):
    """A leader can end its turn saying "assigned" when the call was refused, and then waits for work nobody has."""
    async def go():
        refused = [("read_file", {"path": "no/such/file.md"}),                      # only looking: not worth repeating
                   ("assign_task", {"agent_id": "ag_nobody", "title": "Fix two lines", "instructions": "x"}),
                   ("end_turn", {"summary": "Assigned the fix; waiting for it."})]
        org, ceo, comms, lead, brain = await _setup(tmp_path, [refused] * 9, stall_retries=2)     # three tries a turn: it reads the refusal
        d = org.directive("Finish the candle catalogue.", to_id=lead.id, by=comms.id, origin_id="dr_boss")
        assert await wait_for(lambda: lead.times_stuck >= 1)
        woken = [m for m in brain.seen if "SYSTEM CHECK" in m]
        assert len(woken) == 2 and all("REFUSED" in m and "- assign_task: " in m and "ag_nobody" in m for m in woken)
        assert not any("read_file" in m for m in woken)
        why = next(e.text for e in lead.log if e.text.startswith("STUCK:"))
        assert d.id in why and "Its last assign_task was refused" in why and "ag_nobody" in why
        await org.stop()
    run(go())


def test_a_turn_with_nothing_refused_is_woken_as_before(tmp_path):
    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [None], stall_retries=2)
        brain.replies.append([("report_to_boss", {"message": "Docs are done.", "close_directive": True})])
        d = org.directive("Write the docs.", to_id=lead.id, by=comms.id, origin_id="dr_boss")
        assert await wait_for(lambda: d.status == "closed")
        assert not any("REFUSED" in m for m in brain.seen)
        await org.stop()
    run(go())


def test_the_chief_of_staff_can_write_to_a_leader_who_looks_stuck(tmp_path):
    import pytest
    from workforce.org import OrgError

    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [])
        for a in (ceo, lead):
            org.runtimes[a.id].pause()
        org.message(comms.id, ceo.id, "Your last assignment was refused. Name the directive it is for.")
        assert "Your last assignment was refused" in ceo.inbox[-1]["text"] and comms.name in ceo.inbox[-1]["text"]
        org.message(comms.id, lead.id, "The docs brief is still open.")
        assert "docs brief" in lead.inbox[-1]["text"]
        w = org.hire(kind="worker", tier="senior", title="Writer", specialty="Docs", parent_id=lead.id, by="human")
        with pytest.raises(OrgError, match="not in your organization"):     # a worker's work still comes from their own leader
            org.message(comms.id, w.id, "Do this instead.")
        await org.stop()
    run(go())


def test_a_stuck_top_leader_is_the_chief_of_staff_s_to_unstick(tmp_path):
    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [])
        for a in (ceo, comms, lead):
            org.runtimes[a.id].pause()
        org.flag_stuck(ceo, "Stalled on directive dr_1: it ended 3 turns in a row without reporting. Its last assign_task was refused: Which directive is this for")
        told = [ev["text"] for ev in comms.inbox if ev.get("kind") == "alert"]
        assert len(told) == 1 and ceo.name in told[0] and "refused" in told[0] and "send_message to them" in told[0]
        assert "fire with replace" not in told[0], "the Chief of Staff can't fire the CEO, so it isn't offered"
        org.flag_stuck(lead, "Stalled on directive dr_2")                  # someone with a boss: their boss handles it
        assert len([ev for ev in comms.inbox if ev.get("kind") == "alert"]) == 1
        assert any(lead.name in ev["text"] and "fire with replace" in ev["text"] for ev in ceo.inbox)
        await org.stop()
    run(go())


def test_the_chief_of_staff_is_woken_only_for_a_stall_a_message_can_fix(tmp_path):
    """A brain failure comes back the moment the leader wakes, so a message to it would just start a paid loop."""
    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [])
        for a in (ceo, comms, lead):
            org.runtimes[a.id].pause()
        mine = lambda: [ev for ev in comms.inbox if ev.get("kind") == "alert"]
        for why in ("Provider error: Codex is not signed in", "Runtime crash: boom", "No activity for 20 minutes"):
            org.flag_stuck(ceo, why)
            assert not mine(), why
            org.unflag_stuck(ceo)
        org.flag_stuck(ceo, "Repeating the same call 3x: team_status")
        assert len(mine()) == 1
        org.unflag_stuck(ceo)
        org.cfg["limits"]["auto_replace_stuck"] = True          # it is replaced in the same tick: nothing to write to
        org.flag_stuck(ceo, "Stalled on directive dr_1")
        assert len(mine()) == 1
        await org.stop()
    run(go())


def test_the_chief_of_staff_cannot_message_itself_and_the_top_leader_hears_about_a_message_below_it(tmp_path):
    import pytest
    from workforce.org import OrgError

    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [])
        for a in (ceo, comms, lead):
            org.runtimes[a.id].pause()
        with pytest.raises(OrgError):
            org.message(comms.id, comms.id, "Remember to check on the docs lead.")
        assert not any("Remember" in ev.get("text", "") for ev in comms.inbox)
        org.message(comms.id, lead.id, "The docs brief is still open.")
        fyi = [ev for ev in ceo.inbox if ev.get("kind") == "fyi"]
        assert len(fyi) == 1 and lead.name in fyi[0]["text"] and "docs brief" in fyi[0]["text"]
        org.message(comms.id, ceo.id, "Name the directive.")           # to a top leader: nobody above to tell
        assert len([ev for ev in ceo.inbox if ev.get("kind") == "fyi"]) == 1
        await org.stop()
    run(go())


def test_a_stall_is_never_filed_as_an_outage_for_words_in_the_refusal(tmp_path):
    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [])
        for a in (ceo, comms, lead):
            org.runtimes[a.id].pause()
        org.flag_stuck(lead, "Stalled on directive dr_1: it ended 3 turns in a row. Its last fire was refused: "
                             "Your reason is the Claude plan's rate limit, which isn't Writer's fault")
        assert lead.times_stuck == 1 and not lead.stuck_infra
        assert lead.id not in (org.__dict__.get("_held") or {})
        assert any("fire with replace" in ev["text"] for ev in ceo.inbox)
        await org.stop()
    run(go())


def test_a_refusal_followed_by_a_success_of_the_same_tool_is_dropped(tmp_path):
    async def go():
        bad = ("hire", {"kind": "worker", "title": "Writer", "description": "Docs", "tier": "no_such_tier"})
        good = ("hire", {"kind": "worker", "title": "Writer", "description": "Docs", "tier": "senior"})
        org, ceo, comms, lead, brain = await _setup(tmp_path, [[bad, good, ("end_turn", {"summary": "Hired."})]], stall_retries=2)
        org.directive("Finish the candle catalogue.", to_id=lead.id, by=comms.id, origin_id="dr_boss")
        assert await wait_for(lambda: lead.times_stuck >= 1)
        # The demo CEO can already have replaced the stalled leader and moved the writer.
        # Who hired them is stable even when their current manager changes.
        hires = [x for x in org.agents.values() if x.hired_by == lead.id]
        assert [(x.title, x.tier) for x in hires] == [("Writer", "senior")]
        assert any("SYSTEM CHECK" in m for m in brain.seen)
        assert not any("REFUSED" in m for m in brain.seen)
        await org.stop()
    run(go())


def test_a_refusal_that_repeating_cannot_fix_is_left_out_and_the_last_line_says_how_to_read_the_rest(tmp_path):
    from workforce.tools.base import ToolError

    async def go():
        calls = [("no_such_tool", {}), ("hire", {"kind": "worker", "title": "W", "description": "d"}),
                 ("assign_task", {"agent_id": "ag_nobody", "title": "Fix", "instructions": "x"}),
                 ("end_turn", {"summary": "Done."})]
        org, ceo, comms, lead, brain = await _setup(tmp_path, [calls], stall_retries=1)

        async def no(name, args):
            if name == "hire":
                raise ToolError("The boss said no: No")
        org.runtimes[lead.id].approve = no
        org.directive("Finish the candle catalogue.", to_id=lead.id, by=comms.id, origin_id="dr_boss")
        assert await wait_for(lambda: lead.times_stuck >= 1)
        woken = [m for m in brain.seen if "SYSTEM CHECK" in m]
        assert woken and "- assign_task: " in woken[0]
        assert "unknown tool" not in woken[0] and "The boss said no" not in woken[0]
        assert "Do what each refusal says; repeat a call only if the refusal tells you how." in woken[0]
        await org.stop()
    run(go())


def test_a_turn_that_did_not_stall_leaves_no_refusal_for_the_idle_check(tmp_path):
    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [])
        for a in (ceo, comms, lead):
            org.runtimes[a.id].pause()
        org.after_turn(lead, ["report_to_boss"], False, [("hire", "ERROR: Unknown tier 'x'")])
        assert org._refused(lead) == []
        await org.stop()
    run(go())


def test_a_small_change_goes_straight_to_whoever_made_it(tmp_path):
    async def go():
        org, ceo, comms, lead, _ = await _setup(tmp_path, [])
        for rt in org.runtimes.values():
            rt.pause()
        w = org.hire(kind="worker", tier=None, title="Illustrator", specialty="", parent_id=lead.id, by="human")
        org.runtimes[w.id].pause()
        fresh = org.hire(kind="worker", tier=None, title="Copywriter", specialty="", parent_id=lead.id, by="human")
        org.runtimes[fresh.id].pause()
        first = org.assign(by=lead.id, assignee_id=w.id, title="Draw the kite", instructions="A red kite.")
        (org.root / "kite.md").write_text("red", encoding="utf-8")
        artifacts.record(org, "kite.md", w.id, first.id)
        d = org.directives["dr_boss"]
        d.text = "make the kite blue"

        async def give(by=comms, **args):
            tool = next(t for t in COMMS_TOOLS if t.name == "give_to_maker")
            return await tool.handler(SimpleNamespace(org=org, agent=by), {"what": "Blue instead of red.", **args})
        out = await give(path="kite.md")
        t = next(x for x in org.tasks.values() if x.id in out)
        assert (t.assignee_id, t.assigned_by, t.directive_id) == (w.id, comms.id, d.id)
        assert "make the kite blue" in t.instructions and "Blue instead of red." in t.instructions, "the boss's own words go along"
        fyi = [e for e in lead.inbox if e["kind"] == "fyi" and t.id in e["text"]]
        assert len(fyi) == 1 and "nothing to do" in fyi[0]["text"] and not ceo.inbox, "the leader hears; nobody has to pass it on"
        org.complete(t.id, by=w.id, result="It's blue now: kite.md", ok=True)
        assert any(e["kind"] == "task_done" and "blue now" in e["text"] for e in comms.inbox), "the result comes back here"
        for bad, why in (({"agent_id": fresh.id}, "made something"), ({"agent_id": lead.id}, "made something"),
                         ({"path": "nope.md"}, "No output"), ({}, "path of the file"), ({"by": lead, "path": "kite.md"}, "Chief of Staff")):
            with pytest.raises(ToolError, match=why):
                await give(**bad)
        d.text = "x" * 500
        with pytest.raises(ToolError, match="too big"):
            await give(path="kite.md")
        d.text, d.plan_state = "short", "brief"
        with pytest.raises(ToolError, match="too big"):
            await give(path="kite.md")
        assert len(org.tasks) == 2
        await org.stop()
    run(go())


class Loop(Provider):
    """A brain that, on each turn, either repeats one call 3x (`repeat`) or writes to `to` once (`guide`), then ends."""
    name = "loop"

    def __init__(self, role, to=""):
        super().__init__({"model": "loop"})
        self.role, self.to, self.n = role, to, 0

    async def chat(self, system, messages, tools):
        if messages[-1].get("role") == "tool":
            return Reply(text="done")
        self.n += 1
        if self.role == "repeat":
            return Reply(text="again", tool_calls=[ToolCall(f"r{self.n}{i}", "company_overview", {}) for i in range(3)])
        return Reply(text="guide", tool_calls=[ToolCall(f"g{self.n}", "send_message", {"agent_id": self.to, "text": "Try something else."})])


@pytest.mark.parametrize("pair", ["comms_ceo", "lead_ceo"])
def test_a_repeating_alert_cannot_start_an_endless_loop_of_paid_turns(tmp_path, pair):
    """The guidance wakes the repeater, whose first call used to clear the flag, so its next repeat alerted again."""
    async def go():
        org, ceo, comms, lead, _ = await _setup(tmp_path, [], auto_replace_stuck=False)
        org.directives.clear()       # an open request would have its own stall wake-ups: count only the alert's
        rep, boss = (ceo, comms) if pair == "comms_ceo" else (lead, ceo)
        brains = {rep.id: Loop("repeat"), boss.id: Loop("guide", rep.id)}
        for a in (ceo, comms, lead):
            for k in org.cfg["tiers"]:
                org.runtimes[a.id]._providers[k] = brains.get(a.id) or Loop("quiet")
        org.notify(rep.id, {"kind": "nudge", "text": "Look around."})
        assert await wait_for(lambda: rep.times_stuck >= 1 and boss.turns >= 1)
        await asyncio.sleep(0.6)
        assert (rep.turns, boss.turns, rep.times_stuck) == (2, 1, 1), "one alert, one piece of guidance, one more try"
        assert rep.stuck, "still flagged until a turn goes by without repeating"
        await org.stop()
    run(go())


def test_an_unread_quiet_note_is_not_work_in_progress(tmp_path):
    async def go():
        org, ceo, comms, lead, _ = await _setup(tmp_path, [], directive_idle_after_s=1)
        for rt in org.runtimes.values():
            rt.pause()
        d = org.directive("Build the summer catalogue.", to_id=ceo.id, by="human")
        for a in org.agents.values():
            a.inbox.clear()                           # the directive's own delivery is not what's under test
        assert not org.directive_moving(d), "nothing open, nobody busy"
        org.notify(lead.id, {"kind": "fyi", "text": "FYI, nothing to do: a small change went to the illustrator."}, wake=False)
        assert lead.inbox[-1]["quiet"] and not org.directive_moving(d), "an unread FYI hides no stall"
        ceo.status = "idle"                           # paused leaders are never chased: look at the idle check as if it weren't
        org.check_idle_directives(now=1000.0)
        org.check_idle_directives(now=1002.0)
        assert any(e["kind"] == "nudge" for e in ceo.inbox), "the idle check still wakes the owner"
        lead.inbox[-1].pop("quiet")                  # an event saved before the flag existed counts, as it always did
        assert org.directive_moving(d)
        lead.inbox.clear()
        org.notify(lead.id, {"kind": "message", "text": "Look at the docs."})   # a real wake-up is work
        assert "quiet" not in lead.inbox[-1] and org.directive_moving(d)
        await org.stop()
    run(go())


async def _kite(tmp_path):
    """A business where the Chief of Staff holds the boss's short request and an illustrator has made kite.md."""
    org, ceo, comms, lead, _ = await _setup(tmp_path, [])
    for rt in org.runtimes.values():
        rt.pause()
    w = org.hire(kind="worker", tier=None, title="Illustrator", specialty="", parent_id=lead.id, by="human")
    org.runtimes[w.id].pause()
    first = org.assign(by=lead.id, assignee_id=w.id, title="Draw the kite", instructions="A red kite.")
    (org.root / "kite.md").write_text("red", encoding="utf-8")
    artifacts.record(org, "kite.md", w.id, first.id)
    org.directives["dr_boss"].text = "make the kite blue"
    tool = next(t for t in COMMS_TOOLS if t.name == "give_to_maker")

    async def give(what="Blue instead of red.", **args):
        return await tool.handler(SimpleNamespace(org=org, agent=comms), {"what": what, "path": "kite.md", **args})
    return org, comms, lead, w, give


def test_give_to_maker_refuses_blank_long_and_repeated_requests(tmp_path):
    async def go():
        org, comms, lead, w, give = await _kite(tmp_path)
        for blank in ("", "  \n "):
            with pytest.raises(ToolError, match="Say exactly what to change"):
                await give(blank)
        with pytest.raises(ToolError, match="more than a small change"):
            await give("Make twelve new posters. " * 100)
        out = await give()
        with pytest.raises(ToolError, match="already has this as tk_"):
            await give("Same again.")
        assert out.count("tk_") == 1 and "paused" in out, "a paused maker is said to be paused"
        assert len([t for t in org.tasks.values() if t.assigned_by == comms.id]) == 1
        await org.stop()
    run(go())


def test_the_briefing_shows_a_request_handed_straight_over(tmp_path):
    from workforce import prompts

    async def go():
        org, comms, lead, w, give = await _kite(tmp_path)
        assert "briefs: none yet" in prompts.comms_briefing(org, comms, [])
        await give()
        text = prompts.comms_briefing(org, comms, [])
        assert "briefs: none yet" not in text and f"given to {org.name_of(w.id)} as" in text and "[queued]" in text
        await org.stop()
    run(go())


def test_a_maker_fired_without_a_replacement_closes_the_request_s_task(tmp_path):
    async def go():
        org, comms, lead, w, give = await _kite(tmp_path)
        await give()
        t = next(x for x in org.tasks.values() if x.assigned_by == comms.id)
        org.fire(w.id, by=lead.id, reason="Tidying up.")
        assert t.status == "failed" and "left before" in t.result and not t.open
        told = [e for e in comms.inbox if e["kind"] == "task_failed" and t.id in e["text"]]
        assert len(told) == 1 and "give_to_maker" in told[0]["text"] and "forward_directive" in told[0]["text"]
        await org.stop()
    run(go())


def test_a_leader_cancelling_the_chief_of_staff_s_task_tells_it(tmp_path):
    async def go():
        org, comms, lead, w, give = await _kite(tmp_path)
        await give()
        t = next(x for x in org.tasks.values() if x.assigned_by == comms.id)
        comms.inbox.clear()
        org.cancel_task(t.id, by=lead.id, reason="It clashes with the new brand.")
        told = [e for e in comms.inbox if t.id in e["text"]]
        assert len(told) == 1 and "clashes with the new brand" in told[0]["text"] and "give_to_maker" in told[0]["text"]
        await org.stop()
    run(go())


def test_a_failed_small_change_names_only_what_the_chief_of_staff_can_do(tmp_path):
    async def go():
        org, ceo, comms, lead, _ = await _setup(tmp_path, [])
        for rt in org.runtimes.values():
            rt.pause()
        w = org.hire(kind="worker", tier=None, title="Illustrator", specialty="", parent_id=lead.id, by="human")
        org.runtimes[w.id].pause()
        first = org.assign(by=lead.id, assignee_id=w.id, title="Draw the kite", instructions="A red kite.")
        org.complete(first.id, by=w.id, result="Done: kite.png", ok=True)
        t = org.to_maker(comms.id, "Blue instead of red.", agent_id=w.id)
        org.complete(t.id, by=w.id, result="The brief is unclear. Which blue do you want, sky or navy?", ok=False)
        text = next(e["text"] for e in comms.inbox if e["kind"] == "task_failed")
        assert "Which blue do you want" in text and "give_to_maker" in text and "reassign_task" not in text
        await org.stop()
    run(go())


def test_an_outage_is_retried_though_the_leader_was_flagged_for_repeating(tmp_path):
    class Down(Provider):
        name = "down"

        def __init__(self):
            super().__init__({"model": "x"})

        async def chat(self, system, messages, tools):
            raise ProviderError("Claude usage limit reached")

    async def go():
        org, ceo, comms, lead, _ = await _setup(tmp_path, [], auto_replace_stuck=False)
        org.directives.clear()
        for k in org.cfg["tiers"]:
            org.runtimes[ceo.id]._providers[k] = Down()
        org.flag_stuck(ceo, "Repeating the same call: company_overview")
        org.notify(ceo.id, {"kind": "nudge", "text": "Look around."})
        assert await wait_for(lambda: ceo.stuck_reason.startswith("Provider error"), timeout=20)
        assert ceo.stuck_infra and ceo.id in org.resume_held(time.time() + 36_000), "held for the outage, then tried again"
        await org.stop()
    run(go())


@pytest.mark.parametrize("text, along", [
    ("Make it glow. Merge with the open fabric/size check (dr_kites) into ONE plan.", True),
    ("One merged plan covering two requests (dr_other, briefed as dr_b1, and dr_kites).", True),
    ("Supersedes/merges with dr_kites and dr_9", True),
    ("Keep this separate from dr_kites.", False),
    ("Don't merge this with dr_kites.", False),
    ("Merge with dr_kites2 into one plan.", False),
    ("Merge the two drafts. Background: dr_kites.", False),
    ("See dr_kites for the colours.", False),
])
def test_a_brief_takes_another_request_along_only_when_it_says_so(text, along):
    from workforce.org import takes_along
    assert takes_along(text, "dr_kites") is along


def test_a_request_merged_into_the_brief_for_a_newer_one_is_not_stuck(tmp_path):
    """The Chief of Staff put two requests in one brief. Only the newer one counted as under way, so it was called stuck."""
    async def go():
        org, ceo, comms, lead, _ = await _setup(tmp_path, [])
        for rt in org.runtimes.values():
            rt.pause()
        org.directives.clear()
        old = org.directive("Compare three kite fabrics.", to_id=comms.id, by="human")
        new = org.directive("Make the kites glow.", to_id=comms.id, by="human")
        assert old in org.stalled_directives(comms) and new in org.stalled_directives(comms)
        brief = org.directive(f"Make the kites glow. Merge with {old.id} into one plan.", to_id=ceo.id, by=comms.id, origin_id=new.id)
        for a in org.agents.values():
            a.inbox.clear()
        assert org.stalled_directives(comms) == []
        comms.stalls = 0
        for _ in range(3):
            org.after_turn(comms, ["search_files"], False)
        assert not comms.stuck and not comms.stalls
        brief.status = "closed"
        assert old in org.stalled_directives(comms), "once the joint brief is done, both still need their report"
        await org.stop()
    run(go())


@pytest.mark.parametrize("reason, says", [
    ("Stalled on directive dr_kites: its team has nothing open, but it ended 3 turns in a row. Its last hire was refused: no",
     'nothing is moving on your request "Compare three kite fabrics"'),
    ("Repeating the same call 3x: read_file {'path': 'a.md'}", "keep repeating the same step"),
    ("No activity for 600s while thinking", "for 10 min"),
    ("Provider error: Ollama error (http://localhost:11434, model m): 404", "returned an error"),
    ("Runtime crash: KeyError('x')", "something went wrong"),
])
def test_the_boss_reads_a_stuck_alert_in_plain_words(tmp_path, reason, says):
    async def go():
        org, ceo, comms, lead, _ = await _setup(tmp_path, [], auto_replace_stuck=False)
        for rt in org.runtimes.values():
            rt.pause()
        org.directives["dr_kites"] = Directive("dr_kites", "Compare three kite fabrics\nThe boss's own words: yes", comms.id)
        org.flag_stuck(comms, reason)
        f = [f for f in org.feed if f.kind == "alert"][-1]
        assert f.stuck_id == comms.id and f.text == comms.stuck_plain and says in f.text
        assert "send them a message" in f.text, "nobody above them: what the boss can do"
        for odd in ("dr_", "ag_", "tk_", "tier", "directive", "ALERT", "{", "http", "fire", "hire"):
            assert odd not in f.text, odd
        lead.inbox.clear(), ceo.inbox.clear()
        org.flag_stuck(lead, reason)
        assert "don't need to do anything yet" in lead.stuck_plain
        assert lead.id in ceo.inbox[-1]["text"] and "plain" not in ceo.inbox[-1], "their boss still gets the exact one"
        org.unflag_stuck(lead)
        assert not lead.stuck_plain
        await org.stop()
    run(go())


def _quiet_company(tmp_path, n):
    """A CEO with `n` directives nobody is working on, and another team that has a task and a question open."""
    org = Org(make_cfg(tmp_path))
    org.cfg["limits"].update(directive_idle_after_s=300, directive_stale_after_s=0)
    def agent(i, kind, parent=None):
        org.agents[i] = Agent(id=i, name=i, kind=kind, title=i, tier="local", provider="mock", model="m",
                              parent_id=parent)
        return org.agents[i]
    agent("ag_ceo", "leader")
    for k in range(n):
        agent(f"ag_lead{k}", "leader", "ag_ceo")
        org.directives[f"dr_{k}"] = Directive(f"dr_{k}", f"Request {k}", f"ag_lead{k}", ts=100.0 + k)
    agent("ag_other", "leader", "ag_ceo")
    agent("ag_hand", "worker", "ag_other")
    org.directives["dr_busy"] = Directive("dr_busy", "Paint the shop", "ag_other", ts=50.0)
    org.tasks["tk_paint"] = Task("tk_paint", "Paint", "Paint it", "ag_other", assignee_id="ag_hand",
                                 directive_id="dr_busy", status="in_progress")
    org.questions["q_colour"] = Question("q_colour", "ag_other", "human", "Which colour?")
    return org


def _nudged(org):
    """What was woken since the last look; their owners take a turn and nothing changes."""
    out = [ev["ref"] for a in org.agents.values() for ev in a.inbox]
    for a in org.agents.values():
        a.inbox.clear()
    return out


def test_work_elsewhere_doesnt_hide_a_finished_request(tmp_path):
    org = _quiet_company(tmp_path, 1)
    t0 = 10_000.0
    org.check_idle_directives(t0)
    org.check_idle_directives(t0 + 301)
    assert _nudged(org) == ["dr_0"], "the other team's task and question are theirs"
    org.check_idle_directives(t0 + 400)
    org.check_idle_directives(t0 + 701)
    assert [f.directive_id for f in org.feed if f.kind == "alert"] == ["dr_0"]


def test_a_request_is_idle_only_once_its_own_work_has_been_quiet_a_while(tmp_path):
    org = _quiet_company(tmp_path, 1)
    t0 = 10_000.0
    org.check_idle_directives(t0)
    org.tasks["tk_paint"].status = "done"
    org.questions["q_colour"].status = "answered"
    org.check_idle_directives(t0 + 301)
    assert _nudged(org) == ["dr_0"], "dr_busy went quiet only now"
    org.directives["dr_0"].status = "closed"
    org.check_idle_directives(t0 + 500)
    assert not _nudged(org)
    org.check_idle_directives(t0 + 602)
    assert _nudged(org) == ["dr_busy"]


def test_many_idle_requests_wake_one_per_interval_and_each_is_chased(tmp_path):
    org = _quiet_company(tmp_path, 6)
    t0 = 10_000.0
    woken = []
    for step in range(0, 20 * 300, 30):        # the watchdog looks often
        org.check_idle_directives(t0 + step)
        got = _nudged(org)
        assert len(got) <= 1
        woken += [(step, ref) for ref in got]
    assert sorted(ref for _, ref in woken) == [f"dr_{k}" for k in range(6)], "each woken once"
    assert all(b[0] - a[0] >= 300 for a, b in zip(woken, woken[1:]))
    assert sorted(f.directive_id for f in org.feed if f.kind == "alert") == [f"dr_{k}" for k in range(6)]


def test_waiting_a_long_time_for_a_picture_is_not_a_loop(tmp_path, monkeypatch):
    from workforce import runtime

    async def go():
        org, ceo, comms, lead, brain = await _setup(tmp_path, [])
        w = org.hire(kind="worker", tier="local", title="Artist", specialty="", parent_id=lead.id, by="human")
        rt = org.runtimes[w.id]
        rt.pause()

        async def look(rt, args):
            return "not there yet"
        rt.tools["read_file"] = SimpleNamespace(handler=look)
        call = lambda: rt.exec_tool(ToolCall("c", "read_file", {"path": "kite.png"}))
        monkeypatch.setattr(runtime, "SLOW_CALL_S", 0)       # every call counts as a long one
        for _ in range(29):
            assert "NOTE: you've made" not in (await call())["content"]
        assert not w.stuck
        assert "NOTE: you've made" in (await call())["content"] and w.stuck, "it does end at some point"
        org.unflag_stuck(w)
        rt.recent_sigs.clear()
        monkeypatch.setattr(runtime, "SLOW_CALL_S", 60)
        for _ in range(3):
            await call()
        assert w.stuck, "quick repeats still count at three"
        await org.stop()
    run(go())
