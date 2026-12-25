"""Claude brains on the Claude subscription: with no API key, the paid tiers run through a signed-in Claude Code
(`claude -p`). Exercised with a fake `claude` program; no real Claude calls."""
import asyncio
import json
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from conftest import fake_program, make_cfg, run, wait_for

from workforce import gpt_backup, recovery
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
                        "key": "ANTHROPIC_API_KEY" in os.environ,
                        "env": {k: v for k, v in os.environ.items() if k.startswith(("ENABLE_CLAUDEAI", "CLAUDE_C"))}}) + "\n")
done = blocks[-1].startswith("[Tool results]")
calls = ([{"name": "end_turn", "args": {"summary": "Fake brain done."}}] if done else
         [{"name": "update_notebook", "args": {"content": "Notes from the fake brain."}},
          {"name": "no_such_tool", "args": {}}])
print(json.dumps({"type": "system", "subtype": "init", "tools": ["StructuredOutput"]}))
import time
now = int(time.time())
print(json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "rateLimitType": "five_hour",
      "unifiedWindows": {"five_hour": {"utilization": float(os.environ.get("FAKE_5H", "0.31")), "resetsAt": now + 3600,
                                       "status": "allowed"},
                         "seven_day": {"utilization": 0.04, "resetsAt": now + 86400, "status": "allowed"}}}}))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "{}",
                  "structured_output": {"text": "Thinking (fake).", "tool_calls": calls},
                  "usage": {"input_tokens": 3, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 50,
                            "output_tokens": 20},
                  "total_cost_usd": 0.002}))
'''


def _cfg(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    for name in [k for k in os.environ if k.startswith(("ENABLE_CLAUDEAI", "CLAUDE_C"))]:
        monkeypatch.delenv(name)                 # whatever the session running the tests has set
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "my-claude"))     # invented: where the sign-in is kept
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
        # none of the owner's own Claude Code setup: no CLAUDE.md, memory, skills, plugins, MCP servers or hooks
        assert {"--safe-mode", "--strict-mcp-config", "--disable-slash-commands"} <= set(argv) and "--bare" not in argv
        assert calls[0]["env"] == {"ENABLE_CLAUDEAI_MCP_SERVERS": "false", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                                   "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1", "CLAUDE_CONFIG_DIR": str(tmp_path / "my-claude")}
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
        # the plan's own limits, from Claude Code's rate_limit_event, with Workforce's share of the window
        plan = org.settings()["claude_plan"]
        five, week = plan["windows"]["five_hour"], plan["windows"]["seven_day"]
        assert five["pct"] == 31.0 and week["pct"] == 4.0 and five["resets_at"] > plan["seen_at"]
        assert five["workforce_tokens"] == week["workforce_tokens"] == 173 * len(_calls(tmp_path))
        org.set_claude_budget(1)
        org.notify(ceo.id, {"kind": "system", "text": "One more turn."})
        assert await wait_for(lambda: org.local_only)
        assert any("Daily Claude budget" in f.text for f in org.feed)
        await org.stop()
    run(go())


def test_lean_switches_off_the_owners_setup_and_leaves_the_sign_in_alone(tmp_path, monkeypatch):
    for name in claude_login.LEAN_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "my-claude"))     # invented: where the sign-in is kept
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "z" * 30)            # fake
    env = claude_login.subscription_env({})
    assert "ANTHROPIC_API_KEY" not in env and not set(claude_login.LEAN_ENV) & set(env), "the sign-in check is as it was"
    cmd, lean_env = claude_login.lean(["claude", "-p", "--safe-mode", "--model", "sonnet"], env)
    assert cmd == ["claude", "-p", "--safe-mode", "--model", "sonnet", "--strict-mcp-config", "--disable-slash-commands"]
    assert {k: lean_env[k] for k in env} == env, "nothing is taken out of the environment or changed"
    assert {k: v for k, v in lean_env.items() if k not in env} == {
        "ENABLE_CLAUDEAI_MCP_SERVERS": "false", "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}
    # never the switches that would lose the sign-in: --bare doesn't read it, another config folder doesn't have it
    assert "--bare" not in cmd and not {"CLAUDE_CONFIG_DIR", "CLAUDE_CODE_SIMPLE"} & set(claude_login.LEAN_ENV)


def test_forced_local_mode_lifts_once_claude_login_works(tmp_path, monkeypatch, claude_login_on):
    async def go():
        monkeypatch.setenv("FAKE_SIGNED_OUT", "1")
        org = Org(_cfg(tmp_path, monkeypatch))
        await org.start(load=False)
        assert org.local_only and org.settings()["claude_via"] is None and org.settings()["claude_key_missing"]
        assert any("everyone runs on free models" in f.text for f in org.feed)
        await org.stop()
        # a company saved before local-mode reasons were kept: the reason is read back from the feed
        state = org.meta / "state.json"
        data = json.loads(state.read_text(encoding="utf-8"))
        data["settings"].pop("local_reason", None)
        said = next(f for f in data["feed"] if "everyone runs on free models" in f["text"])
        said["text"] = "LOCAL mode (no Claude API key found in ANTHROPIC_API_KEY): paid Claude tiers now run on their local fallbacks."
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
        st = c.post("/api/settings", json={"claude_plan_local_pct": 85}).json()
        assert st["claude_plan_local_pct"] == 85 and "windows" in st["claude_plan"]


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
    # ...also one bare call, or several one after another; other JSON stays as the reply's text
    bare = '{"name": "finish", "args": {"result": "y"}}'
    for said, n in ((bare, 1), (bare + "\n" + bare, 2)):
        assert len(p._parse(json.dumps({**plain, "result": said}), "", 0, tools).tool_calls) == n
    row = '{"price": "$4"}'
    assert p._parse(json.dumps({**plain, "result": row}), "", 0, tools).text == row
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


def test_plan_limit_switches_to_local_and_survives_restart(tmp_path, monkeypatch, claude_login_on):
    async def go():
        monkeypatch.setenv("FAKE_5H", "0.92")
        org = Org(_cfg(tmp_path, monkeypatch))
        await org.start(load=False)
        org.set_plan_local_pct(90)
        ceo = org.top_leaders()[0]
        org.notify(ceo.id, {"kind": "system", "text": "Go."})
        assert await wait_for(lambda: org.local_only)
        assert org.local_reason.startswith("Claude plan's 5-hour use reached 92%")
        assert org.settings()["claude_plan_local_pct"] == 90
        await org.stop()
        org2 = Org(_cfg(tmp_path, monkeypatch))   # a fresh ledger: the reading and the setting come back from disk
        await org2.start()
        st = org2.settings()
        assert st["claude_plan"]["windows"]["five_hour"]["pct"] == 92.0 and st["claude_plan_local_pct"] == 90
        assert st["claude_plan"]["windows"]["five_hour"]["workforce_tokens"] > 0
        assert org2.local_only, "the plan limit's local mode is not lifted by the login check"
        await org2.stop()
    run(go())


def test_plan_ledger_windows():
    from workforce.org import ClaudeLedger
    led = ClaudeLedger()
    t0 = 1_800_000_000
    assert led.plan_view(t0)["windows"]["five_hour"] == {"pct": None, "resets_at": None, "status": "", "workforce_tokens": 0}
    led.log_sub(100, now=t0 - 6 * 3600)   # before this 5-hour window
    led.log_sub(50, now=t0 - 60)
    led.log_sub(25, now=t0 - 30)          # same minute: merged
    assert len(led.sub_log) == 2
    assert not led.note_plan({}, now=t0)
    assert led.note_plan({"status": "allowed", "rateLimitType": "five_hour", "utilization": 0.5, "resetsAt": t0 + 3600},
                         now=t0)          # older single-window form
    v = led.plan_view(t0)["windows"]
    assert v["five_hour"]["pct"] == 50.0 and v["five_hour"]["workforce_tokens"] == 75
    assert v["seven_day"]["pct"] is None and v["seven_day"]["workforce_tokens"] == 175
    later = led.plan_view(t0 + 7200)["windows"]["five_hour"]   # that window has reset: no stale %
    assert later["pct"] is None and later["workforce_tokens"] == 0
    other = ClaudeLedger()
    other.merge_saved_plan(led.plan, [[t0 - 60, 10]])
    assert other.plan == led.plan and other.sub_log  # old entries are dropped on load


def test_a_fable_tier_steps_down_to_opus_first(tmp_path):
    def argv(model, fb="sonnet"):
        cfg = make_cfg(tmp_path)
        cfg["claude_code"]["brain_fallback_model"] = fb
        return ClaudeLoginProvider({"model": model}, cfg)._cmd("claude", "p.md", [])
    a = argv("claude-fable-5-2")
    assert a[a.index("--model") + 1] == "claude-fable-5-2" and a[a.index("--fallback-model") + 1] == "opus,sonnet"
    a = argv("claude-opus-5-5")
    assert a[a.index("--fallback-model") + 1] == "sonnet"
    a = argv("claude-fable-5-2", "opus")
    assert a[a.index("--fallback-model") + 1] == "opus"
    assert "--fallback-model" not in argv("claude-fable-5-2", "")


def test_fable_is_the_strongest_claude_and_has_a_limit_of_its_own(tmp_path):
    cfg = make_cfg(tmp_path)
    opus = recovery.strength(cfg, "executive")
    cfg["tiers"]["executive"]["model"] = "claude-fable-5-2"
    assert recovery.strength(cfg, "executive") > opus > recovery.strength(cfg, "manager")
    e = claude_login._failed("Out for now", {"status": "rejected", "resetsAt": 5, "rateLimitType": "seven_day_overage_included"})
    assert e.limit == "claude" and e.limit_model == "fable"
    assert gpt_backup.model_of(SimpleNamespace(cfg=cfg), "executive") == "fable"
