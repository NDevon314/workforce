"""The checklists for what the public sees come with the tasks they fit, for every kind of worker, and with no others."""
import asyncio

import pytest
from conftest import make_cfg

from workforce import prompts
from workforce import public_ready as pr
from workforce.org import Org


@pytest.mark.parametrize("text,public,screens", [
    ("Build the website for the bike shop", True, True), ("Public check: the spring mailing", True, False),
    ("Write the refund policy", True, False), ("Design the HUD and main menu", False, True), ("Make a web app for bookings", True, True),
    ("Draw twelve animals to print", False, False), ("Compare three printers", False, False), ("Build a guide to bread", False, False),
    ("Cut the video for the channel", False, False), ("", False, False),
    ("Publish the public product listing", True, False), ("Send a marketing email", True, False), ("Design the pricing page", True, True),
    ("Build the product page", True, True), ("Fix the sign in screen", False, True), ("Improve the log-in page", False, True),
    ("Run git checkout main", False, False), ("Checkout the branch and run the tests", False, False), ("Make the checkout faster", True, True),
    ("Review the cookie recipe", False, False), ("Bake cookies for the photo", False, False), ("Add a cookie banner", True, False)])
def test_a_task_gets_the_lists_it_needs(text, public, screens):
    got = pr.block(text)
    assert (pr.PUBLIC_LIST in got, pr.SCREEN_LIST in got) == (public, screens)


def test_every_kind_of_staff_gets_them(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        boss = org.top_leaders()[0]
        org.pause(boss.id)
        w = org.hire(kind="worker", tier="junior", title="Maker", specialty="", parent_id=boss.id, by="human")
        org.pause(w.id)
        site = org.assign(by="human", assignee_id=w.id, title="Website", instructions="Build the website")
        other = org.assign(by="human", assignee_id=w.id, title="Drawing", instructions="Draw a bicycle")
        for t, wanted in ((site, True), (other, False)):
            for text in (prompts.worker_task_message(org, w, t), prompts.claude_code_prompt(org, w, t, [])):
                assert (pr.PUBLIC_LIST in text) == wanted and (pr.SCREEN_LIST in text) == wanted
        assert pr.HONEST in prompts.worker_system(org, w) and pr.HONEST in prompts.claude_code_prompt(org, w, other, [])
        leader = prompts.leader_system(org, boss)
        assert pr.HONEST in leader and pr.LEADER in leader and pr.PUBLIC_LIST not in leader
        await org.stop()
    asyncio.run(go())


def test_a_check_asked_for_the_way_leaders_are_told_to_brings_the_list():
    assert '"public check"' in pr.LEADER and pr.PUBLIC_LIST in pr.block("Public check of the shop")
