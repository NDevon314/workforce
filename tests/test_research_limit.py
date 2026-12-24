"""A research task gets a set number of searches and pages, then writes up what it has."""
import pytest

from conftest import make_cfg, run
from workforce.org import Org
from workforce.providers.base import Reply, ToolCall
from workforce.tools.base import ToolError


@pytest.mark.parametrize("research,most,looked", [(True, 6, 6), (True, 0, 9), (False, 6, 9)])
def test_lookups_stop_at_the_limit_and_the_task_still_finishes(tmp_path, research, most, looked):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["limits"]["research_lookups"] = most
        org = Org(cfg)
        await org.start(load=False, halted=True)
        lead = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="junior", title="Researcher", specialty="", parent_id=lead.id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="Plum prices", instructions="Find them.", research_only=research)
        rt, pages, results = org.runtimes[w.id], [], []

        async def page(rt, args):
            pages.append(args["url"])
            return "Plums cost $3."

        rt.tools = {**rt.tools}
        tool = rt.tools["fetch_url"]
        rt.tools["fetch_url"] = type(tool)(**{**tool.__dict__, "handler": page})

        async def llm(system, messages):
            assert ("searches and pages in all" in messages[0]["content"]) == (research and most > 0)
            if messages[-1]["role"] == "tool":
                results.extend(r["content"] for r in messages[-1]["results"])
            if len(results) >= 9:
                return Reply(tool_calls=[ToolCall("z", "finish", {"result": "Plums cost $3."})])
            n = len(results)
            return Reply(tool_calls=[ToolCall(f"c{i}", "fetch_url", {"url": f"https://example.com/{i}"}) for i in range(n, n + 3)])

        rt.llm = llm
        org.start_task(t, w)
        await rt.run_task(t)
        assert len(pages) == looked and t.status == "done"
        assert sum("Not looked up" in r for r in results) == 9 - looked
        assert any("1 of 6 searches and pages left" in r for r in results) == (looked == 6)
        await org.stop()
    run(go())


def test_a_retry_starts_over_failed_pages_are_free_and_the_tools_go_away_when_ignored(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["limits"]["research_lookups"] = 2
        org = Org(cfg)
        await org.start(load=False, halted=True)
        w = org.hire(kind="worker", tier="junior", title="Researcher", specialty="", parent_id=org.top_leaders()[0].id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="Plum prices", instructions="Find them.", research_only=True)
        rt, pages, offered = org.runtimes[w.id], [], []

        async def page(rt, args):
            if "blocked" in args["url"]:
                raise ToolError("403")
            pages.append(args["url"])
            return "x" * 200_000

        tool = rt.tools["fetch_url"]
        rt.tools = {**rt.tools, "fetch_url": type(tool)(**{**tool.__dict__, "handler": page})}

        async def llm(system, messages):
            offered.append("fetch_url" in [s["name"] for s in rt.tool_specs()])
            if not offered[-1]:
                return Reply(tool_calls=[ToolCall("z", "finish", {"result": "Plums cost $3."})])
            n = len(offered)
            return Reply(tool_calls=[ToolCall("a", "fetch_url", {"url": f"https://example.com/{'blocked' if n == 1 else n}"})])

        rt.llm = llm
        org.start_task(t, w)
        await rt.run_task(t)
        assert len(pages) == 2 and offered == [True] * 6 + [False] and t.status == "done"
        rt._loop_task_id = t.id
        out = await rt.exec_tool(ToolCall("q", "fetch_url", {"url": "https://example.com/late"}))
        assert "Not looked up" in out["content"]
        offered.clear()
        t2 = org.assign(by="human", assignee_id=w.id, title="Plum prices again", instructions="Find them.", research_only=True)
        org.start_task(t2, w)
        await rt.run_task(t2)
        assert len(pages) == 4, "each run starts with all of its lookups"
        await org.stop()
    run(go())
