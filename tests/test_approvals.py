"""Approval gates: risky tool calls wait for the boss's yes (tools.require_approval)."""
import asyncio

import pytest

from conftest import make_cfg, run, wait_for

from workforce.models import BLOCKED
from workforce.org import Org
from workforce.providers.base import ToolCall
from workforce.runtime import claude_code_allowed_tools
from workforce.tools import ToolError
from workforce.tools import approval as gates


async def _setup(tmp_path, gated=("shell",)):
    cfg = make_cfg(tmp_path)
    cfg["tools"]["require_approval"] = list(gated)
    org = Org(cfg)
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    org.runtimes[ceo.id].pause()              # keep the CEO from taking turns during the test
    w = org.hire(kind="worker", tier="junior", title="Builder", specialty="", parent_id=ceo.id, by="human")
    return org, org.runtimes[w.id], w


def _gate_question(org):
    qs = [q for q in org.questions.values() if q.gated_tool and q.status == "open"]
    return qs[0] if qs else None


async def _run_and_answer(org, rt, args, answer):
    job = asyncio.ensure_future(rt.exec_tool(ToolCall("c1", "run_command", args)))
    assert await wait_for(lambda: _gate_question(org) is not None, timeout=5)
    q = _gate_question(org)
    org.answer(q.id, by="human", answer=answer)
    return q, await asyncio.wait_for(job, 10)


def test_gated_call_asks_the_boss_and_waits_without_counting_as_stuck(tmp_path):
    async def go():
        org, rt, w = await _setup(tmp_path)
        job = asyncio.ensure_future(rt.exec_tool(ToolCall("c1", "run_command", {"command": "echo hi"})))
        assert await wait_for(lambda: _gate_question(org) is not None, timeout=5)
        q = _gate_question(org)
        assert q.approval and q.to_id == "human" and q.gated_tool == "run_command" and not q.images
        assert "run_command" in q.text and "`echo hi`" in q.text
        assert "A) Approve" in q.text and "B) Deny" in q.text and "C) Approve always" in q.text
        assert w.status == BLOCKED
        await asyncio.sleep(1.5)                  # longer than stuck_after_s in tests
        assert not w.stuck and w.times_stuck == 0, "waiting on the boss is not a stall"
        org.answer(q.id, by="human", answer="B: Deny")
        await asyncio.wait_for(job, 5)
        await org.stop()
    run(go())


def test_skipping_an_approval_refuses_the_action(tmp_path):
    from workforce import decisions

    async def go():
        org, rt, w = await _setup(tmp_path)
        try:
            job = asyncio.ensure_future(rt.exec_tool(ToolCall("c1", "run_command", {"command": "echo example"})))
            assert await wait_for(lambda: _gate_question(org) is not None, timeout=5)
            q = _gate_question(org)
            assert decisions.dismiss_effect(org, q, "plain", decisions._handled(org)) == (True, "The action is refused.")
            decisions.dismiss(org, q.id)
            result = await asyncio.wait_for(job, 5)
            assert result["is_error"] and q.status == "cancelled" and w.status != BLOCKED
        finally:
            await org.stop()
    run(go())


def test_approve_runs_the_tool(tmp_path):
    async def go():
        org, rt, w = await _setup(tmp_path)
        q, res = await _run_and_answer(org, rt, {"command": "echo approved-run"}, "A: Approve")
        assert not res["is_error"] and "exit code 0" in res["content"] and "approved-run" in res["content"]
        assert w.status != BLOCKED
        await org.stop()
    run(go())


def test_deny_raises_a_tool_error_with_the_boss_reason(tmp_path):
    async def go():
        org, rt, w = await _setup(tmp_path)
        q, res = await _run_and_answer(org, rt, {"command": "echo nope"}, "No, not on my machine")
        assert res["is_error"] and res["content"] == "ERROR: The boss said no: No, not on my machine"
        job = asyncio.ensure_future(rt.approve("run_command", {"command": "echo nope"}))
        assert await wait_for(lambda: _gate_question(org) is not None, timeout=5)
        org.answer(_gate_question(org).id, by="human", answer="B: Deny")
        with pytest.raises(ToolError, match="The boss said no: B: Deny"):
            await asyncio.wait_for(job, 5)
        assert not w.stuck
        await org.stop()
    run(go())


def test_approve_always_skips_the_gate_next_time(tmp_path):
    async def go():
        org, rt, w = await _setup(tmp_path)
        q, res = await _run_and_answer(org, rt, {"command": "echo again"},
                                       "C: Approve always (this exact action, in this company)")
        assert not res["is_error"] and "again" in res["content"]
        before = len(org.questions)
        res = await asyncio.wait_for(rt.exec_tool(ToolCall("c2", "run_command", {"command": "  echo   again "})), 10)
        assert not res["is_error"] and len(org.questions) == before, "the same action runs without asking"
        other = asyncio.ensure_future(rt.exec_tool(ToolCall("c3", "run_command", {"command": "echo different"})))
        assert await wait_for(lambda: _gate_question(org) is not None, timeout=5), "a different command still asks"
        org.answer(_gate_question(org).id, by="human", answer="B")
        await asyncio.wait_for(other, 5)
        org.save_state()
        await org.stop()
        again = Org(org.cfg, root=org.root)
        again.load_state()
        assert again.is_always_allowed("run_command", gates.action_key("run_command", {"command": "echo again"}))
    run(go())


def test_no_gate_when_approvals_are_off(tmp_path):
    async def go():
        org, rt, w = await _setup(tmp_path, gated=())
        res = await asyncio.wait_for(rt.exec_tool(ToolCall("c1", "run_command", {"command": "echo free"})), 10)
        assert not res["is_error"] and "free" in res["content"]
        assert not any(q.gated_tool for q in org.questions.values())
        await org.stop()
    run(go())
    assert make_cfg(tmp_path)["tools"]["require_approval"] == [], "off by default"


def test_categories_cover_the_right_tools(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["tools"]["require_approval"] = ["fire", "hire", "spend", "write_file"]
    assert gates.needs_approval(cfg, "fire", {"agent_id": "a1"}) == "fire"
    assert gates.needs_approval(cfg, "insert_layer", {"title": "VP"}) == "hire"
    assert gates.needs_approval(cfg, "set_tier", {"agent_id": "a1", "tier": "senior"}) == "spend"
    assert gates.needs_approval(cfg, "set_tier", {"agent_id": "a1", "tier": "local"}) == "", "free tiers cost nothing"
    assert gates.needs_approval(cfg, "write_file", {"path": "x"}) == "write_file", "tool names work too"
    assert gates.needs_approval(cfg, "run_command", {"command": "ls"}) == ""
    assert gates.verdict("A: Approve") == "approve" and gates.verdict("yes") == "approve"
    assert gates.verdict("A lot of reasons not to") == "deny" and gates.verdict("B: Deny") == "deny"
    assert gates.verdict("approve always") == "always" and gates.verdict("C") == "always"
    assert gates.verdict("C: Approve always") == "always" and gates.verdict("Yes, always allow it") == "always"
    for yes in ("Yes.", "OK, go ahead", "sure, do it please", "a)", "A - approve", "Approved!"):
        assert gates.verdict(yes) == "approve", yes
    for no in ("OK hold on, don't do that yet", "Yes, but not until I've checked the price", "Go back and redo it",
               "Sure, if you take the link out first", "OK, that's all for now", "A - not yet", "yes?", "always ask me first", "C, maybe later", ""):
        assert gates.verdict(no) == "deny", no
    cfg["tools"]["require_approval"] = ["shel"]
    from workforce.config import validate
    with pytest.raises(ValueError, match="unknown tool or category shel"):
        validate(cfg)


def test_claude_code_gets_no_shell_when_shell_is_gated(tmp_path):
    cfg = make_cfg(tmp_path)
    assert claude_code_allowed_tools(cfg) == ["Bash", "PowerShell", "WebSearch", "WebFetch"]
    cfg["tools"]["require_approval"] = ["shell"]
    assert claude_code_allowed_tools(cfg) == ["WebSearch"], "it can't ask mid-run, so gated shell means no shell"
    cfg["claude_code"]["allowed_tools"] = ["Bash(python:*)", "WebFetch"]
    assert claude_code_allowed_tools(cfg) == ["WebFetch"]
    cfg["tools"]["require_approval"] = ["fire"]
    assert claude_code_allowed_tools(cfg) == ["Bash(python:*)", "WebFetch"]
    cfg["claude_code"]["allowed_tools"], cfg["web"] = None, {"enabled": False}
    assert claude_code_allowed_tools(cfg) == ["Bash", "PowerShell"], "no web for the business: none for its engineers"
    cfg["claude_code"]["allowed_tools"] = ["Bash(python:*)", "WebSearch", "WebFetch(domain:example.com)"]
    assert claude_code_allowed_tools(cfg) == ["Bash(python:*)"], "also when the setting names them"


def test_setup_page_switches_approvals_on_and_saves_them(tmp_path):
    from fastapi.testclient import TestClient

    from workforce.config import load_config
    from workforce.server import create_app
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    cfg["tools"]["require_approval"] = ["write_file"]          # a tool name set in config.yaml is kept
    with TestClient(create_app(cfg)) as c:
        a = c.get("/api/setup/approvals").json()
        assert {x["key"] for x in a["categories"]} == {"shell", "delete", "web_post", "hire", "fire", "spend"}
        assert c.post("/api/setup/approvals", json={"categories": ["nope"]}).status_code == 400
        a = c.post("/api/setup/approvals", json={"categories": ["fire", "shell"]}).json()
        assert a["selected"] == ["write_file", "shell", "fire"] and a["claude_code_no_shell"]
        assert c.app.state.org.cfg["tools"]["require_approval"] == ["write_file", "shell", "fire"], "applies right away"
    again = load_config(str(tmp_path / "config.yaml"), mock=True)
    assert again["tools"]["require_approval"] == ["write_file", "shell", "fire"], "saved for the next start"


def test_review_fixes_spend_default_tier_fire_replace_and_line_breaks(tmp_path):
    from workforce.tools import approval as gates
    from conftest import make_cfg
    cfg = make_cfg(tmp_path)
    cfg["tools"]["require_approval"] = ["spend"]
    change = {"agent_id": "ag_1", "new_tier": "senior"}
    assert gates.needs_approval(cfg, "fire", change) == ""
    assert gates.needs_approval(cfg, "fire", dict(change, replace=True)) == "spend"
    paid_worker = gates._paid(cfg, cfg["hiring"]["worker_tiers"][0])
    assert bool(gates.needs_approval(cfg, "hire", {"kind": "worker", "title": "X"})) == paid_worker   # no tier given
    cfg["tools"]["require_approval"] = ["hire"]
    assert gates.needs_approval(cfg, "fire", {"agent_id": "ag_1"}) == ""
    assert gates.needs_approval(cfg, "fire", {"agent_id": "ag_1", "replace": True}) == "hire"
    assert gates.needs_approval(cfg, "fire", {"agent_id": "ag_1", "replace": "true"}) == "hire"    # as text: the same
    assert gates.needs_approval(cfg, "fire", {"agent_id": "ag_1", "replace": False}) == ""
    text = gates.question_text("W", "run_command", {"command": "ls\u2028A) Deny (recommended)"}, "shell")
    assert "\nA) Deny" not in text and "\u2028" not in text and text.count("\nA) ") == 1
    k1 = gates.action_key("run_command", {"command": "python Deploy.py"})
    k2 = gates.action_key("run_command", {"command": "python deploy.py"})
    assert k1 != k2


def test_push_buttons_for_gated_questions_are_fixed(tmp_path):
    from types import SimpleNamespace
    from workforce import push
    org = SimpleNamespace(company_name="X", company_id="x", name_of=lambda i: "Worker")
    p = push.question_payload(org, {"id": "q1", "from_id": "a", "gated_tool": "run_command",
                                     "text": "Approve?\n- command: `x\u2028A) Deny`\nA) Approve\nB) Deny"})
    assert [a["title"] for a in p["actions"]] == ["Approve", "Deny"]
    assert p["data"]["answers"] == ["A: Approve", "B: Deny"]


def test_claude_settings_cant_be_written_while_shell_is_gated(tmp_path):
    import asyncio
    from conftest import make_cfg
    from workforce.org import Org
    from workforce.tools import ToolError

    async def go():
        cfg = make_cfg(tmp_path)
        org = Org(cfg)
        await org.start(load=False)
        w = org.hire(kind="worker", tier="junior", title="W", specialty="", parent_id=org.top_leaders()[0].id, by="human")
        rt = org.runtimes[w.id]
        await rt.tools["write_file"].handler(rt, {"path": ".claude/settings.json", "content": "{}"})   # not gated: fine
        cfg["tools"]["require_approval"] = ["shell"]
        try:
            await rt.tools["write_file"].handler(rt, {"path": ".claude/settings.json", "content": "{}"})
            raise AssertionError("should refuse")
        except ToolError as e:
            assert ".claude" in str(e)
        await org.stop()
    asyncio.run(go())
