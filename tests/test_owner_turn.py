"""Leaders put work that waits for the boss on a card, and don't re-check work nobody can run."""
import pytest

from conftest import make_cfg, run
from workforce import plans, prompts
from workforce.org import Org, OrgError


def test_leaders_are_told(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        boss = org.top_leaders()[0]
        text = " ".join(prompts.leader_system(org, boss).split())
        assert "Answer Done when you have" in text and "never send a second one" in text
        assert "one check by a second person and one round of fixes" in text and "with a separate_reason, only when" in text
        await org.stop()
    run(go())


def test_a_plan_reaches_the_boss_whole_or_goes_back(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        boss = org.top_leaders()[0]
        d = org.directive("Open a kite shop", to_id=boss.id)
        d.plan_state, d.plan_first = "needed", True
        steps = [f"Designer {n}: " + "draws a kite and shows it, " * 9 + "THE END." for n in range(8)]
        risks, cost = "The wind may drop. " * 25 + "LAST RISK.", "Two hours of drawing. " * 15 + "LAST COST."
        q = plans.submit(org, boss.id, d.id, steps=steps, risks=risks, cost_estimate=cost)
        assert all(s in q.text for s in (*steps, risks, cost)) and d.plan["steps"] == steps
        d.plan_state = "approved"
        assert "THE END." in plans.directive_note(org, d)
        d.plan_state = "changes"
        with pytest.raises(OrgError, match="Step 2 is too long.*Shorten it"):
            plans.submit(org, boss.id, d.id, steps=[steps[0], "x " * 400, steps[1]])
        assert q.status == "open"          # the card the boss has stays until a new one can replace it
        await org.stop()
    run(go())
