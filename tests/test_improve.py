"""Chief of Staff routing and self-improvement (reviews, retros, coaching, re-tiering, playbook)."""
from conftest import make_cfg, run, wait_for

from workforce import prompts
from workforce.models import FIRED
from workforce.org import Org


def test_chief_of_staff_briefs_and_reports(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        cos = org.comms_agent()
        assert cos and cos.parent_id is None and cos not in org.top_leaders()
        d = org.directive("make me a logo thing for the coffee brand idk, something cozy")
        assert d.to_id == cos.id
        assert await wait_for(lambda: org.directives[d.id].status == "closed")
        briefs = [b for b in org.directives.values() if b.origin_id == d.id]
        assert briefs and briefs[0].to_id == org.top_leaders()[0].id and "Objective" in briefs[0].text
        assert briefs[0].status == "closed"
        kinds = [(f.kind, f.from_id) for f in org.feed]
        assert ("brief", cos.id) in kinds
        assert any(f.kind == "report" and f.from_id == cos.id and f.directive_id == d.id for f in org.feed)
        # the CEO's own report went to the Chief of Staff, not straight to the boss
        ceo = org.top_leaders()[0]
        assert not any(f.kind == "report" and f.from_id == ceo.id for f in org.feed)
        await org.stop()
    run(go())


def test_reviews_retros_and_playbook(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["improvement"]["review_every_tasks"] = 2
        org = Org(cfg)
        await org.start(load=False)
        d = org.directive("Plan a product launch")
        assert await wait_for(lambda: org.directives[d.id].status == "closed")
        assert await wait_for(lambda: any(l["topic"] == "delivery" for l in org.lessons), timeout=10), "retro recorded a lesson"
        assert await wait_for(lambda: any(a.guidance for a in org.agents.values() if a.alive), timeout=10), "review led to coaching"
        assert (org.root / "PLAYBOOK.md").exists()
        # lessons and coaching flow into prompts
        coached = next(a for a in org.agents.values() if a.alive and a.guidance)
        org.record_lesson("human", "launch plans", "Always include a launch checklist for launch plans.")
        w = next(a for a in org.agents.values() if a.alive and a.kind == "worker")
        w.guidance = "- Be terse."
        t = org.assign(by="human", assignee_id=w.id, title="Write launch plan", instructions="A launch plan") if w.parent_id is None else None
        sys_prompt = prompts.worker_system(org, w)
        assert "Be terse" in sys_prompt
        assert "launch checklist" in prompts._lessons_block(org, "launch plan")
        assert coached.guidance in (prompts.worker_system(org, coached) if coached.kind == "worker" else prompts.leader_system(org, coached))
        await org.stop()
    run(go())


def test_set_tier_and_coach_by_human(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="senior", title="W", specialty="", parent_id=ceo.id, by="human")
        org.set_tier("human", w.id, "local", "save tokens")
        assert w.tier == "local"
        org.coach("human", w.id, "- Use bullet points")
        assert w.guidance == "- Use bullet points"
        _, repl = org.fire(w.id, by="human", reason="test", replace=True)
        assert repl.guidance == "- Use bullet points"
        await org.stop()
    run(go())


def test_leader_saying_same_thing_each_turn_is_not_stuck(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        for _ in range(3):
            d = org.directive("Another small job")
            assert await wait_for(lambda: org.directives[d.id].status == "closed")
        assert not any(a.status == FIRED for a in org.agents.values())
        assert not any("Repeating" in e.text for a in org.agents.values() for e in a.log)
        await org.stop()
    run(go())


def test_fired_ceo_hands_directives_to_replacement(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["comms"]["enabled"] = False
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        org.pause(ceo.id)
        d = org.directive("Do it")
        _, repl = org.fire(ceo.id, by="human", reason="swap", replace=True)
        assert org.directives[d.id].to_id == repl.id
        assert await wait_for(lambda: org.directives[d.id].status == "closed")
        await org.stop()
    run(go())
