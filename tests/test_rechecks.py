"""A stalled leader should get a chance to act while the checks are still in context."""
import pytest

from conftest import make_cfg, run
from workforce.models import Directive
from workforce.org import Org
from workforce.providers.base import Reply, ToolCall


@pytest.mark.parametrize("ending", ["end_turn", "text", "disabled", "step_cap", "no_action"])
def test_read_only_stall_keeps_the_findings_for_the_report(tmp_path, ending):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False, halted=True)
        try:
            lead = org.top_leaders()[0]
            rt = org.runtimes[lead.id]
            org.directives["dr_sample"] = Directive("dr_sample", "Check the menu and report.", lead.id)
            (org.root / "menu.txt").write_text("Plum pie", encoding="utf-8")
            if ending == "disabled":
                org.cfg["limits"]["stall_retries"] = 0
            if ending == "step_cap":
                org.cfg["limits"]["max_steps_per_turn"] = 2
            calls = []

            async def llm(system, messages):
                calls.append(messages[-1]["role"])
                if len(calls) == 1:
                    return Reply(tool_calls=[ToolCall("one", "read_file", {"path": "menu.txt"})])
                if len(calls) == 2:
                    if ending == "text":
                        return Reply(text="Verifying the menu.")
                    return Reply(tool_calls=[ToolCall("two", "end_turn", {"summary": "Verifying the menu."})])
                assert "Plum pie" in messages[2]["results"][0]["content"]
                assert "report_to_boss" in messages[-1]["content"]
                assert "dr_sample" in messages[-1]["content"]
                if ending == "no_action":
                    return Reply(text="Still checking the menu.")
                return Reply(tool_calls=[
                    ToolCall("three", "report_to_boss", {"directive_id": "dr_sample", "message": "Plum pie is listed.",
                                                          "close_directive": True}),
                    ToolCall("four", "end_turn", {"summary": "Report sent."}),
                ])

            rt.llm = llm
            await rt.run_turn([{"kind": "directive", "ref": "dr_sample", "text": "Check the menu and report."}])
            if ending in ("disabled", "step_cap"):
                assert calls == ["user", "tool"]
                assert lead.stalls == 1
                return
            assert calls == ["user", "tool", "user"]
            if ending == "no_action":
                assert lead.stalls == 2   # one retry spent, not an extra allowance
                assert org.directives["dr_sample"].status == "open"
                return
            assert org.directives["dr_sample"].status == "closed"
            assert not lead.stalls
        finally:
            await org.stop()
    run(go())
