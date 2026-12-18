"""Real-provider code paths, exercised offline with stand-ins for Claude API, Ollama and the Claude Code CLI."""
import json
import os
from types import SimpleNamespace

import httpx

from conftest import fake_program, make_cfg, run, wait_for

from workforce.models import FIRED
from workforce.org import Org
from workforce.providers import anthropic as anth
from workforce.providers import ollama as oll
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


def test_missing_api_key_runs_locally(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    async def go():
        org = Org(make_cfg(tmp_path, mock=False))
        await org.start(load=False)
        assert org.local_only and org.settings()["claude_key_missing"]
        assert any("No Claude API key" in f.text for f in org.feed)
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
        assert sum("No Claude API key" in f.text for f in org2.feed) == 1, "second start posted the message again"
        await org2.stop()
    run(go())


def test_claude_code_workers_may_run_shell_commands_when_shell_is_allowed(tmp_path):
    from workforce.runtime import claude_code_allowed_tools
    cfg = make_cfg(tmp_path)
    assert claude_code_allowed_tools(cfg) == ["Bash", "PowerShell"], "headless runs can't answer prompts, so allow shell up front"
    cfg["tools"]["allow_shell"] = False
    assert claude_code_allowed_tools(cfg) == []
    cfg["claude_code"]["allowed_tools"] = ["Bash(python:*)"]
    assert claude_code_allowed_tools(cfg) == ["Bash(python:*)"]
