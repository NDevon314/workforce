"""GPT brains on the ChatGPT plan: the gpt_* tiers run through a signed-in Codex (`codex exec`). Exercised with a fake
`codex` program; no real Codex, no real sign-in."""
import asyncio
import json
import re
import time
from datetime import datetime

import pytest

from conftest import fake_program, make_cfg, run, wait_for

from workforce import config, evals, prompts, recommend, recovery, research
from workforce.config import load_config
from workforce.org import Org, OrgError
from workforce.prompts import tier_table
from workforce.providers import ProviderError, codex_login, make_provider
from workforce.providers.codex_login import GPTLimit, reset_time, start_turn

FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, sys, time
args = sys.argv[1:]
log = os.environ["FAKE_CODEX_LOG"]
keys = [k for k in ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN") if k in os.environ]
if args == ["login", "status"]:
    who = os.environ.get("FAKE_CODEX_LOGIN", "ChatGPT")
    print("Logged in using " + who if who else "Not logged in", file=sys.stderr)
    sys.exit(0 if who else 1)
def val(flag): return args[args.index(flag) + 1] if flag in args else None
conf = dict(a.split("=", 1) for f, a in zip(args, args[1:]) if f == "-c")
prompt = sys.stdin.buffer.read().decode("utf-8")
system = open(conf["model_instructions_file"], encoding="utf-8").read()
schema = json.load(open(val("--output-schema"), encoding="utf-8")) if "--output-schema" in args else None
row = {"argv": args, "conf": conf, "prompt": prompt, "system": system, "schema": schema, "keys": keys,
       "cwd": sorted(os.listdir(".")), "t0": time.time(), "model": val("-m"), "pid": os.getpid(),
       "home": os.environ.get("CODEX_HOME")}
def emit(**e): print(json.dumps(e), flush=True)
mode = os.environ.get("FAKE_CODEX_MODE", "")
def done():
    row["t1"] = time.time()
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
if mode.startswith("slow"):
    time.sleep(0.4)
emit(type="thread.started", thread_id="t1")
emit(type="turn.started")
row["started"] = time.time()
fail = {"limit": "You\u2019ve hit your usage limit. Upgrade to Pro, or try again in 2 hours 5 minutes.",
        "out": "401 Unauthorized: please log in again", "boom": "stream disconnected"}.get(mode)
if mode == "nomodel" and row["model"]:
    fail = f"The '{row['model']}' model is not supported when using Codex with a ChatGPT account."
if fail:
    done(); emit(type="error", message=fail); emit(type="turn.failed", error={"message": fail}); sys.exit(1)
if mode == "hang":
    done(); time.sleep(60)
before = len(open(log, encoding="utf-8").readlines()) if os.path.exists(log) else 0
if not schema:
    text = "Plain answer."
elif mode == "thenboom" and before:
    done(); emit(type="turn.failed", error={"message": "stream disconnected"}); sys.exit(1)
elif mode == "thenboom" or mode.startswith("notools") and before < int(mode[7:]):
    text = json.dumps({"text": "I can\u2019t run this: the tools are not available in this session.", "tool_calls": [
        {"name": "finish", "args": json.dumps({"summary": "Nothing done.", "success": False})}]})
elif "[Tool results]" in prompt:
    text = json.dumps({"text": "", "tool_calls": [{"name": "end_turn", "args": json.dumps({"summary": "GPT done."})}]})
else:
    text = json.dumps({"text": "Thinking (fake GPT).", "tool_calls": [
        {"name": "update_notebook", "args": json.dumps({"content": "Notes from GPT \u2713"})}, {"name": "no_such_tool", "args": "{}"}]})
emit(type="error", message="Reconnecting... 1/5")
emit(type="item.completed", item={"id": "i0", "type": "command_execution", "command": "dir", "status": "completed"})
emit(type="item.completed", item={"id": "i1", "type": "agent_message", "text": "Working on it."})
emit(type="item.completed", item={"id": "i2", "type": "agent_message", "text": text})
done()
emit(type="turn.completed", usage={"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 20, "reasoning_output_tokens": 5})
'''
TOOLS = [{"name": "finish", "description": "", "input_schema": {"type": "object"}}]


def _cfg(tmp_path, monkeypatch, sign_in="ChatGPT"):
    monkeypatch.setenv("FAKE_CODEX_LOG", str(tmp_path / "codex.jsonl"))
    monkeypatch.setenv("FAKE_CODEX_LOGIN", sign_in)
    cfg = make_cfg(tmp_path, mock=False)
    cfg["codex"]["bin"] = fake_program(tmp_path / "codex", FAKE_CODEX)
    codex_login._status_cache.clear()
    config.detect_agents(cfg)
    codex_login.login_status(cfg, fresh=True)      # done in the background in the app
    config.offer_gpt(cfg)
    return cfg


def _calls(tmp_path):
    p = tmp_path / "codex.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def _chat(cfg, tier="gpt_senior", tools=TOOLS):
    return make_provider(cfg["tiers"][tier], cfg).chat("You are Sam.", [{"role": "user", "content": "go"}], tools)


# ------------------------------------------------------------------ the brain
def test_a_gpt_leader_takes_a_turn_and_claude_is_not_charged(tmp_path, monkeypatch, codex_login_on):
    async def go():
        cfg = _cfg(tmp_path, monkeypatch)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "x" * 40)      # fake; must never reach Codex
        monkeypatch.setenv("CODEX_API_KEY", "sk-" + "y" * 40)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "z" * 30)   # fake: keeps the org out of forced local mode
        cfg["comms"]["enabled"] = False
        cfg["hiring"]["top_tier"] = "gpt_lead"
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        org.set_budget(ceo.id, 1_000_000)
        org.notify(ceo.id, {"kind": "system", "text": "Say hello to the team."})
        assert await wait_for(lambda: ceo.last_turn_summary == "GPT done."), [e.text for e in ceo.log]
        assert "Notes from GPT \u2713" in (ceo.notebook or "")
        first = _calls(tmp_path)[0]
        argv, conf = first["argv"], first["conf"]
        assert argv[0] == "exec" and argv[-1] == "-" and argv[argv.index("--sandbox") + 1] == "read-only"
        assert {"--json", "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check"} <= set(argv)
        assert conf["features.shell_tool"] == "false" and conf["web_search"] == "disabled" and conf["agents.enabled"] == "false"
        # Codex's note that its own folder is read-only made GPT refuse to use Workforce's tools.
        assert conf["include_permissions_instructions"] == conf["include_environment_context"] == "false"
        assert conf["approval_policy"] == "never" and "forced_login_method" not in conf
        assert first["cwd"] == [] and first["keys"] == [] and first["model"] == "gpt-6.1-terra"
        assert "end_turn" in first["system"] and "Say hello to the team." in first["prompt"]
        call = first["schema"]["properties"]["tool_calls"]["items"]
        assert call["properties"]["args"] == {"type": "string"} and "end_turn" in call["properties"]["name"]["enum"]
        n = len(_calls(tmp_path))
        assert org.settings()["gpt_usage"]["cached_input_tokens"] == 80 * n
        assert ceo.tokens_in + ceo.tokens_out == 120 * n == org.settings()["gpt_usage"]["tokens"]
        assert org.claude_usage["tokens"] == 0 and org.ledger.sub_log == []    # not Claude's budget, not its plan meter
        from workforce import budgets
        assert budgets.Budget(org, ceo).state["tokens"] == 120 * n              # but the team's budget counts it
        # local mode: the same person runs on a local brain, and the provider itself refuses
        org.set_brain_mode("local")
        assert org.effective_for("gpt_lead") == "local_lead"
        with pytest.raises(ProviderError, match="Local mode"):
            await org.runtimes[ceo.id].provider_for("gpt_lead").chat("s", [{"role": "user", "content": "x"}], [])
        assert len(_calls(tmp_path)) == n
        await org.stop()
    run(go())


def test_gpt_staff_get_workforces_instructions_not_the_owners_own(tmp_path, monkeypatch, codex_login_on):
    """Codex gives every session its owner's own skills, settings and personal AGENTS.md. None of it is for staff."""
    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "my-codex"))       # invented: where a sign-in would be kept
    asyncio.run(_chat(cfg))
    first = _calls(tmp_path)[0]
    argv, conf = first["argv"], first["conf"]
    # the owner's settings (their MCP servers, plugins and hooks) and command rules aren't loaded
    assert {"--ignore-user-config", "--ignore-rules"} <= set(argv)
    assert conf["features.plugins"] == conf["features.apps"] == conf["features.hooks"] == "false"
    # their skills aren't listed, nor the ones that come with Codex, and no AGENTS.md is read from the folder
    assert conf["skills.include_instructions"] == conf["skills.bundled.enabled"] == "false"
    assert conf["project_doc_max_bytes"] == "0"
    # Codex can't leave out the personal AGENTS.md, so GPT is told it isn't for it: whole, as a developer instruction
    note = codex_login.NOT_YOURS
    assert conf["developer_instructions"] == note and "AGENTS.md" in note and "Do not follow it" in note
    assert re.fullmatch(r"[A-Za-z0-9 ,.]+", note), "plain words only: quotes and symbols don't survive a .cmd launcher"
    assert "Ignore any AGENTS.md instructions above" in first["prompt"]     # and once more, last in the conversation
    # the sign-in is where it was: same Codex home, nothing copied, keys still hidden
    assert first["home"] == str(tmp_path / "my-codex") and first["keys"] == []
    assert all(not a.startswith(("CODEX_HOME", "cli_auth", "forced_login")) for a in conf)
    # every `codex exec` shares these, and codex.extra_args can't take them back
    shared = codex_login.base_args(cfg, {}, "read-only", "x")
    assert " ".join(codex_login.OWN_OFF) in " ".join(shared) and {"--ignore-user-config", "--ignore-rules"} <= set(shared)
    for bad in (["-c", "developer_instructions=x"], ["-c", "skills.include_instructions=true"]):
        cfg["codex"]["extra_args"] = bad
        with pytest.raises(ProviderError, match="isn't allowed"):
            asyncio.run(_chat(cfg))


def test_gpt_is_asked_again_when_it_says_it_has_no_tools(tmp_path, monkeypatch, codex_login_on):
    async def go():
        cfg = _cfg(tmp_path, monkeypatch)
        tools = [*TOOLS, {"name": "update_notebook", "description": "", "input_schema": {"type": "object"}}]
        monkeypatch.setenv("FAKE_CODEX_MODE", "notools2")
        reply = await _chat(cfg, tools=tools)
        calls = _calls(tmp_path)
        assert len(calls) == 3 and [c.name for c in reply.tool_calls] == ["update_notebook"]
        assert reply.cached_input_tokens == 240
        assert (reply.tokens_in, reply.tokens_out) == (100, 260), "every try counts, and the context isn't three times as full"
        assert calls[0]["schema"]["properties"]["tool_calls"]["minItems"] == 1
        prompt = calls[0]["prompt"]
        example = next(line for line in prompt.splitlines() if line.startswith("Example format for an action"))
        request = json.loads(example[example.index("{"):])
        assert json.loads(request["tool_calls"][0]["args"]) == {}
        assert "external executor" in prompt and "ALL_TOOLS" not in prompt
        monkeypatch.setenv("FAKE_CODEX_MODE", "notools99")       # it never comes round: its answer stands
        reply = await _chat(cfg, tools=tools)
        assert len(_calls(tmp_path)) == 6 and [c.name for c in reply.tool_calls] == ["finish"]
        (tmp_path / "codex.jsonl").write_text("", encoding="utf-8")
        monkeypatch.setenv("FAKE_CODEX_MODE", "thenboom")        # asking again fails: the first answer isn't lost
        reply = await _chat(cfg, tools=tools)
        assert len(_calls(tmp_path)) == 2 and [c.name for c in reply.tool_calls] == ["finish"]
        (tmp_path / "codex.jsonl").write_text("{}\n" * 6, encoding="utf-8")
        monkeypatch.setenv("FAKE_CODEX_MODE", "notools99")
        # Right after a tool's own error, it may be true.
        said = [{"role": "user", "content": "go"}, {"role": "assistant", "text": "The session tools are unavailable here.", "tool_calls": []},
                {"role": "tool", "results": [{"name": "update_notebook", "content": "down", "is_error": True}]}]
        await make_provider(cfg["tiers"]["gpt_senior"], cfg).chat("You are Sam.", said, tools)
        assert len(_calls(tmp_path)) == 7 and "unavailable here" not in _calls(tmp_path)[-1]["prompt"]
        await _chat(cfg, tools=[tools[1]])                       # a chat with nothing to finish may be words alone
        assert "minItems" not in _calls(tmp_path)[-1]["schema"]["properties"]["tool_calls"]
    run(go())


def test_what_counts_as_saying_there_are_no_tools():
    no = codex_login.says_no_tools
    assert no("I can\u2019t perform this: this interface does not expose the Workforce tools.")
    assert no("The available tools do not include file editing.") and no("Workforce tools aren\u2019t available in this session.")
    assert no("This session exposes no workspace read/edit/finish tools.") and no("All Workforce tools are missing from this session.")
    assert no("I\u2019m unable to access the workspace tools from this session, so I can\u2019t edit the guide.")
    # What GPT staff wrote on real failed tasks: file names with dots, and our own word "executor".
    assert no("I can\u2019t start until the required workspace research and discovery tools are available to the executor.")
    assert no("Blocked: the Workforce catalog tools needed to read design/notes.md, write research/visit.md, and report progress were not available.")
    assert no("The required Workforce catalog actions for research and file writing are not available in this executor.")
    assert no("Blocked: the executor does not expose the required workspace/research tools, so research/visit.md was not created.")
    for fine in ("The required tools list in shop.md is done. The oak planter is not available in blue.",
                 "All tools are available in this executor.", "I verified the catalog actions are available to the executor.",
                 "The tools are available in the executor, but the vendor declined access.",
                 "The required tools in shop.md are missing prices.", "The required tools in shop.md are missing inventory counts.",
                 "I checked before launch that the tools are available.", "The sale waits until the tools are available in blue.",
                 "The workspace guide lists every tool; none are missing instructions."):
        assert not no(fine), fine
    for real in ("Added the price calculator tool to the site. Customers who can't see a price now get a quote form.",
                 "Rewrote the booking interface; the old page is not available any more.",
                 "Compared 6 email tools. Two do not include a free plan. Report in docs/email-tools.md.",
                 "Finished the guide. I was unable to check the live site because the browser tool needs the owner's sign-in."):
        assert not no(real), real
    assert no("Blocked: this interface provides no workspace editing or shell tool. No files were changed.") and no("This session has no editing tools.")
    assert not no("The interface of the game provides no undo button.") and not no("This environment has no wind, so the tool fell.")
    assert not no("Wrote the guide with the free tools we agreed on.") and not no("") and not no("I can't find a better name.")


def test_retry_names_only_the_last_successful_offered_action(tmp_path, monkeypatch, codex_login_on):
    async def go():
        cfg = _cfg(tmp_path, monkeypatch)
        tools = [*TOOLS, {"name": "update_notebook", "description": "", "input_schema": {"type": "object"}}]
        monkeypatch.setenv("FAKE_CODEX_MODE", "notools1")
        results = [{"name": "update_notebook", "content": "private output", "is_error": False},
                   {"name": "retired", "content": "unknown"}]
        messages = [{"role": "user", "content": "go"}, {"role": "tool", "results": results}]
        await make_provider(cfg["tiers"]["gpt_senior"], cfg).chat("You are Sam.", messages, tools)
        first, retry = _calls(tmp_path)
        hint = codex_login.retry_reminder(messages, tools)
        assert "update_notebook" in hint and "private output" not in hint and "retired" not in hint
        assert first["prompt"].endswith(codex_login.REMINDER)
        assert retry["prompt"] == first["prompt"].removesuffix(codex_login.REMINDER) + hint
        results[0]["is_error"] = True
        assert codex_login.retry_reminder(messages, tools) == codex_login.REMINDER
        assert codex_login.retry_reminder([], tools) == codex_login.REMINDER
    run(go())


def test_ordinary_turn_summaries_do_not_spend_another_model_call():
    from workforce.providers.base import Reply, ToolCall

    def retry(summary):
        end = ToolCall("1", "end_turn", {"summary": summary})
        return codex_login.gave_up(Reply(text="", tool_calls=[end]), [], [{"name": "end_turn"}])

    for ordinary in ("I reviewed the photo editor. This interface has no crop tool.",
                     "This session offers no training on power tools.", "This environment has no tool shed.",
                     "This turn has no tool cooldown.", "This interface exposes no drawing tools."):
        assert not retry(ordinary), ordinary
    for blocked in ("This interface provides no workspace editing or shell tool.",
                    "This session exposes no workspace read/edit/finish tools.",
                    "This environment has no tools available.", "This session has no editing tools."):
        assert retry(blocked), blocked


def test_a_failed_task_that_blames_missing_tools_is_asked_again():
    from workforce.providers.base import Reply, ToolCall

    def retry(result, success=False, error=False):
        end = ToolCall("1", "finish", {"result": result, "success": success})
        before = [{"role": "tool", "results": [{"name": "web_search", "content": "3 pages", "is_error": error}]}]
        return codex_login.gave_up(Reply(text="", tool_calls=[end]), before, [{"name": "finish"}, {"name": "web_search"}])

    said = ("Blocked by unavailable workspace-capable tools in this interface. research/bells.md was not created.",
            "Could not verify research/bells.md: workspace write/read actions returned no tool results.",
            "Could not complete: no Workforce search, fetch, file, progress, or finish tools were exposed for this dispatch.",
            "Blocked: this dispatch exposes no usable web research or file-editing tools. I could not read the terms.",
            "This turn exposes no Workforce research or file tools, so I can\u2019t continue.",
            "The dispatch has no usable research or file tools exposed, so I cannot assess the remaining sites.")
    for s in said:                                       # all from real tasks that had their tools
        assert retry(s), s
        assert not retry(s, success=True) and not retry(s, error=True), "done, or the tool really failed"
    for fine in ("The shop needs a sign-in, so no price list could be read.", "No bell in the catalog fits. All tools worked.",
                 "The test run failed: two of five checks are red.", "The supplier sells no tools.",
                 "The search returned 3 pages, and none gives a price.",
                 "All tools worked this turn but no supplier met the requirements.", "The search tools returned no results for that name.",
                 "The search calls returned no results for that name.", "This run found no supplier that sells tools.",
                 "The current catalog lists tools, but no bells.", "I used the tools in this session and did not find a price.",
                 "In this run the tools found no price, and the shop is not available in winter."):
        assert not retry(fine), fine


def test_garbled_arguments_say_what_is_wrong(tmp_path, monkeypatch):
    args, good = codex_login._args, {"path": "a.md", "new_text": "one\ntwo"}
    raw = json.dumps(good)
    assert args(raw) == args(raw + "}") == args(raw[:-1]) == args(f"  {raw}\n") == good and args("") == {}
    for bad in ('{"path":"a.md","new_text":"the "best" car"}', raw + ' and {"path":"b.md"}', raw[:-3], raw + "]]}", "[1", "[1]", "true", "null", "nonsense"):
        assert set(args(bad)) == {"invalid_json", "problem"}, bad
    key = "sk-ant-" + "a1B2" * 20
    for start in (560, 480):                  # a key where the snippet starts, and where the kept start ends
        got = args(json.dumps({"path": "a.md", "new_text": "x" * start + " " + key})[:-1] + " unexpected}")
        assert set(got) == {"invalid_json", "problem"} and "a1B2" not in str(got) and "sk-ant" not in str(got)
    with monkeypatch.context() as m:
        m.setattr("workforce.secrets.secret_values", lambda: ["12345678901234567890ExampleOnlySyntheticValue"])
        got = args('{"path": 12345678901234567890ExampleOnlySyntheticValue}')
        assert set(got) == {"invalid_json", "problem"} and "123456" not in str(got)
    assert 'after: {"path":"a.md","new_text":"the "' in args('{"path":"a.md","new_text":"the "best" car"}')["problem"]

    async def go():
        from workforce.providers.base import ToolCall
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        w = org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=org.top_leaders()[0].id, by="human")
        r = await org.runtimes[w.id].exec_tool(ToolCall("1", "write_file", args('{"path":"a.md","content":"the "best" car"}')))
        assert r["is_error"] and "Nothing was run" in r["content"] and "The tool works" in r["content"] and 'after: {"path"' in r["content"]
        assert not (org.root / "a.md").exists()
        await org.stop()
    run(go())


def test_a_success_after_a_tool_worked_is_never_asked_again():
    from workforce.providers.base import Reply, ToolCall
    tools = [{"name": "finish"}, {"name": "read_file"}]
    worked = [{"role": "tool", "results": [{"name": "read_file", "content": "ok"}]}]
    said = "Listed the email tools; three tools are not available in Canada. The session tools are not available either."

    def reply(**args):
        return Reply(text="", tool_calls=[ToolCall("1", "finish", {"summary": said, **args})])
    assert not codex_login.gave_up(reply(), worked, tools) and not codex_login.gave_up(reply(success=True), worked, tools)
    note = ToolCall("2", "report_progress", {"note": said})
    both = Reply(text="", tool_calls=[note, *reply(success=False).tool_calls])
    assert codex_login.gave_up(both, worked, tools) and not codex_login.gave_up(Reply(text=said, tool_calls=[note]), worked, tools)
    assert codex_login.gave_up(reply(success=False), worked, tools) and codex_login.gave_up(reply(), [], tools)
    real = "Blocked: the executor does not expose the required workspace/research tools, so research/visit.md was not created."
    for name, args in (("finish", {"success": False, "result": real}), ("end_turn", {"summary": real})):
        gone = Reply(text="", tool_calls=[ToolCall("3", name, args)])
        assert codex_login.gave_up(gone, worked, [{"name": name}, {"name": "read_file"}]), name
    failed = "The required tools in shop.md are missing prices, so the page isn't done."
    assert not codex_login.gave_up(Reply(text="", tool_calls=[ToolCall("4", "finish", {"success": False, "result": failed})]), worked, tools)
    def ends(text):
        return Reply(text="", tool_calls=[ToolCall("5", "finish", {"success": False, "result": text})])
    for text in ("Unable to confirm the requested edits because no tool results were returned for the latest actions. Please retry.",
                 "The tool results were not returned, so I can't confirm the edit.", "No tool outputs have been received yet.",
                 "Edits were requested, but no executor results confirmed they succeeded and the files could not be verified."):
        assert codex_login.gave_up(ends(text), worked, tools), text
        assert not codex_login.gave_up(ends(text), [], tools), "nothing has run yet, so it's right"
    for text in ("The search returned no results.", "No results were available on that site.", "The test results were not available.",
                 "The tool ran, but the results are not good enough to use."):
        assert not codex_login.gave_up(ends(text), worked, tools), text


def test_limit_is_noted_with_its_reset_and_stops_further_calls(tmp_path, monkeypatch, codex_login_on):
    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_CODEX_MODE", "limit")
    assert codex_login.gpt_ready(cfg)
    with pytest.raises(GPTLimit) as e:
        asyncio.run(_chat(cfg))
    assert e.value.limit == "gpt" and 7400 < e.value.resets_at - time.time() < 7600
    assert codex_login.limited_until() == e.value.resets_at and not codex_login.gpt_ready(cfg)
    assert config.tier_available(cfg, "gpt_senior") and not config.cloud_ready(cfg, "gpt_senior")
    with pytest.raises(GPTLimit):
        asyncio.run(_chat(cfg))
    assert len(_calls(tmp_path)) == 1, "no call is spent while the limit lasts"
    monkeypatch.setattr(codex_login, "_limited_until", time.time() - 1)
    assert codex_login.gpt_ready(cfg)


def test_a_model_the_account_lacks_is_tried_once_then_left_out(tmp_path, monkeypatch, codex_login_on):
    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_CODEX_MODE", "nomodel")
    assert asyncio.run(_chat(cfg, tools=[])).text == "Plain answer."
    assert asyncio.run(_chat(cfg, tools=[])).text == "Plain answer."
    assert [c["model"] for c in _calls(tmp_path)] == ["gpt-6-luna", None, None]


def test_lost_sign_in_and_other_errors(tmp_path, monkeypatch, codex_login_on):
    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_CODEX_MODE", "boom")
    with pytest.raises(ProviderError, match="failed: stream disconnected") as e:
        asyncio.run(_chat(cfg))
    assert not e.value.limit and codex_login.gpt_ready(cfg)
    monkeypatch.setenv("FAKE_CODEX_MODE", "out")
    with pytest.raises(ProviderError, match="codex login"):
        asyncio.run(_chat(cfg))
    assert not codex_login.login_ready(cfg), "GPT isn't offered until the sign-in works again"


def test_cancelling_a_step_ends_the_program(tmp_path, monkeypatch, codex_login_on):
    cfg = _cfg(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_CODEX_MODE", "hang")
    killed = []
    real = codex_login.kill_tree
    monkeypatch.setattr(codex_login, "kill_tree", lambda p: (killed.append(p), real(p)))

    async def go():
        t = asyncio.create_task(_chat(cfg))
        assert await wait_for(lambda: _calls(tmp_path))
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        assert len(killed) == 1 and await asyncio.wait_for(killed[0].wait(), 10) is not None
    run(go())


def test_only_one_codex_starts_at_a_time(tmp_path, monkeypatch, codex_login_on):
    cfg = _cfg(tmp_path, monkeypatch)
    cfg["codex"]["brain_max_concurrent"] = 3
    monkeypatch.setenv("FAKE_CODEX_MODE", "slow")

    async def go():
        await asyncio.gather(*(_chat(cfg) for _ in range(3)))
        rows = sorted(_calls(tmp_path), key=lambda r: r["t0"])
        assert all(b["t0"] >= a["started"] - 0.05 for a, b in zip(rows, rows[1:]))
        monkeypatch.setattr(codex_login, "START_HOLD_S", 0.05)
        async with start_turn():                      # never says it started: lets go by itself
            async with asyncio.timeout(5):
                async with start_turn() as started:
                    started()
                    started()
    run(go())


def test_reset_times():
    now = datetime(2026, 12, 18, 14, 0).timestamp()
    assert reset_time("or try again at 3:05 PM.", now) == datetime(2026, 12, 18, 15, 5).timestamp()
    assert reset_time("try again at 1:00 AM", now) == datetime(2026, 12, 19, 1, 0).timestamp()
    assert reset_time("try again at Dec 20th, 2026 3:05 PM.", now) == datetime(2026, 12, 20, 15, 5).timestamp()
    assert reset_time("Try again in 2 days 1 hour 3 minutes.", now) == now + 2 * 86400 + 3600 + 180
    assert reset_time("try again at 1:59 PM.", now) == now + 60, "only just passed: not tomorrow"
    assert reset_time("Try again later.", now) == 0


# ------------------------------------------------------------------ when GPT is offered
@pytest.mark.parametrize("sign_in", ["", "an API key - sk-***"])
def test_not_offered_without_a_chatgpt_sign_in(tmp_path, monkeypatch, codex_login_on, sign_in):
    cfg = _cfg(tmp_path, monkeypatch, sign_in)
    h = cfg["hiring"]
    assert not codex_login.login_ready(cfg) and "codex login" in codex_login.login_status(cfg)["reason"]
    assert not [t for t in h["leader_tiers"] + h["worker_tiers"] if t.startswith("gpt_")]
    assert not config.tier_available(cfg, "gpt_lead") and "gpt_senior" not in evals.chat_tiers(cfg)
    with pytest.raises(ProviderError, match="codex login"):
        asyncio.run(_chat(cfg))
    assert _calls(tmp_path) == []


def test_offered_while_signed_in_and_taken_off_after(tmp_path, monkeypatch, codex_login_on):
    async def go():
        cfg = _cfg(tmp_path, monkeypatch)
        h = cfg["hiring"]
        assert h["leader_tiers"][-1] == "gpt_lead" and h["worker_tiers"][-2:] == ["gpt_senior", "gpt_coder"]
        assert h["leader_tiers"][0] == "manager" and h["worker_tiers"][0] == "senior", "the defaults stay Claude"
        org = Org(cfg)
        ceo = org.hire(kind="leader", tier="executive", title="CEO", specialty="", parent_id=None, by="system")
        assert "Claude and GPT are equals" in prompts.leader_system(org, ceo)      # when to hire GPT
        org.hire(kind="worker", tier="gpt_coder", title="Engineer", specialty="", parent_id=ceo.id, by=ceo.id)
        for i in range(3):      # no cap on GPT staff
            org.hire(kind="worker", tier="gpt_senior", title=f"Writer {i}", specialty="", parent_id=ceo.id, by=ceo.id)
        codex_login.note_limit()
        assert "Claude and GPT are equals" not in prompts.leader_system(org, ceo), "not while ChatGPT is at its limit"
        monkeypatch.setattr(codex_login, "_limited_until", 0.0)
        with pytest.raises(OrgError, match="only be used for workers"):
            org.hire(kind="leader", tier="gpt_coder", title="Lead", specialty="", parent_id=ceo.id, by=ceo.id)
        monkeypatch.setenv("FAKE_CODEX_LOGIN", "")
        await asyncio.to_thread(codex_login.login_status, cfg, True)
        assert config.offer_gpt(cfg) and "gpt_lead" not in h["leader_tiers"] and "gpt_coder" not in h["worker_tiers"]
        assert "Claude and GPT are equals" not in prompts.leader_system(org, ceo)
        assert not config.offer_gpt(cfg)
        with pytest.raises(OrgError, match="signed in with ChatGPT"):
            org.hire(kind="worker", tier="gpt_senior", title="Writer", specialty="", parent_id=ceo.id, by="human")
        await org.stop()
    run(go())


def test_login_ready_never_waits_for_the_program(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, mock=False)
    cfg["codex"]["bin"] = fake_program(tmp_path / "codex", "")
    monkeypatch.setattr(codex_login, "status_for", lambda *a: time.sleep(0.5) or True)
    t0 = time.monotonic()
    assert codex_login.login_ready(cfg) is False and time.monotonic() - t0 < 0.4
    assert run(wait_for(lambda: codex_login.login_ready(cfg), timeout=5))
    cfg["codex"]["enabled"] = False
    assert not codex_login.login_ready(cfg) and not codex_login.gpt_ready(cfg)


def test_nothing_asked_all_the_time_searches_the_disk_or_waits(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, mock=False)
    org = Org(cfg)
    fake = fake_program(tmp_path / "codex", "")
    searches, asked, where = [], [], [None]
    monkeypatch.setattr(codex_login, "which", lambda name: searches.append(name) or where[0])
    monkeypatch.setattr(codex_login, "status_for", lambda *a: asked.append(a) or time.sleep(0.3) or True)
    config.detect_agents(cfg)
    assert len(searches) == 1 and cfg["detected_agents"]["codex"] is None

    def poll() -> bool:
        config.offer_gpt(cfg), org.config_view(), codex_login.gpt_ready(cfg), config.cloud_ready(cfg, "gpt_lead")
        return config.tier_available(cfg, "gpt_coder")
    assert not any(poll() for _ in range(50)) and len(searches) == 1 and not asked
    # installed later, in a terminal: noticed by the next look, a minute on, in the background
    where[0] = fake
    codex_login._searches["codex"] = (time.monotonic() - 61, None)
    t0 = time.monotonic()
    assert not poll() and time.monotonic() - t0 < 0.25
    assert run(wait_for(poll, timeout=5)) and len(searches) == 2 and len(asked) == 1
    assert "gpt_coder" in cfg["hiring"]["worker_tiers"]
    # signed in or not, starting up doesn't wait for Codex's answer either
    codex_login._status_cache.clear()
    t0 = time.monotonic()
    config.detect_agents(cfg)
    assert time.monotonic() - t0 < 0.25


def test_extra_args_cannot_touch_the_sandbox(tmp_path, monkeypatch, codex_login_on):
    cfg = _cfg(tmp_path, monkeypatch)
    for bad in (["--sandbox", "danger-full-access"], ["--yolo"], ["-c", "sandbox_mode=danger-full-access"], ["-c"],
                ["-csandbox_mode=x", "-c"], ["-c", "features.shell_tool=true"], ["-c", "service_tier=fast", "--add-dir", "/"]):
        cfg["codex"]["extra_args"] = bad
        with pytest.raises(ProviderError, match="isn't allowed"):
            asyncio.run(_chat(cfg))
    assert _calls(tmp_path) == []
    cfg["codex"]["extra_args"] = ["-c", "service_tier=fast"]
    asyncio.run(_chat(cfg))
    assert _calls(tmp_path)[0]["conf"]["service_tier"] == "fast"


def test_own_tiers_in_config_yaml_still_get_gpt(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("tiers:\n  boss: {provider: anthropic, model: claude-opus-5-5}\n"
                 "  local: {provider: ollama, model: m}\n"
                 "hiring: {top_tier: boss, leader_tiers: [boss], worker_tiers: [local]}\ncomms: {enabled: false}\n")
    cfg = load_config(str(p))
    assert {"gpt_lead", "gpt_senior", "gpt_coder"} <= set(cfg["tiers"])
    assert cfg["tiers"]["gpt_lead"]["local_fallback"] == [] and cfg["tiers"]["gpt_senior"]["local_fallback"] == ["local"]
    assert cfg["hiring"]["worker_tiers"] == ["local"]


# ------------------------------------------------------------------ GPT is neither local nor Claude
def test_gpt_is_paid_but_not_claude_everywhere(tmp_path, monkeypatch, codex_login_on):
    cfg = _cfg(tmp_path, monkeypatch)
    org = Org(cfg)
    assert config.resolve_local(cfg, "gpt_lead") == "local_lead" and config.resolve_cloud(cfg, "gpt_lead") is None
    assert config.context_window(cfg, "gpt_lead") == 272_000
    assert not research.is_local(org, "gpt_senior")
    assert "PAID, on the ChatGPT plan" in tier_table(org, ["gpt_lead"])
    st = recommend.tier_status(org, "gpt_lead")
    assert st["paid"] and st["ready"] and "ChatGPT plan" in st["why"]
    from workforce.tools import approval
    cfg["tools"]["require_approval"] = ["spend"]
    assert approval.needs_approval(cfg, "set_tier", {"agent_id": "a1", "tier": "gpt_senior"}) == "spend"
    # recovery: Claude staff step up within Claude, GPT staff within GPT; GPT's room is about the ChatGPT plan
    assert recovery.strength(cfg, "gpt_coder") > recovery.strength(cfg, "gpt_senior") > recovery.strength(cfg, "local")
    assert recovery.stronger_tier(cfg, "gpt_senior") is None      # its sandbox would take ComfyUI and the internet away
    monkeypatch.setattr(config, "cloud_ready", lambda *a: True)
    monkeypatch.setattr(recovery, "cloud_ready", lambda *a: True)
    assert not str(recovery.stronger_tier(cfg, "senior")).startswith("gpt_")
    assert recovery.room(org, None, "gpt_lead") == "" and recovery.room(org, None, "manager")
    codex_login.note_limit(time.time() + 60)
    assert "limit" in recovery.room(org, None, "gpt_lead")
    assert "gpt_senior" in evals.chat_tiers(cfg) and "gpt_coder" not in evals.chat_tiers(cfg)


def test_cover_only_retries_missing_named_tools_actually_offered():
    from workforce.providers.base import Reply, ToolCall

    tools = [{"name": "finish"}, {"name": "generate_image"}]

    def stopped(reason):
        return Reply(text="", tool_calls=[ToolCall("1", "finish", {"success": False, "result": reason})])

    claim = stopped("generate_image is not available in this session")
    assert codex_login.gave_up(claim, [], tools)
    assert not codex_login.gave_up(claim, [], tools[:1])
    assert not codex_login.gave_up(claim, [{"role": "tool", "results": [{"is_error": True}]}], tools)
    assert codex_login.gave_up(stopped("The available executor catalog did not expose workspace actions."), [], tools)
