"""An agent that ends its turn or task in the same step as a call that failed hasn't seen the failure yet."""
import pytest

from conftest import make_cfg, run
from workforce.org import Org
from workforce.providers.base import Reply, ToolCall


async def _start(tmp_path):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False, halted=True)
    return org, org.top_leaders()[0]


@pytest.mark.parametrize("fixes", [True, False])
def test_a_leader_reads_the_failure_before_its_turn_ends(tmp_path, fixes):
    async def go():
        org, lead = await _start(tmp_path)
        rt, seen = org.runtimes[lead.id], []

        async def llm(system, messages):
            seen.append(messages[-1])
            to = lead.id if len(seen) == 1 or not fixes else "human"
            return Reply(tool_calls=[ToolCall("a", "assign_task", {"agent_id": "ag_nobody", "title": "Bake", "instructions": "x"})
                                     if to != "human" else ToolCall("a", "update_notebook", {"content": "Nobody to bake."}),
                                     ToolCall("b", "end_turn", {"summary": "The baking is out." if to != "human" else "Not sent."})])

        rt.llm = llm
        await rt.run_turn([{"kind": "message", "text": "Bake a pie."}])
        assert "Not ended: assign_task failed" in seen[1]["results"][1]["content"] and seen[1]["results"][1]["is_error"]
        assert (len(seen), lead.last_turn_summary) == ((2, "Not sent.") if fixes else (3, "The baking is out."))
        await org.stop()
    run(go())


def test_a_finish_that_was_held_back_still_counts(tmp_path):
    async def go():
        org, lead = await _start(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Baker", specialty="", parent_id=lead.id, by="human")
        t = org.assign(by=lead.id, assignee_id=w.id, title="Write the recipe", instructions="x")
        rt, n = org.runtimes[w.id], []

        async def llm(system, messages):
            n.append(1)
            if len(n) > 1:
                return Reply(text="The task is finished; the second file isn't needed.")
            return Reply(tool_calls=[ToolCall("a", "write_file", {"path": "recipe.txt", "content": "Plums."}),
                                     ToolCall("b", "write_file", {"path": "../../copy.txt", "content": "Plums."}),
                                     ToolCall("c", "finish", {"result": "Wrote recipe.txt.", "lesson": "Write it once."})])

        rt.llm = llm
        org.start_task(t, w)
        await rt.run_task(t)
        assert t.status == "done" and t.result.startswith("Wrote recipe.txt.") and "isn't needed" in t.result
        await org.stop()
    run(go())


def test_a_worker_reads_the_failure_before_its_task_is_done(tmp_path):
    async def go():
        org, lead = await _start(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Baker", specialty="", parent_id=lead.id, by="human")
        t = org.assign(by=lead.id, assignee_id=w.id, title="Write the recipe", instructions="x")
        rt, n = org.runtimes[w.id], []

        async def llm(system, messages):
            n.append(1)
            path = "../../outside.txt" if len(n) == 1 else "recipe.txt"
            return Reply(tool_calls=[ToolCall("a", "write_file", {"path": path, "content": "Plums."}),
                                     ToolCall("b", "finish", {"result": f"Wrote {path}."})])

        rt.llm = llm
        org.start_task(t, w)
        await rt.run_task(t)
        assert (len(n), t.status, t.result) == (2, "done", "Wrote recipe.txt.")
        await org.stop()
    run(go())


@pytest.mark.parametrize("sees_it", [True, False])
def test_a_worker_who_gives_up_beside_work_that_went_through_looks_again(tmp_path, sees_it):
    async def go():
        org, lead = await _start(tmp_path)
        w = org.hire(kind="worker", tier="junior", title="Baker", specialty="", parent_id=lead.id, by="human")
        t = org.assign(by=lead.id, assignee_id=w.id, title="Write the recipe", instructions="x")
        rt, seen = org.runtimes[w.id], []

        async def llm(system, messages):
            seen.append(messages[-1])
            if len(seen) > 1 and sees_it:
                return Reply(tool_calls=[ToolCall("c", "finish", {"result": "Wrote recipe.txt."})])
            return Reply(tool_calls=[ToolCall("a", "write_file", {"path": "recipe.txt", "content": "Plums."}),
                                     ToolCall("b", "finish", {"result": "Nothing written: no file tool here.", "success": False})])

        rt.llm = llm
        org.start_task(t, w)
        await rt.run_task(t)
        assert "write_file worked in this same step" in seen[1]["results"][1]["content"]
        assert len(seen) == 2 and t.status == ("done" if sees_it else "failed"), "once is enough"
        await org.stop()
    run(go())
