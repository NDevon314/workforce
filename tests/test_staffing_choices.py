"""Agent staffing changes must be deliberate."""
import pytest

from conftest import make_cfg, run
from workforce.org import Org
from workforce.tools.base import ToolError
from workforce.tools.leadership import fire, hire


def test_hire_reuses_staff_and_names_the_existing_report(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        try:
            lead = org.top_leaders()[0]
            rt = org.runtimes[lead.id]
            role = dict(kind="worker", title="Layout Artist", description="Page design")
            await hire(rt, role)
            artist = next(a for a in org.reports(lead.id) if a.title == role["title"])
            with pytest.raises(ToolError, match=artist.id):
                await hire(rt, dict(role, title="  layout-ARTIST ", description="Book layout"))
            await hire(rt, dict(role, title="Cover Artist"))
            assert sum(a.title.endswith("Artist") for a in org.reports(lead.id)) == 2
        finally:
            await org.stop()
    run(go())


@pytest.mark.parametrize("options,replace", [({}, False), ({"replace": True}, True), ({"replace": False}, False),
                                             ({"replace": "true"}, True), ({"replace": "false"}, False)])
def test_fire_only_replaces_when_explicit(tmp_path, options, replace):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        try:
            lead = org.top_leaders()[0]
            rt = org.runtimes[lead.id]
            role = dict(kind="worker", title="Layout Artist", description="Page design")
            await hire(rt, role)
            artist = next(a for a in org.reports(lead.id) if a.title == role["title"])
            await fire(rt, dict(agent_id=artist.id, reason="Reorganizing the team", **options))
            assert bool(artist.replaced_by) is replace
            if not replace:
                await hire(rt, role)
            assert len([a for a in org.reports(lead.id) if a.title == role["title"]]) == 1
        finally:
            await org.stop()
    run(go())
