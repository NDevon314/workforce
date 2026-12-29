"""The whole-agent GPT worker (provider "codex_agent"), driven by a fake `codex` program."""
import asyncio
import json
import os
import time
from datetime import datetime, timedelta

import pytest

from conftest import fake_program, make_cfg, run, wait_for

from workforce import codex_agent, gpt_plan, infra
from workforce.config import detect_agents
from workforce.org import Org
from workforce.providers import codex_login

# Each run appends what it was given to <FAKE_DIR>/calls.jsonl, then plays the next line of FAKE_PLAN.
FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, sys, time
if sys.argv[1:] == ["login", "status"]:
    print("Logged in using ChatGPT")
    sys.exit(0)
d = os.environ["FAKE_DIR"]
prompt = sys.stdin.buffer.read().decode("utf-8")
calls = os.path.join(d, "calls.jsonl")
n = len(open(calls).readlines()) if os.path.exists(calls) else 0
with open(calls, "a") as f:
    f.write(json.dumps({"args": sys.argv[1:], "prompt": prompt, "cwd": os.getcwd(), "start": time.time(),
                        "keys": [k for k in os.environ if k.endswith("_KEY")],
                        "home": os.environ.get("CODEX_HOME")}) + "\n")
def say(**ev):
    print(json.dumps(ev, ensure_ascii=True), flush=True)
def item(stage, **it):
    say(type="item." + stage, item={"id": "item_1", **it})
plans = os.environ["FAKE_PLAN"].split(",")
plan = plans[min(n, len(plans) - 1)]
if plan == "missing":
    sys.stderr.write("thread/resume failed: no rollout found for thread id")
    sys.exit(1)
say(type="thread.started", thread_id="11111111-1111-4111-8111-111111111111")
say(type="turn.started")
if plan == "nomodel":
    say(type="turn.failed", error={"message": "The 'gpt-x' model is not supported when using Codex with a ChatGPT account."})
    sys.exit(1)
if plan == "limit":
    say(type="turn.failed", error={"message": "You\u2019ve hit your usage limit. Upgrade to Pro (https://chatgpt.com/explore/pro) or try again at " + os.environ["FAKE_RESET"] + "."})
    sys.exit(1)
if plan == "sandbox":
    say(type="turn.failed", error={"message": "windows sandbox: setup failed"})
    sys.exit(1)
if plan == "signedout":
    say(type="turn.failed", error={"message": "Your refresh token was already used. Please log out and sign in again."})
    sys.exit(1)
if plan == "crash":
    sys.stderr.write("thread 'main' panicked\n")
    sys.exit(2)
if plan == "slow":
    item("started", type="command_execution", command="sleep", aggregated_output="", exit_code=None, status="in_progress")
    time.sleep(4)
    open(os.path.join(d, "late"), "w").write("x")
say(type="error", message="Reconnecting... 1/5")
item("started", type="command_execution", command="pytest -q", aggregated_output="", exit_code=None, status="in_progress")
item("completed", type="command_execution", command="pytest -q", aggregated_output="2 passed", exit_code=0, status="completed")
item("completed", type="file_change", changes=[{"path": os.path.join(os.getcwd(), "app.py"), "kind": "add"}], status="completed")
item("updated", type="todo_list", items=[{"text": "a", "completed": True}, {"text": "b", "completed": False}])
item("completed", type="agent_message", text="FAILED: no luck" if plan == "failed" else "Built app.py, tests pass.")
say(type="turn.completed", usage={"input_tokens": 900, "cached_input_tokens": 800, "output_tokens": 50})
with open(os.path.join(d, "ends"), "a") as f:
    f.write(str(time.time()) + "\n")
if plan == "lingers":
    time.sleep(8)
    open(os.path.join(d, "late"), "w").write("x")
sys.exit(1 if plan == "failed" else 0)
'''


@pytest.fixture
def codex(tmp_path, monkeypatch, codex_login_on):
    """Signed in, no limit, and a fake program. Returns (program, set the plan, read the calls)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "a1B2" * 10)     # fake: keeps the org out of forced local mode
    monkeypatch.setenv("FAKE_DIR", str(tmp_path))
    monkeypatch.setenv("FAKE_PLAN", "ok")
    calls = tmp_path / "calls.jsonl"
    return (fake_program(tmp_path / "codex", FAKE_CODEX), lambda p: monkeypatch.setenv("FAKE_PLAN", p),
            lambda: [json.loads(x) for x in calls.read_text().splitlines()] if calls.exists() else [])


async def _org(tmp_path, program, n=1, **codex_cfg):
    cfg = make_cfg(tmp_path)
    cfg["tiers"]["gpt_coder"].update(provider="codex_agent", model="gpt-x")
    cfg["codex"].update(bin=program, **codex_cfg)
    cfg["mock_mode"] = False         # everyone else keeps the scripted brain; a demo never counts as signed in
    detect_agents(cfg)
    codex_login.login_status(cfg, fresh=True)      # done in the background in the app
    org = Org(cfg)
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    org.pause(ceo.id)
    return org, [org.hire(kind="worker", tier="gpt_coder", title=f"Engineer {i}", specialty="", parent_id=ceo.id, by="human")
                 for i in range(n)]


def _assign(org, w):
    return org.assign(by="human", assignee_id=w.id, title="Build", instructions="Build it ✓.")


def _logs(org, w, kind):
    return [e.text for e in w.log if e.kind == kind]


async def _finish(org, t):
    assert await wait_for(lambda: t.status in ("done", "failed", "blocked"), timeout=15), t.status


def test_runs_a_task_in_the_sandbox_and_logs_what_it_did(tmp_path, codex, monkeypatch):
    program, _, calls = codex
    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "a1B2" * 10)

    readings = []
    monkeypatch.setattr(gpt_plan, "after_step", lambda org, limit=False: readings.append((org, limit)))

    async def go():
        org, [w] = await _org(tmp_path, program, windows_sandbox="unelevated")
        org.runtimes[w.id].pending_notes = ["Use tabs."]
        used = org.claude_usage["tokens"]
        t = _assign(org, w)
        await _finish(org, t)
        assert t.status == "done" and t.result == "Built app.py, tests pass.", t.result
        assert readings == [(org, False)], "a finished run is when the ChatGPT plan meter is due a new reading"
        assert (w.tokens_in, w.tokens_out, t.tokens) == (900, 50, 950)
        counts = org.daily_tokens["tasks"][t.id]["counts"]
        assert counts["commands"] == 1 and counts["characters"] == len("2 passed")
        assert counts["steps"] >= 2
        assert org.claude_usage["tokens"] == used, "GPT tokens aren't Claude's plan use"
        assert org.settings()["gpt_usage"]["cached_input_tokens"] == 800
        assert org.settings()["gpt_usage"]["tokens"] == 950
        tools = " ".join(_logs(org, w, "tool"))
        assert "pytest -q" in tools and "add app.py" in tools and "2 passed" in " ".join(_logs(org, w, "result"))
        [c] = calls()
        args = " ".join(c["args"])
        assert c["args"][0] == "exec" and c["args"][-1] == "-" and "--json" in args and "--skip-git-repo-check" in args
        assert "--sandbox workspace-write" in args and "danger" not in args and "approval_policy=never" in args
        assert "-m gpt-x" in args and ("windows.sandbox=unelevated" in args) == (os.name == "nt") and "network_access" not in args
        assert "Build it ✓." in c["prompt"] and "Use tabs." in c["prompt"] and not org.runtimes[w.id].pending_notes
        assert c["cwd"].lower() == str(org.root).lower() and not {"OPENAI_API_KEY", "ANTHROPIC_API_KEY"} & set(c["keys"])
        await org.stop()
    run(go())


def test_the_engineer_gets_workforces_prompt_not_the_owners_own_codex_setup(tmp_path, codex, monkeypatch):
    program, _, calls = codex
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "my-codex"))       # invented: where a sign-in would be kept

    async def go():
        org, [w] = await _org(tmp_path, program, extra_args=["-c", "service_tier=fast"])
        t = _assign(org, w)
        await _finish(org, t)
        assert t.status == "done", t.result
        [c] = calls()
        args = c["args"]
        conf = dict(a.split("=", 1) for f, a in zip(args, args[1:]) if f == "-c")
        # none of the owner's settings (MCP servers, plugins, hooks), rules or skills, and no AGENTS.md from the folder
        assert {"--ignore-user-config", "--ignore-rules"} <= set(args)
        assert conf["features.plugins"] == conf["features.apps"] == conf["features.hooks"] == "false"
        assert conf["skills.include_instructions"] == conf["skills.bundled.enabled"] == "false"
        assert conf["agents.enabled"] == "false"
        assert conf["project_doc_max_bytes"] == "0"
        # the personal AGENTS.md can't be left out: Codex is told, whole, that it isn't for the engineer
        assert conf["developer_instructions"] == codex_login.NOT_YOURS
        assert args.index("service_tier=fast") < args.index("skills.include_instructions=false"), "ours come last"
        # the sign-in is where it was: same Codex home, and still a coding run with Codex's own prompt
        assert c["home"] == str(tmp_path / "my-codex") and "model_instructions_file" not in conf
        assert "--sandbox workspace-write" in " ".join(args) and "Build it ✓." in c["prompt"]
        await org.stop()
    run(go())
    assert codex_agent.command({}, {}, "codex", "x", [])[1:-1].count("-c") >= 8


def test_ultra_keeps_nested_workers():
    args = codex_agent.command({}, {}, "codex", "x", [], subagents=True)
    assert "agents.enabled=false" not in args


def test_an_unavailable_model_is_retried_once_on_codexs_default(tmp_path, codex):
    program, plan, calls = codex
    plan("nomodel,ok")

    async def go():
        org, [w] = await _org(tmp_path, program)
        t = _assign(org, w)
        await _finish(org, t)
        assert t.status == "done"
        assert ["-m" in c["args"] for c in calls()] == [True, False]
        await org.stop()
    run(go())


def test_the_plan_limit_parks_the_task_until_it_resets(tmp_path, codex, monkeypatch):
    program, plan, calls = codex
    plan("limit,ok")
    back = (datetime.now() + timedelta(days=1)).replace(second=0, microsecond=0)
    monkeypatch.setenv("FAKE_RESET", back.strftime("%b ") + f"{back.day}th" + back.strftime(", %Y %I:%M %p").replace(" 0", " "))

    readings = []
    monkeypatch.setattr(gpt_plan, "after_step", lambda org, limit=False: readings.append((org, limit)))

    async def go():
        org, [w] = await _org(tmp_path, program)
        org.runtimes[w.id].pending_notes = ["Use tabs."]
        t = _assign(org, w)
        await _finish(org, t)
        assert t.status == "blocked" and t.infra_service == "gpt", t.result
        assert readings == [(org, True)], "the plan meter is read at once when the limit is hit"
        assert w.tasks_failed == 0 and not w.stuck
        assert codex_login.limited_until() == back.timestamp()
        assert org.runtimes[w.id].pending_notes == ["Use tabs."], "the retry gets the message again"
        assert org.retry_blocked(time.time() + 7200) == [], "still limited"
        t2 = _assign(org, w)
        await _finish(org, t2)
        assert t2.status == "blocked" and len(calls()) == 1, "no Codex run while the plan is at its limit"
        assert len(readings) == 1, "...and no reading for a run that never happened"
        monkeypatch.setattr(codex_login, "_limited_until", 0.0)
        assert t in org.retry_blocked(time.time() + 7200)
        assert await wait_for(lambda: t.status == "done", timeout=15), t.status
        await org.stop()
    run(go())


def test_gated_or_switched_off_shell_uses_workforces_own_tools(tmp_path, codex):
    program, _, calls = codex

    async def go():
        org, [w] = await _org(tmp_path, program)
        tiers = []

        async def loop(t):
            tiers.append(rt._pinned_tier)
            org.complete(t.id, by=w.id, result="done here", ok=True)
        rt = org.runtimes[w.id]
        rt._run_tool_loop = loop
        org.cfg["tools"]["require_approval"] = ["shell"]
        await _finish(org, _assign(org, w))
        org.cfg["tools"].update(require_approval=[], allow_shell=False)
        await _finish(org, _assign(org, w))
        assert tiers == ["gpt_senior", "gpt_senior"] and calls() == []
        await org.stop()
    run(go())


@pytest.mark.parametrize("plan,said", [("sandbox", "Choose another sandbox for GPT in Setup"), ("signedout", "not signed in"),
                                       ("crash", "panicked"), ("failed", "FAILED: no luck")])
def test_failures_say_what_to_do(tmp_path, codex, plan, said):
    program, set_plan, calls = codex
    set_plan(plan)

    async def go():
        org, [w] = await _org(tmp_path, program)
        org.cfg["limits"]["auto_recover"] = False
        t = _assign(org, w)
        await _finish(org, t)
        assert t.status == "failed" and said in t.result, t.result
        assert len(calls()) == 1
        await org.stop()
    run(go())


def test_not_ready_fails_clearly_and_keeps_the_notes(tmp_path, codex, monkeypatch):
    program, _, calls = codex

    async def go():
        org, [w] = await _org(tmp_path, program)
        org.cfg["limits"]["auto_recover"] = False
        org.runtimes[w.id].pending_notes = ["Use tabs."]

        async def fails():
            t = _assign(org, w)
            await _finish(org, t)
            assert t.status == "failed"
            return t.result
        for bad in (["--sandbox", "danger-full-access"], ["--add-dir", "C:/"], ["--profile", "x"],
                    ["-c", "sandbox_workspace_write.writable_roots=['C:/']"],
                    ["-c", "sandbox_workspace_write.network_access=true"]):
            org.cfg["codex"]["extra_args"] = bad
            assert bad[-1].split("=")[0] in await fails()
            assert calls() == []
        org.cfg["codex"]["extra_args"] = []
        monkeypatch.setattr(codex_login, "status_for", lambda *a, **k: False)
        codex_login._status_cache.clear()
        assert "not signed in" in await fails()
        org.cfg["detected_agents"]["codex"], org.cfg["codex"]["bin"] = None, "no-such-codex"
        assert "not installed" in await fails()
        assert calls() == [] and "Use tabs." in org.runtimes[w.id].pending_notes
        await org.stop()
    run(go())


@pytest.mark.parametrize("how", ["hold", "cancel", "stop", "timeout"])
def test_stopping_kills_the_run(tmp_path, codex, how, monkeypatch):
    program, plan, calls = codex
    plan("slow")

    async def go():
        org, [w] = await _org(tmp_path, program, agent_timeout_s=60)
        if how == "timeout":
            # Allow slow startup. Shorten the real read timeout only once the fake tool is running.
            left = codex_agent._left

            def remaining(until):
                seconds = left(until)
                if seconds is not None and _logs(org, w, "tool"):
                    return min(seconds, 0.5)
                return seconds

            monkeypatch.setattr(codex_agent, "_left", remaining)
        org.cfg["limits"]["auto_recover"] = False
        t = _assign(org, w)
        rt = org.runtimes[w.id]
        assert await wait_for(lambda: _logs(org, w, "tool"), timeout=15)
        assert "stops this run 1 minutes after" in str(calls()[0])
        org.log(w, "thought", "Half the suites pass.")
        if how == "hold":
            org.pause(w.id)
            assert rt.hold_subprocess("paused")
            assert await wait_for(lambda: t.status == "queued") and w.queue == [t.id] and w.tasks_failed == 0
        elif how == "cancel":
            rt.abort_task(t.id)
        elif how == "stop":
            await org.stop()
        else:
            await _finish(org, t)
            assert t.status == "failed" and "Workforce stopped it" in t.result
            assert "time limit, not a fault" in t.result and "continue from there" in t.result
            assert t.result.endswith("The last thing it said: Half the suites pass.")
        await asyncio.sleep(max(0.0, calls()[0]["start"] + 5 - time.time()))
        assert not (tmp_path / "late").exists(), "the run was killed"
        assert codex_agent._turns(org.cfg)._value == org.cfg["codex"]["agent_max_concurrent"], "its turn is free again"
        if how != "stop":
            await org.stop()
    run(go())


def test_a_finished_run_that_stays_open_is_closed_and_kept(tmp_path, codex, monkeypatch):
    program, plan, calls = codex
    plan("lingers,ok")
    monkeypatch.setattr(codex_agent, "CLOSE_S", 0.5)

    async def go():
        org, staff = await _org(tmp_path, program, n=2)
        tasks = [_assign(org, w) for w in staff]
        for t in tasks:
            await _finish(org, t)
            assert t.status == "done" and t.result == "Built app.py, tests pass.", t.result
        assert calls()[1]["start"] - calls()[0]["start"] < 7, "the next engineer didn't wait for it"
        await asyncio.sleep(max(0.0, calls()[0]["start"] + 9 - time.time()))
        assert not (tmp_path / "late").exists(), "it was closed"
        await org.stop()
    run(go())


def test_local_mode_never_runs_codex(tmp_path, codex):
    program, _, calls = codex

    async def go():
        org, [w] = await _org(tmp_path, program)
        org.cfg["limits"]["auto_recover"] = False
        org.cfg["tiers"]["gpt_coder"]["local_fallback"] = []
        org.set_brain_mode("local")
        t = _assign(org, w)
        await _finish(org, t)
        assert t.status == "failed" and "Local mode is on" in t.result and calls() == []
        await org.stop()
    run(go())


@pytest.mark.parametrize("at_once", [1, 3])
def test_gpt_engineers_work_side_by_side_up_to_the_limit(tmp_path, codex, at_once):
    program, plan, calls = codex
    plan("slow")

    async def go():
        org, staff = await _org(tmp_path, program, n=2)
        org.cfg["codex"]["agent_max_concurrent"] = at_once
        tasks = [_assign(org, w) for w in staff]
        for t in tasks:
            await _finish(org, t)
        assert [t.status for t in tasks] == ["done", "done"]
        waited = calls()[1]["start"] >= float((tmp_path / "ends").read_text().splitlines()[0])
        assert waited == (at_once == 1)
        await org.stop()
    run(go())


def test_infra_patterns():
    assert infra.service_of("You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage") == "gpt"
    assert infra.service_of("The ChatGPT plan's usage limit was reached.") == "gpt"
    assert infra.service_of("The ChatGPT plan's limit is reached, so GPT can't work now") == "gpt"
    assert infra.service_of("Codex stopped: exceeded retry limit, last status: 429 Too Many Requests") == "gpt"
    assert infra.service_of("Claude AI usage limit reached|1734567890") == "claude"
    assert infra.service_of("The GPT notes say Claude's usage limit was reached") == "claude"


@pytest.mark.parametrize("case", ["same", "changed", "expired", "disabled", "missing"])
def test_codex_restart_claim(tmp_path, codex, case):
    program, plan, calls = codex
    plan("slow,missing,ok" if case == "missing" else "slow,ok")

    async def go():
        enabled = case != "disabled"
        org, [w] = await _org(tmp_path, program, resume_agents=enabled)
        t = _assign(org, w)
        assert await wait_for(lambda: _logs(org, w, "tool"), timeout=15)
        path = codex_agent._claim_path(org.runtimes[w.id], t)
        await org.stop()
        assert path.exists() == enabled
        if case == "expired":
            data = json.loads(path.read_text())
            data["ts"] -= 90000
            path.write_text(json.dumps(data))
        other = Org(org.cfg)
        assert other.load_state()
        if case == "changed":
            other.tasks[t.id].instructions += " New requirements."
        other.load_state = lambda: True
        await other.start()
        try:
            await _finish(other, other.tasks[t.id])
            assert other.tasks[t.id].status == "done"
            args = calls()[1]["args"]
            assert ("--ephemeral" in args) == (not enabled)
            assert ("resume" in args) == (case in ("same", "missing"))
            if "resume" in args:
                assert args[-3:] == ["resume", "11111111-1111-4111-8111-111111111111", "-"]
                assert "--sandbox" in args and "workspace-write" in args
            if case == "missing":
                assert len(calls()) == 3 and "resume" not in calls()[2]["args"]
            assert not path.exists()
        finally:
            await other.stop()
    run(go())


def test_nothing_that_can_be_stopped_waits_with_wait_for():
    """On Python 3.11 asyncio.wait_for can swallow a Stop that lands as the wait ends: use asyncio.timeout there."""
    import inspect

    from workforce import chat, compute, runtime
    for where in (codex_agent, chat, runtime.BaseRuntime, runtime.WorkerRuntime._summarize, runtime.WorkerRuntime.ask_and_wait,
                  compute.ComputePool.use):
        assert "asyncio.wait_for(" not in inspect.getsource(where), where
