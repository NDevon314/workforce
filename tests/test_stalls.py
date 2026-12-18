"""Stalls: a leader that leaves an open directive with nothing moving is woken again, then escalated; an idle company
with an open directive gets its owner woken; the CEO hears about briefs the Chief of Staff sends below it."""
from conftest import make_cfg, run, wait_for

from workforce.models import Agent, Directive
from workforce.org import Org
from workforce.providers.base import Provider, Reply, ToolCall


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


def test_a_refused_report_is_not_a_report(tmp_path):
    async def go():
        asks = [("report_to_boss", {"message": "Print it?\nA) Yes (recommended)\nB) No"}), ("end_turn", {"summary": "sent"})]
        org, ceo, comms, lead, brain = await _setup(tmp_path, [asks], stall_retries=2)
        brain.replies.append([("report_to_boss", {"message": "Docs are done.", "close_directive": True})])
        d = org.directive("Write the docs.", to_id=lead.id, by=comms.id, origin_id="dr_boss")
        assert await wait_for(lambda: d.status == "closed"), "it was woken again and reported properly"
        assert sum("SYSTEM CHECK" in m for m in brain.seen) == 1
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
    alerts = [f for f in org.feed if f.kind == "alert" and "dr_brief" in f.text]
    assert len(alerts) == 1
    org.check_idle_directives(t0 + 1100)
    org.check_idle_directives(t0 + 1500)
    assert len([f for f in org.feed if f.kind == "alert" and "dr_brief" in f.text]) == 1, "one alert per directive"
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
