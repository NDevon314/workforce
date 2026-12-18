"""End-to-end behaviour of the organization, using the scripted mock brain."""
from conftest import make_cfg, run, wait_for

from workforce.models import FIRED, PAUSED
from workforce.org import Org, OrgError


def test_directive_builds_nested_org_and_closes(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        d = org.directive("Launch a coffee subscription brand")
        assert await wait_for(lambda: org.directives[d.id].status == "closed")
        live = [a for a in org.agents.values() if a.alive]
        assert max(org.depth(a) for a in live) >= 3, "CEO -> VP -> lead -> worker"
        assert len([a for a in live if a.kind == "leader" and a.parent_id]) >= 2
        assert any(f.kind == "report" and f.directive_id == d.id for f in org.feed)
        assert all(not t.open for t in org.tasks.values())
        assert list((org.root).rglob("*.md")), "workers wrote deliverables"
        # second directive reuses existing departments instead of hiring a second set
        n_leaders = len([a for a in org.agents.values() if a.kind == "leader"])
        d2 = org.directive("Set up a weekly customer research process")
        assert await wait_for(lambda: org.directives[d2.id].status == "closed")
        ceo = org.top_leaders()[0]
        assert len(org.reports(ceo.id)) == 2
        assert len([a for a in org.agents.values() if a.kind == "leader"]) == n_leaders
        await org.stop()
    run(go())


def test_stuck_worker_is_fired_and_replaced_by_its_manager(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path, hang_first_n=1, stuck_after_s=0.6))
        await org.start(load=False)
        d = org.directive("Write a launch plan")
        assert await wait_for(lambda: org.directives[d.id].status == "closed", timeout=30)
        fired = [a for a in org.agents.values() if a.status == FIRED]
        assert len(fired) == 1
        f = fired[0]
        assert f.times_stuck == 1 and f.replaced_by and f.fired_by == f.parent_id
        repl = org.agents[f.replaced_by]
        assert repl.alive and repl.replaces == f.id and repl.tasks_done >= 1
        hung_task = next(t for t in org.tasks.values() if f.id in t.attempts)
        assert hung_task.status == "done" and hung_task.attempts[-1] == repl.id and "fired" in hung_task.handoff_notes
        await org.stop()
    run(go())


def test_auto_replace_policy(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path, hang_first_n=1, stuck_after_s=0.6)
        cfg["limits"]["auto_replace_stuck"] = True
        org = Org(cfg)
        await org.start(load=False)
        d = org.directive("Do a thing")
        assert await wait_for(lambda: org.directives[d.id].status == "closed", timeout=30)
        assert any(a.status == FIRED and a.fired_by == "system" for a in org.agents.values())
        await org.stop()
    run(go())


def test_human_hr_actions(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        d = org.directive("Build a website")
        assert await wait_for(lambda: org.directives[d.id].status == "closed")
        ceo = org.top_leaders()[0]
        vp1, vp2 = org.reports(ceo.id)

        # fire & replace a leader: the replacement inherits the team and notebook
        team_before = {a.id for a in org.reports(vp1.id)}
        _, repl = org.fire(vp1.id, by="human", reason="Reorg", replace=True, new_tier="local_lead")
        assert {a.id for a in org.reports(repl.id)} == team_before and repl.tier == "local_lead"
        assert repl.notebook == vp1.notebook

        # fire without replacement: the team folds up to the boss
        team2 = {a.id for a in org.reports(vp2.id)}
        org.fire(vp2.id, by="human", reason="Dissolved", replace=False)
        assert team2 <= {a.id for a in org.reports(ceo.id)}

        # insert a layer of management over existing teams
        over = [a.id for a in org.reports(ceo.id)][:2]
        vp = org.insert_layer(over, title="VP Product", specialty="Own product", tier=None, by="human")
        assert all(org.agents[i].parent_id == vp.id for i in over) and vp.parent_id == ceo.id

        # a higher level of management above the CEO: new top-level leader, then move the CEO under it
        chair = org.hire(kind="leader", tier="executive", title="Chairman", specialty="Holding company", parent_id=None, by="human")
        org.move(ceo.id, chair.id, by="human")
        assert org.agents[ceo.id].parent_id == chair.id
        assert org.depth(org.agents[over[0]]) == 3
        try:
            org.move(chair.id, over[0], by="human")
            assert False, "cycle allowed"
        except OrgError:
            pass

        # direct order to a mid-level leader, delivered and reported back
        d2 = org.directive("Make a style guide", to_id=vp.id)
        assert await wait_for(lambda: org.directives[d2.id].status == "closed")

        # pause / resume
        w = next(a for a in org.agents.values() if a.alive and a.kind == "worker")
        org.pause(w.id)
        assert w.status == PAUSED
        org.resume(w.id)
        assert w.status != PAUSED

        # promote an idle worker; they can then lead
        org.promote(w.id, by="human", title="Lead")
        assert w.kind == "leader"
        org.hire(kind="worker", tier="junior", title="Helper", specialty="x", parent_id=w.id, by="human")
        await org.stop()
    run(go())


def test_authority_and_limits(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["hiring"]["max_depth"] = 3
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        a = org.hire(kind="leader", tier="manager", title="A", specialty="", parent_id=ceo.id, by=ceo.id)
        b = org.hire(kind="leader", tier="manager", title="B", specialty="", parent_id=ceo.id, by="human")
        wa = org.hire(kind="worker", tier="junior", title="w", specialty="", parent_id=a.id, by=a.id)
        for bad in (
            lambda: org.fire(wa.id, by=b.id, reason="not mine"),                         # outside subtree
            lambda: org.assign(by=ceo.id, assignee_id=wa.id, title="x", instructions="y"),  # not a direct report
            lambda: org.hire(kind="leader", tier="manager", title="C", specialty="", parent_id=a.id, by=a.id),  # too deep
            lambda: org.hire(kind="worker", tier="executive", title="w", specialty="", parent_id=a.id, by=a.id),  # wrong tier
            lambda: org.hire(kind="leader", tier="coder", title="L", specialty="", parent_id=ceo.id, by="human"),  # claude code can't lead
        ):
            try:
                bad()
                assert False, "should have raised"
            except OrgError:
                pass
        org.fire(wa.id, by=ceo.id, reason="CEO can fire anyone below")
        await org.stop()
    run(go())


def test_budget_freezes_hiring(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        org.set_budget(ceo.id, 10)
        org.add_usage(ceo, 50, 50, paid=True)   # only paid (Claude) tokens count against budgets by default
        assert ceo.budget_alerted
        try:
            org.hire(kind="leader", tier="manager", title="X", specialty="", parent_id=ceo.id, by=ceo.id)
            assert False
        except OrgError as e:
            assert "budget" in str(e)
        await org.stop()
    run(go())


def test_state_survives_restart(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        org = Org(cfg)
        await org.start(load=False)
        d = org.directive("Plan a launch")
        assert await wait_for(lambda: org.directives[d.id].status == "closed")
        ceo = org.top_leaders()[0]
        ceo.notebook = "remember me"
        # leave one worker task mid-flight
        w = org.hire(kind="worker", tier="junior", title="W", specialty="", parent_id=ceo.id, by="human")
        org.cfg["mock"]["hang_first_n"] = 99
        t = org.assign(by="human", assignee_id=w.id, title="Long job", instructions="...")
        assert await wait_for(lambda: t.status == "in_progress")
        await org.stop()
        # The CEO may have rewritten its own notebook in a turn after we set it; what matters is what was saved.
        saved_notebook = ceo.notebook
        assert saved_notebook

        org2 = Org(cfg)
        org2.cfg["mock"]["hang_first_n"] = 0
        await org2.start(load=True)
        assert len(org2.agents) == len(org.agents) and len(org2.tasks) == len(org.tasks)
        assert org2.agents[ceo.id].notebook == saved_notebook
        assert org2.directives[d.id].status == "closed"
        # the interrupted task is resumed and finishes
        assert await wait_for(lambda: org2.tasks[t.id].status == "done", timeout=10)
        assert "restarted" in org2.tasks[t.id].handoff_notes
        await org2.stop()
    run(go())


def test_restart_wakes_a_leader_with_an_open_directive(tmp_path):
    """A CEO stopped mid-way through a directive (no tasks handed out yet) must pick it up again after a restart."""
    from workforce.models import Directive
    async def go():
        cfg = make_cfg(tmp_path)
        org = Org(cfg)
        await org.start(load=False)
        await org.stop()
        ceo = org.top_leaders()[0]
        for t in list(org.tasks.values()):           # a clean slate: no tasks, an empty inbox, one open directive
            del org.tasks[t.id]
        ceo.inbox.clear()
        org.directives = {"dr_plan": Directive("dr_plan", "Write the business plan", to_id=ceo.id)}
        org.save_state()
        assert not org.has_open_work(ceo)

        org2 = Org(cfg)
        assert org2.load_state()
        assert any("restarted" in e.get("text", "") for e in org2.agents[ceo.id].inbox)
    run(go())


def test_staff_are_named_by_job_title(tmp_path):
    from conftest import make_cfg, run
    from workforce.org import Org

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        a = org.hire(kind="worker", tier="junior", title="Copywriter", specialty="Etsy listings", parent_id=ceo.id,
                     by="human", name="Zoe")
        b = org.hire(kind="worker", tier="junior", title="Copywriter", specialty="Emails", parent_id=ceo.id, by="human")
        assert (a.name, b.name) == ("Copywriter", "Copywriter 2")
        org.fire(b.id, by="human", reason="test")
        c = org.hire(kind="worker", tier="junior", title="Copywriter", specialty="Ads", parent_id=ceo.id, by="human")
        assert c.name == "Copywriter 2"                     # fired staff don't hold on to a name
        a.name = "Omar"                                     # a business saved with personal names
        assert org.use_title_names() == {"Omar": "Copywriter"}
        assert "Omar → Copywriter" in org.feed[-1].text
        await org.stop()
    run(go())
