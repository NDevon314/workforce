"""Real-provider code paths, exercised offline with stand-ins for Claude API, Ollama and the Claude Code CLI."""
import json
import os
from types import SimpleNamespace

import httpx
import pytest

from conftest import fake_program, make_cfg, run, wait_for

from workforce import importer as imp
from workforce.models import FIRED
from workforce.org import Org
from workforce.providers import anthropic as anth
from workforce.providers import ollama as oll
from workforce.providers.base import Provider, Reply, ToolCall
from workforce.providers.claude_login import ClaudeLoginProvider
from workforce.providers.codex_login import CodexLoginProvider
from workforce.providers.ollama import parse_text_tool_calls, to_ollama
from workforce.tools.media import render_workflow


def test_anthropic_conversion_merges_roles():
    msgs = [
        {"role": "user", "content": "do it"},
        {"role": "assistant", "text": "ok", "tool_calls": [{"id": "t1", "name": "write_file", "args": {"path": "a"}}]},
        {"role": "tool", "results": [{"id": "t1", "name": "write_file", "content": "done", "is_error": False}]},
        {"role": "user", "content": "[note] hurry"},
    ]
    out = anth.to_anthropic(msgs)
    assert [m["role"] for m in out] == ["user", "assistant", "user"]
    assert out[2]["content"][0]["type"] == "tool_result" and out[2]["content"][1]["type"] == "text"
    assert out[1]["content"][1] == {"type": "tool_use", "id": "t1", "name": "write_file", "input": {"path": "a"}}


def test_ollama_conversion_and_text_tool_fallback():
    msgs = [{"role": "user", "content": "x"},
            {"role": "assistant", "text": "", "tool_calls": [{"id": "c", "name": "finish", "args": {"result": "r"}}]},
            {"role": "tool", "results": [{"id": "c", "name": "finish", "content": "ok"}]}]
    out = to_ollama("sys", msgs)
    assert out[0]["role"] == "system" and out[2]["tool_calls"][0]["function"]["name"] == "finish" and out[3]["role"] == "tool"
    calls = parse_text_tool_calls('```json\n{"name": "write_file", "arguments": {"path": "a.md", "content": "hi"}}\n```', {"write_file"})
    assert calls and calls[0].name == "write_file" and calls[0].args["path"] == "a.md"
    assert parse_text_tool_calls('{"name": "rm_rf", "arguments": {}}', {"write_file"}) == []


def test_comfy_template_rendering():
    tpl = '{"1": {"inputs": {"text": "{{prompt}}", "seed": "{{seed}}", "w": "{{width}}"}}}'
    wf = render_workflow(tpl, {"prompt": 'a "quoted" cat\nnewline', "seed": 42, "width": 768})
    assert wf["1"]["inputs"] == {"text": 'a "quoted" cat\nnewline', "seed": 42, "w": 768}


class FakeAnthropic:
    """Scripted Messages API: write a file, then finish. Records requests for inspection."""
    def __init__(self):
        self.requests = []
        self.messages = self

    async def create(self, **kw):
        self.requests.append(kw)
        n = len(self.requests)
        use = lambda i, name, inp: SimpleNamespace(type="tool_use", id=f"tu{i}", name=name, input=inp)
        content = ([SimpleNamespace(type="text", text="Writing it."), use(n, "write_file", {"path": "out/hello.md", "content": "hi"})]
                   if n == 1 else [use(n, "finish", {"result": "Wrote out/hello.md"})])
        return SimpleNamespace(content=content, usage=SimpleNamespace(input_tokens=100, output_tokens=20,
                                                                         cache_read_input_tokens=0, cache_creation_input_tokens=0))


def test_anthropic_worker_tool_loop(tmp_path, monkeypatch):
    async def go():
        cfg = make_cfg(tmp_path, mock=False)
        fake = FakeAnthropic()
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
        monkeypatch.setattr(anth, "_get_client", lambda: fake)
        org = Org(cfg)
        await org.start(load=False)  # CEO is anthropic too, but stays idle without events
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="senior", title="Writer", specialty="", parent_id=ceo.id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="Hello", instructions="Write hello")
        assert await wait_for(lambda: t.status == "done")
        assert (org.root / "out/hello.md").read_text() == "hi"
        req = fake.requests[1]
        assert req["model"] == "claude-sonnet-5-5" and req["tools"][-1].get("cache_control")
        roles = [m["role"] for m in req["messages"]]
        assert roles == ["user", "assistant", "user"] and req["messages"][2]["content"][0]["type"] == "tool_result"
        assert w.tokens_in == 200
        await org.stop()
    run(go())


def test_ollama_worker_via_http(tmp_path, monkeypatch):
    calls = []

    def handler(request: httpx.Request):
        if request.url.path != "/api/chat":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5-coder:14b"}]})
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:  # a weak local model that writes its tool call as text
            msg = {"role": "assistant", "content": '{"name": "write_file", "arguments": {"path": "local.txt", "content": "from ollama"}}'}
        else:
            msg = {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "finish", "arguments": {"result": "ok"}}}]}
        return httpx.Response(200, json={"message": msg, "prompt_eval_count": 50, "eval_count": 10})

    real = httpx.AsyncClient
    monkeypatch.setattr(oll.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def go():
        cfg = make_cfg(tmp_path, mock=False)
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="local", title="Drafter", specialty="", parent_id=ceo.id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="Draft", instructions="Write local.txt")
        assert await wait_for(lambda: t.status == "done")
        assert (org.root / "local.txt").read_text() == "from ollama"
        assert calls[0]["model"] == "qwen2.5-coder:14b" and calls[0]["tools"]
        await org.stop()
    run(go())


FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, sys, time
i = sys.argv.index("-p") + 1
prompt = sys.argv[i] if i < len(sys.argv) and not sys.argv[i].startswith("--") else sys.stdin.read()  # Windows pipes it in
def out(o): print(json.dumps(o), flush=True)
out({"type": "system", "subtype": "init", "model": "fake-sonnet"})
out({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
    "five_hour": {"utilization": 0.12, "resetsAt": int(time.time()) + 600, "status": "allowed"}}}})
out({"type": "assistant", "message": {"content": [{"type": "text", "text": "On it."},
     {"type": "tool_use", "id": "1", "name": "Write", "input": {"file_path": "app.py"}}], "usage": {"input_tokens": 10, "output_tokens": 5}}})
open("app.py", "w").write("print('hi')\n")
out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "1", "content": "ok"}]}})
if "SLOW" in prompt:
    time.sleep(60)
out({"type": "result", "subtype": "success", "is_error": False, "result": "Built app.py", "total_cost_usd": 0.0123})
'''


@pytest.mark.parametrize("final,expected_out", [(True, 30), (False, 23)])
def test_worker_counts_each_response_once_and_reconciles_final_usage(tmp_path, final, expected_out):
    # Two blocks and an output update for the same response, then another response.
    # A missing message id is still a separate call. The CLI final also covers unseen output.
    events = []
    for mid, out in [("first", 5), ("first", 5), ("first", 8), ("second", 5), (None, 5), (None, 5)]:
        usage = {"input_tokens": 10, "cache_read_input_tokens": 1000,
                 "cache_creation_input_tokens": 20, "output_tokens": out}
        events.append({"type": "assistant", "message": {"id": mid, "usage": usage, "content": []}})
    events.append({"type": "result", "subtype": "success", "result": "Done", "total_cost_usd": 0.02,
                   "usage": {"input_tokens": 40, "cache_read_input_tokens": 4000,
                             "cache_creation_input_tokens": 80, "output_tokens": 30}})
    if not final:
        del events[-1]["usage"]
    script = "#!/usr/bin/env python3\nimport sys\nif sys.platform == 'win32': sys.stdin.read()\n"
    script += "".join(f"print({json.dumps(event)!r})\n" for event in events)

    async def go():
        cfg = make_cfg(tmp_path)
        cfg["tiers"]["coder"]["provider"] = "claude_code"
        cfg["claude_code"]["bin"] = fake_program(tmp_path / "claude", script)
        org = Org(cfg)
        await org.start(load=False)
        try:
            w = org.hire(kind="worker", tier="coder", title="Writer", specialty="",
                         parent_id=org.top_leaders()[0].id, by="human")
            t = org.assign(by="human", assignee_id=w.id, title="Notes", instructions="Summarize the outline")
            assert await wait_for(lambda: t.status == "done")
            assert t.tokens == 4120 + expected_out
            assert (w.tokens_in, w.tokens_out) == (4120, expected_out)
            assert w.cost_usd == 0.02
            assert org.ledger.workforce_tokens(0) == 4120 + expected_out
        finally:
            await org.stop()
    run(go())


def test_claude_code_worker_subprocess(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        fake = fake_program(tmp_path / "claude", FAKE_CLAUDE)
        cfg["tiers"]["coder"]["provider"] = "claude_code"
        cfg["claude_code"]["bin"] = fake
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="coder", title="Engineer", specialty="", parent_id=ceo.id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="Build", instructions="Build the app")
        assert await wait_for(lambda: t.status == "done")
        assert t.result == "Built app.py" and (org.root / "app.py").exists()
        assert abs(w.cost_usd - 0.0123) < 1e-9 and w.steps == 1
        five = org.settings()["claude_plan"]["windows"]["five_hour"]
        assert five["pct"] == 12.0 and five["workforce_tokens"] == 15, "Claude Code workers feed the plan meter too"
        # firing mid-run kills the process and hands the task to a replacement
        t2 = org.assign(by="human", assignee_id=w.id, title="Slow", instructions="SLOW job")
        assert await wait_for(lambda: w.status == "acting" and t2.status == "in_progress")
        await wait_for(lambda: False, timeout=0.5)
        proc = org.runtimes[w.id]._proc
        _, repl = org.fire(w.id, by="human", reason="too slow", replace=True)
        assert w.status == FIRED
        await wait_for(lambda: proc.returncode is not None, timeout=5)
        assert proc.returncode is not None, "subprocess was killed"
        assert t2.assignee_id == repl.id
        await org.stop()
    run(go())


FAKE_CLAUDE_ARGS = r'''#!/usr/bin/env python3
import json, os, sys
env = {k: v for k, v in os.environ.items() if k.startswith(("ENABLE_CLAUDEAI", "CLAUDE_C", "ANTHROPIC_API"))}
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "env": env}) + "\n")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "Done"}))
'''
LEAN_FLAGS = {"--safe-mode", "--strict-mcp-config", "--disable-slash-commands"}
LEAN_ENV = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}


def test_claude_code_workers_get_workforces_prompt_not_the_owners_own_setup(tmp_path, monkeypatch):
    """Claude Code gives every session its owner's own CLAUDE.md, memory, skills, plugins, MCP servers and hooks."""
    log = tmp_path / "calls.jsonl"
    for name in [k for k in os.environ if k.startswith(("ENABLE_CLAUDEAI", "CLAUDE_C"))]:
        monkeypatch.delenv(name)                 # whatever the session running the tests has set
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "my-claude"))     # invented: where the sign-in is kept
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "z" * 30)            # fake: must not reach Claude Code
    kept = {"CLAUDE_CONFIG_DIR": str(tmp_path / "my-claude")}
    proj = tmp_path / "bikeshop"
    proj.mkdir()

    async def go():
        cfg = make_cfg(tmp_path)
        cfg["tiers"]["coder"]["provider"] = "claude_code"
        cfg["claude_code"]["bin"] = fake_program(tmp_path / "claude", FAKE_CLAUDE_ARGS)
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        org.pause(ceo.id)          # the pretend leader sometimes fires a worker, on a slow computer before the last task
        w = org.hire(kind="worker", tier="coder", title="Engineer", specialty="", parent_id=ceo.id, by="human")
        for title, brief, lean in (("Build", "Build the app", True),
                                   ("Resume", "Finish it.\n" + imp.resume_line("11111111-2222-4333-8444-555555555555", str(proj)), True),
                                   ("Plain", "Build it as you would yourself", False)):
            org.cfg["claude_code"]["lean"] = lean
            t = org.assign(by="human", assignee_id=w.id, title=title, instructions=brief)
            assert await wait_for(lambda: t.status == "done"), t.result
        await org.stop()
    run(go())
    own, imported, off = [json.loads(x) for x in log.read_text().splitlines()]
    # in the business's folder: Workforce's prompt only, and the sign-in untouched (same Claude folder, the key hidden)
    assert LEAN_FLAGS <= set(own["argv"]) and "--bare" not in own["argv"] and own["env"] == {**LEAN_ENV, **kept}
    assert own["argv"][0] == "-p" and own["argv"][own["argv"].index("--permission-mode") + 1] == "acceptEdits"
    # only the tools engineers use (every description is paid for before work starts), and a session of Workforce's own
    # id, removed after the run (test_claude_resume.py)
    assert own["argv"][own["argv"].index("--tools") + 1].startswith("Bash,PowerShell,Read,Edit")
    assert "--session-id" in own["argv"] and "--no-session-persistence" not in own["argv"]
    assert "Read(./.workforce/**)" in own["argv"][own["argv"].index("--disallowedTools") + 1]
    # a session imported from the owner's own project carries on as it was, in its own folder
    assert "--resume" in imported["argv"] and os.path.realpath(imported["cwd"]) == os.path.realpath(proj)
    assert not {"--tools", "--no-session-persistence"} & {*imported["argv"], *off["argv"]}
    assert not LEAN_FLAGS & set(imported["argv"]) and imported["env"] == kept
    # claude_code.lean: false gives Claude Code as its owner set it up
    assert not LEAN_FLAGS & set(off["argv"]) and off["env"] == kept and "--resume" not in off["argv"]


def test_missing_api_key_runs_locally(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    async def go():
        org = Org(make_cfg(tmp_path, mock=False))
        await org.start(load=False)
        assert org.local_only and org.settings()["claude_key_missing"]
        assert any("Claude isn't connected" in f.text for f in org.feed)
        assert org.top_leaders()[0].effective_tier == "local_lead"
        await org.stop()
    run(go())


def test_missing_api_key_message_not_repeated_on_restart(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    async def go():
        org = Org(make_cfg(tmp_path, mock=False))
        await org.start(load=False)
        await org.stop()
        org2 = Org(make_cfg(tmp_path, mock=False))
        await org2.start()
        assert org2.local_only and org2.settings()["claude_key_missing"]
        assert sum("Claude isn't connected" in f.text for f in org2.feed) == 1, "second start posted the message again"
        await org2.stop()
    run(go())


def test_claude_code_workers_may_run_shell_commands_when_shell_is_allowed(tmp_path):
    from workforce.runtime import claude_code_allowed_tools
    cfg = make_cfg(tmp_path)
    assert claude_code_allowed_tools(cfg) == ["Bash", "PowerShell", "WebSearch", "WebFetch"], "headless runs can't answer prompts, so allow shell up front"
    cfg["tools"]["allow_shell"] = False
    assert claude_code_allowed_tools(cfg) == ["WebSearch"]
    cfg["claude_code"]["allowed_tools"] = ["Bash(python:*)"]
    assert claude_code_allowed_tools(cfg) == ["Bash(python:*)"]


def test_tool_calls_written_one_after_another_are_read():
    write = '{"name": "write_file", "arguments": {"path": "a.md", "content": "a } {"}}'
    done = '{"name": "finish", "arguments": {"result": "r"}}'
    offered = {"write_file", "finish"}
    for text in (write + "\n" + done, write + done, f"{write},\n{done}", f"```json\n{write}\n{done}\n```"):
        assert [c.name for c in parse_text_tool_calls(text, offered)] == ["write_file", "finish"], text
    # not clearly calls: a tool nobody offered, words around them, data that isn't a call
    assert parse_text_tool_calls(write + '\n{"name": "rm_rf", "arguments": {}}', offered) == []
    assert parse_text_tool_calls(write + "\nThen I would call " + done, offered) == []
    assert parse_text_tool_calls('{"price": "$4"}\n' + done, offered) == []


class Says(Provider):
    """A brain that plays back replies: a string is plain text, a list is tool calls. The last one repeats."""
    name = "says"
    supports_tools_well = False    # like a local model: two replies with no call end the run

    def __init__(self, *replies):
        super().__init__({"model": "says"})
        self.replies = list(replies)
        self.heard: list[str] = []

    async def chat(self, system, messages, tools):
        self.heard.append(str(messages[-1].get("content") or ""))
        r = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(r, str):
            return Reply(text=r)
        return Reply(tool_calls=[ToolCall(f"c{len(self.heard)}", n, a) for n, a in r])


def _plain_worker(tmp_path, brain, checks=None, **limits):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["limits"].update(limits)
        org = Org(cfg)
        await org.start(load=False)
        w = org.hire(kind="worker", tier="local", title="Drafter", specialty="",
                     parent_id=org.top_leaders()[0].id, by="human")
        org.runtimes[w.id]._providers["local"] = brain
        t = org.assign(by="human", assignee_id=w.id, title="Menu", instructions="Write menu.md", done_checks=checks)
        assert await wait_for(lambda: not t.open)
        await org.stop()
        return t
    return run(go())


def test_a_plain_text_answer_is_not_finished_work(tmp_path):
    brain = Says("I have written the menu to menu.md.")
    t = _plain_worker(tmp_path, brain, auto_recover=False)
    assert t.status == "failed"
    assert "answered in plain text" in t.result and "I have written the menu to menu.md." in t.result
    assert "Tool calls that worked: none" in t.result
    assert "call the finish tool" in brain.heard[1] and brain.how_to_call in brain.heard[1]


def test_a_plain_text_answer_says_what_was_done_and_gets_one_more_try(tmp_path):
    brain = Says([("write_file", {"path": "menu.md", "content": "soup"})], "Done.", "Done.",
                 [("finish", {"result": "menu.md written"})])
    t = _plain_worker(tmp_path, brain)
    assert t.status == "done" and t.result == "menu.md written" and t.recovery[0]["kind"] == "format"
    assert "write_file(menu.md)" in t.handoff_notes


def test_a_plain_text_answer_counts_when_the_done_checks_pass(tmp_path):
    brain = Says([("write_file", {"path": "menu.md", "content": "soup"})], "Done.")
    t = _plain_worker(tmp_path, brain, checks=[{"exists": "menu.md"}])
    assert t.status == "done" and t.result == "Done."


def test_a_plain_text_answer_is_sent_back_when_the_done_checks_fail(tmp_path):
    t = _plain_worker(tmp_path, Says("Done."), checks=[{"exists": "menu.md"}], auto_recover=False)
    assert t.status == "failed" and t.bounces == 2 and "menu.md" in t.result


def test_each_provider_says_how_to_make_a_call():
    assert '"name": "finish"' in oll.OllamaProvider.how_to_call
    assert "StructuredOutput" in ClaudeLoginProvider.how_to_call
    assert "tool_calls" in CodexLoginProvider.how_to_call

def test_claude_exits_before_reading_prompt(tmp_path, monkeypatch):
    from workforce import runtime
    monkeypatch.setattr(runtime, "IS_WINDOWS", True)  # exercise piped prompts on all platforms
    monkeypatch.setattr(runtime.prompts, "claude_code_prompt", lambda *a, **kw: "x" * 2_000_000)
    script = """#!/usr/bin/env python3
print('{"type":"result","subtype":"success","is_error":false,"result":"Early answer"}')
"""

    async def go():
        cfg = make_cfg(tmp_path)
        cfg["tiers"]["coder"]["provider"] = "claude_code"
        cfg["claude_code"]["bin"] = fake_program(tmp_path / "claude", script)
        org = Org(cfg)
        await org.start(load=False)
        try:
            w = org.hire(kind="worker", tier="coder", title="Engineer", specialty="",
                         parent_id=org.top_leaders()[0].id, by="human")
            t = org.assign(by="human", assignee_id=w.id, title="Test", instructions="Test.")
            assert await wait_for(lambda: t.status in ("done", "failed", "blocked")), t.result
            assert t.status == "done" and "Early answer" in t.result, t.result
        finally:
            await org.stop()
    run(go())
