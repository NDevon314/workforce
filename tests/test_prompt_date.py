"""Every worker is told today's date: their model doesn't know it."""
import time

from conftest import make_cfg, run
from workforce import prompts
from workforce.models import Task
from workforce.org import Org


def test_workers_are_told_the_date(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        boss = org.top_leaders()[0]
        a = org.hire(kind="worker", tier="senior", title="Writer", specialty="x", parent_id=boss.id, by="human")
        t = Task(id="t1", title="x", instructions="y", assigned_by=boss.id, assignee_id=a.id)
        for text in (prompts.worker_task_message(org, a, t), prompts.claude_code_prompt(org, a, t, [])):
            assert time.strftime("%Y-%m-%d") in text
        await org.stop()
    run(go())
