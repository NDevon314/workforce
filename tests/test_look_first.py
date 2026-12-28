"""Before building something that surely exists, staff look for a free tool and check its licence."""
from conftest import make_cfg, run
from workforce import prompts
from workforce.org import Org


def test_leaders_workers_and_engineers_look_first(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start()
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="junior", title="Kiosk Builder", specialty="", parent_id=ceo.id, by="human")
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Build the kiosk map", instructions="Build it.")

        def said():
            return prompts.leader_system(org, ceo), prompts.worker_system(org, w), prompts.claude_code_prompt(org, w, t, [])
        assert "Look before you build" in said()[0] and "each main job" in said()[0]
        for text in said():
            assert prompts.LICENCES in text and prompts.SEARCH_WELL in text
        assert all("api.github.com/search" in text for text in said()[1:])
        org.cfg["web"]["enabled"] = False       # nothing to look with
        assert not any(prompts.LICENCES in text or prompts.SEARCH_WELL in text for text in said())
        await org.stop()
    run(go())
