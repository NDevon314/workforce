"""Claude brains on the Claude subscription: with no API key, the paid tiers run through a signed-in Claude Code
(`claude -p`). Exercised with a fake `claude` program; no real Claude calls."""
import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from conftest import fake_program, make_cfg, run, wait_for

from workforce.org import Org
from workforce.providers import ProviderError
from workforce.providers import anthropic as anth
from workforce.providers import claude_login
from workforce.providers.claude_login import ClaudeLoginProvider, reply_schema, route, to_blocks
from workforce.server import create_app

FAKE_BRAIN = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": os.environ.get("FAKE_SIGNED_OUT") != "1", "subscriptionType": "pro",
                      "authMethod": "claude.ai"}))
    sys.exit(0)
msg = json.loads(sys.stdin.readline())
blocks = [b["text"] for b in msg["message"]["content"]]
system = open(args[args.index("--system-prompt-file") + 1], encoding="utf-8").read()
with open(os.environ["FAKE_CLAUDE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"argv": args, "blocks": blocks, "protocol": "StructuredOutput" in system and "end_turn" in system,
                        "key": "ANTHROPIC_API_KEY" in os.environ}) + "\n")
done = blocks[-1].startswith("[Tool results]")
calls = ([{"name": "end_turn", "args": {"summary": "Fake brain done."}}] if done else
         [{"name": "update_notebook", "args": {"content": "Notes from the fake brain."}},
          {"name": "no_such_tool", "args": {}}])
print(json.dumps({"type": "system", "subtype": "init", "tools": ["StructuredOutput"]}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "{}",
                  "structured_output": {"text": "Thinking (fake).", "tool_calls": calls},
                  "usage": {"input_tokens": 3, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 50,
                            "output_tokens": 20},
                  "total_cost_usd": 0.002}))
'''


def _cfg(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(tmp_path / "calls.jsonl"))
    cfg = make_cfg(tmp_path, mock=False)
    fake = fake_program(tmp_path / "claude", FAKE_BRAIN)
    cfg["claude_code"]["bin"] = fake
    cfg["detected_agents"]["claude_code"] = fake
    return cfg


def _calls(tmp_path):
    p = tmp_path / "calls.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def test_paid_tiers_run_on_claude_login_without_key(tmp_path, monkeypatch, claude_login_on):
    async def go():
        org = Org(_cfg(tmp_path, monkeypatch))
        await org.start(load=False)
        st = org.settings()
        assert not org.local_only and st["claude_via"] == "login" and not st["claude_key_missing"]
        ceo = org.top_leaders()[0]
        assert org.runtimes[ceo.id].effective_tier() == "executive", "no local fallback when the login works"
        org.notify(ceo.id, {"kind": "system", "text": "Say hello to the team."})
        assert await wait_for(lambda: ceo.last_turn_summary == "Fake brain done.")
        assert "Notes from the fake brain." in (ceo.notebook or "")
        calls = _calls(tmp_path)
        argv = calls[0]["argv"]
        assert "-p" in argv and argv[argv.index("--tools") + 1] == "" and "--safe-mode" in argv
        assert "--no-session-persistence" in argv and argv[argv.index("--input-format") + 1] == "stream-json"
        assert argv[argv.index("--model") + 1] == "claude-opus-5-5" and argv[argv.index("--fallback-model") + 1] == "sonnet"
        schema = json.loads(argv[argv.index("--json-schema") + 1])
        assert "end_turn" in schema["properties"]["tool_calls"]["items"]["properties"]["name"]["enum"]
        assert all(c["protocol"] and not c["key"] for c in calls)
        follow = next(c for c in calls if c["blocks"][-1].startswith("[Tool results]"))
        assert len(follow["blocks"]) == 3 and "update_notebook" in follow["blocks"][1]
        # usage and cost from Claude Code's result count like API usage, against the shared daily budget
        assert ceo.tokens_in > 0 and ceo.tokens_in % 153 == 0 and ceo.tokens_out % 20 == 0
        assert org.claude_usage["tokens"] == 173 * len(_calls(tmp_path))
        assert org.claude_usage["cost_usd"] == pytest.approx(0.002 * len(_calls(tmp_path)))
        org.set_claude_budget(1)
        org.notify(ceo.id, {"kind": "system", "text": "One more turn."})
        assert await wait_for(lambda: org.local_only)
        assert any("Daily Claude budget" in f.text for f in org.feed)
        await org.stop()
    run(go())


def test_forced_local_mode_lifts_once_claude_login_works(tmp_path, monkeypatch, claude_login_on):
    async def go():
        monkeypatch.setenv("FAKE_SIGNED_OUT", "1")
        org = Org(_cfg(tmp_path, monkeypatch))
        await org.start(load=False)
        assert org.local_only and org.settings()["claude_via"] is None and org.settings()["claude_key_missing"]
        assert any("no signed-in Claude Code" in f.text for f in org.feed)
        await org.stop()
        # a company saved before local-mode reasons were kept: the reason is read back from the feed
        state = org.meta / "state.json"
        data = json.loads(state.read_text(encoding="utf-8"))
        data["settings"].pop("local_reason", None)
        state.write_text(json.dumps(data), encoding="utf-8")

        monkeypatch.delenv("FAKE_SIGNED_OUT")
        claude_login._status_cache.clear()
        org2 = Org(_cfg(tmp_path, monkeypatch))
        await org2.start()
        assert not org2.local_only and org2.settings()["claude_via"] == "login"
        assert any(f.text.startswith("AUTO mode (Claude is available through your Claude subscription") for f in org2.feed)
        org2.set_brain_mode("local", "Set by the boss")
        await org2.stop()

        org3 = Org(_cfg(tmp_path, monkeypatch))
        await org3.start()
        assert org3.local_only, "local mode the boss chose stays on"
        await org3.stop()
    run(go())


def test_api_key_still_wins_and_neither_means_local(tmp_path, monkeypatch, claude_login_on):
    cfg = _cfg(tmp_path, monkeypatch)
    anth.configure(cfg)
    assert route(cfg) == "login"
    prov = anth.AnthropicProvider(cfg["tiers"]["manager"], cfg)
    assert asyncio.run(prov.via()) == "login"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "x" * 30)   # fake, never sent anywhere
    assert route(cfg) == "api" and asyncio.run(prov.via()) == "api"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("FAKE_SIGNED_OUT", "1")
    claude_login._status_cache.clear()
    assert route(cfg) is None
    cfg["claude_code"]["brains_use_login"] = False
    monkeypatch.delenv("FAKE_SIGNED_OUT")
    claude_login._status_cache.clear()
    assert route(cfg) is None, "the switch turns the subscription brains off"


def test_setup_status_reports_the_login(tmp_path, monkeypatch, claude_login_on):
    cfg = _cfg(tmp_path, monkeypatch)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    with TestClient(create_app(cfg)) as c:
        s = c.get("/api/setup/status").json()
        assert s["claude_code_logged_in"] is True and s["claude_via"] == "login" and s["claude_plan"] == "pro"
        assert s["local_only"] is False


def test_reply_parsing_and_errors():
    p = ClaudeLoginProvider({"model": "haiku"}, {"claude_code": {}})
    tools = [{"name": "finish", "description": "", "input_schema": {"type": "object"}}]
    usage = {"input_tokens": 1, "cache_read_input_tokens": 2, "cache_creation_input_tokens": 3, "output_tokens": 4}
    ok = {"type": "result", "subtype": "success", "usage": usage, "total_cost_usd": 0.5,
          "structured_output": {"text": "hi", "tool_calls": [{"name": "finish", "args": {"result": "x"}},
                                                             {"name": "rm_rf", "args": {}}]}}
    r = p._parse("noise\n" + json.dumps(ok), "", 0, tools)
    assert r.text == "hi" and [c.name for c in r.tool_calls] == ["finish"] and r.tool_calls[0].args == {"result": "x"}
    assert (r.tokens_in, r.tokens_out, r.cost_usd) == (6, 4, 0.5)
    # no structured output: tool calls written as JSON in the text still work
    plain = {"type": "result", "subtype": "success", "result": '```json\n{"name": "finish", "arguments": {"result": "y"}}\n```'}
    assert [c.args for c in p._parse(json.dumps(plain), "", 0, tools).tool_calls] == [{"result": "y"}]
    with pytest.raises(ProviderError, match="not on your plan"):
        p._parse(json.dumps({"type": "result", "subtype": "error_during_execution", "is_error": True,
                             "result": "Opus is not on your plan"}), "", 1, tools)
    with pytest.raises(ProviderError, match="without a result"):
        p._parse("", "boom", 2, tools)
    assert reply_schema(["finish"])["properties"]["tool_calls"]["items"]["properties"]["name"]["enum"] == ["finish"]
    blocks = to_blocks([{"role": "user", "content": "go"},
                        {"role": "assistant", "text": "ok", "tool_calls": [{"id": "1", "name": "finish", "args": {"a": 1}}]},
                        {"role": "tool", "results": [{"id": "1", "name": "finish", "content": "bad", "is_error": True}]}])
    assert [b["text"].split("\n")[0] for b in blocks] == ["[Message]", "[Your earlier reply]", "[Tool results]"]
    assert '- finish {"a": 1}' in blocks[1]["text"] and "### finish (ERROR)" in blocks[2]["text"]
