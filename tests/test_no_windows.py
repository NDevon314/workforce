"""Staff on Windows are told how to run something in the background without opening terminal windows."""
import os

import pytest

from conftest import make_cfg, run
from workforce import prompts
from workforce.models import Task
from workforce.org import Org


@pytest.mark.skipif(os.name != "nt", reason="terminal windows only open by themselves on Windows")
@pytest.mark.parametrize("shell", [True, False])
def test_staff_are_told_not_to_open_windows(tmp_path, shell):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["tools"]["allow_shell"] = shell
        org = Org(cfg)
        await org.start(load=False)
        boss = org.top_leaders()[0]
        a = org.hire(kind="worker", tier="senior", title="Writer", specialty="x", parent_id=boss.id, by="human")
        t = Task(id="t1", title="x", instructions="y", assigned_by=boss.id, assignee_id=a.id)
        assert (prompts.NO_WINDOWS in prompts.worker_system(org, a)) == shell
        assert prompts.NO_WINDOWS in prompts.claude_code_prompt(org, a, t, [])    # these have a shell of their own
        await org.stop()
    run(go())
