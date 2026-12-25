"""A Claude Code engineer whose run is cut off by a restart carries on with --resume (claude_sessions.py), driven by
a fake `claude` program."""
import asyncio
import json
import os
import re
import shutil
import time
from pathlib import Path
from uuid import UUID

import pytest

from conftest import fake_program, make_cfg, run, wait_for

from workforce import claude_sessions, codex_agent, resume
from workforce.org import Org

# Each run appends what it was given to <FAKE_DIR>/calls.jsonl, keeps a transcript as Claude Code does, then plays the
# next line of FAKE_PLAN.
FAKE_CLAUDE = r"""#!/usr/bin/env python3
import json, os, re, sys, time
args = sys.argv[1:]
prompt = sys.stdin.buffer.read().decode("utf-8") if os.name == "nt" else args.pop(1)
d = os.environ["FAKE_DIR"]
calls = os.path.join(d, "calls.jsonl")
n = len(open(calls).readlines()) if os.path.exists(calls) else 0
with open(calls, "a") as f:
    f.write(json.dumps({"args": args, "prompt": prompt}) + "\n")
plans = os.environ["FAKE_PLAN"].split(",")
plan = plans[min(n, len(plans) - 1)]
def say(**ev):
    print(json.dumps(ev), flush=True)
def after(flag):
    return args[args.index(flag) + 1] if flag in args else None
sid, resumed = after("--session-id"), after("--resume")
if plan == "missing":
    say(type="result", subtype="error_during_execution", is_error=True, total_cost_usd=0, usage={},
        errors=["No conversation found with session ID: " + resumed])
    sys.exit(1)
if "--no-session-persistence" not in args:
    folder = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", re.sub("[^a-zA-Z0-9]", "-", os.getcwd()))
    os.makedirs(folder, exist_ok=True)
    name = sid or resumed
    with open(os.path.join(folder, name + ".jsonl"), "a") as f:
        if plan != "early":
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n")
    os.makedirs(os.path.join(folder, name, "subagents"), exist_ok=True)
    os.makedirs(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "session-env", name), exist_ok=True)
say(type="system", subtype="init", model="haiku")
say(type="assistant", message={"id": "m%d" % n, "usage": {"input_tokens": 10, "output_tokens": 5},
                               "content": [{"type": "text", "text": "Working."}]})
if plan in ("slow", "early"):
    time.sleep(30)
say(type="result", subtype="success", is_error=False, result="FAILED: no" if plan == "failed" else "Made it.",
    usage={"input_tokens": 10, "output_tokens": 5}, total_cost_usd=float(os.environ.get("FAKE_COST", "0.01")))
"""


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """Returns (program, set the plan, read the calls)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "a1B2" * 10)     # fake: keeps the org out of forced local mode
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "my-claude"))
    monkeypatch.setenv("FAKE_DIR", str(tmp_path))
    monkeypatch.setenv("FAKE_PLAN", "slow,ok")
    calls = tmp_path / "calls.jsonl"
    return (fake_program(tmp_path / "claude", FAKE_CLAUDE), lambda p: monkeypatch.setenv("FAKE_PLAN", p),
            lambda: [json.loads(x) for x in calls.read_text().splitlines()] if calls.exists() else [])


async def _org(tmp_path, program, cfg=None, **cc):
    cfg = cfg or make_cfg(tmp_path)
    cfg["claude_code"].update(bin=program, **cc)
    cfg["tiers"]["coder"].update(provider="claude_code", model="sonnet")
    cfg["mock_mode"] = False         # everyone else keeps the scripted brain
    cfg["detected_agents"] = {"claude_code": program}
    org = Org(cfg)
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    org.pause(ceo.id)
    w = org.hire(kind="worker", tier="coder", title="Engineer", specialty="", parent_id=ceo.id, by="human")
    return org, w


def _assign(org, w):
    return org.assign(by="human", assignee_id=w.id, title="Make a kite", instructions="Two sticks and paper.")


def _working(org, w):
    return any(e.kind == "thought" for e in w.log)


def _transcripts(tmp_path):
    return sorted(p.stem for p in (tmp_path / "my-claude" / "projects").glob("*/*.jsonl"))


def _left(tmp_path, session):
    return [p for p in (tmp_path / "my-claude").rglob("*") if session in p.name]


def _folder(tmp_path, org):
    return claude_sessions.project_dir(str(tmp_path / "my-claude"), str(org.root.resolve()))


def _records():
    return [s for s, _ in claude_sessions._records()]


def _resumed(call):
    return call["args"][call["args"].index("--resume") + 1] if "--resume" in call["args"] else None


async def _stopped(tmp_path, program, cfg=None, **cc):
    """A task under way, then Workforce stops."""
    org, w = await _org(tmp_path, program, cfg, **cc)
    t = _assign(org, w)
    assert await wait_for(lambda: _working(org, w), timeout=15)
    claim = codex_agent._claim_path(org.runtimes[w.id], t, claude_sessions.STORE)
    await org.stop()
    return org, w, t, claim


async def _again(cfg, change=None):
    other = Org(cfg)
    assert other.load_state()
    if change:
        change(other)
    other.load_state = lambda: True
    await other.start()
    return other


async def _finish(org, task_id):
    t = org.tasks[task_id]
    assert await wait_for(lambda: t.status in ("done", "failed"), timeout=15), t.status
    return t


def test_a_stopped_engineer_carries_on_and_the_session_is_removed_after(tmp_path, claude):
    program, plan, calls = claude

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        [first] = calls()
        args = first["args"]
        session = args[args.index("--session-id") + 1]
        assert str(UUID(session)) == session and "--no-session-persistence" not in args
        assert claim.exists() and _transcripts(tmp_path) == [session] and _records() == [session]
        folder = _folder(tmp_path, org)
        theirs = folder / "22222222-2222-4222-8222-222222222222.jsonl"      # the owner's own session in that folder
        theirs.write_text("mine")
        (folder / "memory").mkdir()

        other = await _again(org.cfg)
        done = await _finish(other, t.id)
        assert done.status == "done" and done.result == "Made it.", done.result
        second = calls()[1]
        assert second["args"] == [*args[:-2], "--resume", session], "every other flag is as before"
        assert second["prompt"] == resume.CARRY_ON
        assert any(e.text == "Carrying on where the last run stopped." for e in other.agents[w.id].log)
        assert not claim.exists() and not _left(tmp_path, session) and _records() == []
        assert theirs.read_text() == "mine" and (folder / "memory").is_dir()

        again = _assign(other, other.agents[w.id])
        await _finish(other, again.id)
        third = calls()[2]["args"]
        assert "--resume" not in third and third[third.index("--session-id") + 1] != session, "used once"
        await other.stop()
    run(go())


def test_it_carries_on_through_a_second_restart(tmp_path, claude):
    program, plan, calls = claude
    plan("slow,slow,ok")

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        other = await _again(org.cfg)
        assert await wait_for(lambda: len(calls()) == 2 and _working(other, other.agents[w.id]), timeout=15)
        await asyncio.sleep(0.5)
        await other.stop()
        third = await _again(org.cfg)
        await _finish(third, t.id)
        session = _resumed(calls()[1])
        assert session and _resumed(calls()[2]) == session and calls()[2]["prompt"] == resume.CARRY_ON
        assert _records() == [] and _transcripts(tmp_path) == []
        await third.stop()
    run(go())


def test_only_what_is_new_is_told(tmp_path, claude):
    program, plan, calls = claude

    async def go():
        org, w = await _org(tmp_path, program)
        org.runtimes[w.id].pending_notes = ["Use red paper."]
        t = _assign(org, w)
        assert await wait_for(lambda: _working(org, w), timeout=15)
        await org.stop()
        other = await _again(org.cfg, lambda o: o.agents[w.id].notes.append("Add a tail."))
        await _finish(other, t.id)
        said = calls()[1]["prompt"]
        assert said.startswith(resume.CARRY_ON) and "Add a tail." in said
        assert "Use red paper." not in said and "Two sticks" not in said
        await other.stop()
    run(go())


@pytest.mark.parametrize("how", ["task", "model", "permissions", "tools", "expired", "off"])
def test_anything_changed_starts_fresh(tmp_path, claude, how):
    program, plan, calls = claude

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        old = _records()[0]
        cc, change = org.cfg["claude_code"], None
        if how == "task":
            def change(o):
                o.tasks[t.id].instructions += " And a tail."
        elif how == "model":
            org.cfg["tiers"]["coder"]["model"] = "haiku"
        elif how == "permissions":
            cc["permission_mode"] = "bypassPermissions"
        elif how == "tools":
            cc["tools"] = ["Read"]
        elif how == "expired":
            data = json.loads(claim.read_text())
            data["ts"] -= 90000
            claim.write_text(json.dumps(data))
        else:
            cc["resume"] = False
        other = await _again(org.cfg, change)
        await _finish(other, t.id)
        args = calls()[1]["args"]
        assert "--resume" not in args and "Two sticks" in calls()[1]["prompt"]
        if how == "off":
            assert "--no-session-persistence" in args and "--session-id" not in args
        else:
            assert args[args.index("--session-id") + 1] != old
        assert not claim.exists() and _transcripts(tmp_path) == [] and _records() == []
        await other.stop()
    run(go())


def test_setting_off_saves_no_session(tmp_path, claude):
    program, plan, calls = claude

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program, resume=False)
        args = calls()[0]["args"]
        assert args[-1] == "--no-session-persistence" and "--session-id" not in args
        assert not claim.exists() and _records() == [] and _transcripts(tmp_path) == []
    run(go())


@pytest.mark.parametrize("how", ["cancel", "reassign", "budget", "restart", "failure"])
def test_a_run_that_is_not_to_be_continued_leaves_nothing(tmp_path, claude, how):
    program, plan, calls = claude
    plan("failed" if how == "failure" else "slow")

    async def go():
        org, w = await _org(tmp_path, program)
        org.cfg["limits"]["auto_recover"] = False
        t = _assign(org, w)
        rt = org.runtimes[w.id]
        claim = codex_agent._claim_path(rt, t, claude_sessions.STORE)
        if how != "failure":
            assert await wait_for(lambda: _working(org, w), timeout=15)
            session = _records()[0]
        if how == "cancel":
            org.cancel_task(t.id, by="human", reason="no kite")
        elif how == "reassign":
            other = org.hire(kind="worker", tier="junior", title="Helper", specialty="",
                             parent_id=org.top_leaders()[0].id, by="human")
            org.pause(other.id)
            org.reassign(t.id, other.id, by="human")
        elif how == "budget":
            org.pause(w.id)
            assert rt.hold_subprocess("over budget")
        elif how == "restart":
            org.pause(w.id)          # it mustn't start again before we've looked
            org.restart_agent(w.id, by="human", reason="going in circles")
        else:
            await _finish(org, t.id)
            args = calls()[0]["args"]
            session = args[args.index("--session-id") + 1]
        assert await wait_for(lambda: rt.job is None and not _records(), timeout=15)
        await org.stop()
        assert not claim.exists() and not _left(tmp_path, session)
    run(go())


def test_a_session_claude_no_longer_has_starts_fresh_once(tmp_path, claude):
    program, plan, calls = claude
    plan("slow,missing,ok")

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        other = await _again(org.cfg)
        done = await _finish(other, t.id)
        assert done.status == "done", done.result
        assert len(calls()) == 3 and "--session-id" in calls()[2]["args"] and "Two sticks" in calls()[2]["prompt"]
        assert _transcripts(tmp_path) == [] and _records() == [] and other.agents[w.id].tasks_failed == 0
        await other.stop()
    run(go())


def test_a_session_without_the_task_gets_the_whole_prompt(tmp_path, claude):
    program, plan, calls = claude
    plan("early,ok")

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        other = await _again(org.cfg)
        await _finish(other, t.id)
        assert "--resume" in calls()[1]["args"] and "Two sticks" in calls()[1]["prompt"]
        await other.stop()
    run(go())


def test_cost_saved_by_the_run_before_is_not_charged_again(tmp_path, claude, monkeypatch):
    program, plan, calls = claude
    monkeypatch.setenv("FAKE_COST", "0.05")

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        [path] = (tmp_path / "my-claude" / "projects").glob("*/*.jsonl")
        with path.open("a") as f:
            f.write(json.dumps({"type": "cost-state", "totalCostUSD": 0.03}) + "\n")
        other = await _again(org.cfg)
        charged = []
        add = other.add_usage
        other.add_usage = lambda a, tin, tout, cost=0.0, **kw: (charged.append(cost), add(a, tin, tout, cost, **kw))
        await _finish(other, t.id)
        assert sum(charged) == pytest.approx(0.02)
        await other.stop()
    run(go())


def test_leftovers_are_removed_at_the_next_start(tmp_path, claude):
    program, plan, calls = claude

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        kept = _records()[0]
        config = tmp_path / "my-claude"
        folder = _folder(tmp_path, org)
        made = claude_sessions._made()

        def leftover(n, root, age):
            session = f"{n}{n}{n}{n}{n}{n}{n}{n}-1111-4111-8111-111111111111"
            project = claude_sessions.project_dir(str(config), root)
            project.mkdir(exist_ok=True)
            (project / f"{session}.jsonl").write_text("x")
            (made / f"{session}.json").write_text(json.dumps(
                {"ts": time.time() - age, "root": root, "task": t.id, "config": str(config), "project": str(project)}))
            return session

        crashed = leftover(3, str(org.root.resolve()), 60)         # this business, no reference to carry on
        running = leftover(4, "D:\\another\\business", 60)
        theirs_old = leftover(5, "D:\\another\\business", 90000)    # it may be running: theirs to remove
        stale = leftover(6, str(org.root.resolve()), 90000)
        (folder / "notes.jsonl").write_text("x")
        (made / "notes.json").write_text(json.dumps({"ts": 0, "root": "", "config": str(config)}))
        claude_sessions.forget("notes")                             # not an id Workforce made
        other = Org(org.cfg)
        assert other.load_state()
        claude_sessions.sweep(other)
        assert _transcripts(tmp_path) == sorted([kept, running, theirs_old, "notes"])
        assert claim.exists() and crashed not in _records() and stale not in _records() and theirs_old in _records()
        other.tasks[t.id].status = "cancelled"
        claude_sessions.sweep(other)
        assert not claim.exists() and _transcripts(tmp_path) == sorted([running, theirs_old, "notes"])
    run(go())


def test_only_the_workspaces_own_project_folder_is_touched(tmp_path, claude):
    program, plan, calls = claude

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        [session] = _records()
        folder = _folder(tmp_path, org)
        copy = folder.with_name("a-copied-project")
        shutil.copytree(folder, copy)
        other = await _again(org.cfg)
        await _finish(other, t.id)
        assert not (folder / f"{session}.jsonl").exists() and not (folder / session).exists()
        assert (copy / f"{session}.jsonl").exists() and (copy / session).is_dir()
        # a record that points anywhere but its workspace's folder is refused
        made = claude_sessions._made() / f"{session}.json"
        made.write_text(json.dumps({"ts": time.time(), "root": str(org.root.resolve()), "task": t.id,
                                    "config": str(tmp_path / "my-claude"), "project": str(copy)}))
        claude_sessions.forget(session)
        assert (copy / f"{session}.jsonl").exists() and made.exists()
        await other.stop()
    run(go())


def test_the_project_folder_is_named_as_claude_code_names_it():
    where = claude_sessions.project_dir("cfg", "D:\\a b\\kite_shop~1.x\u00e9\U0001F600")
    assert where.name == "D--a-b-kite-shop-1-x---"
    assert claude_sessions.project_dir("cfg", "D:\\" + "k" * 200) is None


def test_no_session_is_saved_when_its_folder_cannot_be_told(tmp_path, claude, monkeypatch):
    program, plan, calls = claude
    monkeypatch.setattr(claude_sessions, "project_dir", lambda config, root: None)

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        assert "--no-session-persistence" in calls()[0]["args"] and "--session-id" not in calls()[0]["args"]
        assert not claim.exists() and _records() == []
    run(go())


@pytest.mark.parametrize("how", ["missing", "root", "task", "config"])
def test_a_session_without_our_matching_record_is_not_carried_on(tmp_path, claude, monkeypatch, how):
    program, plan, calls = claude

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        [session] = _records()
        made = claude_sessions._made() / f"{session}.json"
        if how == "missing":
            made.unlink()
        else:
            d = json.loads(made.read_text())
            d[how] = str(tmp_path / "elsewhere")
            d["project"] = str(claude_sessions.project_dir(d["config"], d["root"]))
            made.write_text(json.dumps(d))
        monkeypatch.setattr(claude_sessions, "sweep", lambda org: None)     # what claim() does on its own
        other = await _again(org.cfg)
        await _finish(other, t.id)
        args = calls()[1]["args"]
        assert "--resume" not in args and args[args.index("--session-id") + 1] != session
        assert _transcripts(tmp_path) == [session], "not ours to remove"
        await other.stop()
    run(go())


def test_damaged_records_are_skipped(tmp_path, claude):
    program, plan, calls = claude

    async def go():
        org, w, t, claim = await _stopped(tmp_path, program)
        bad = []
        for n, text in enumerate(("[]", "{}", '"x"', "null", '{"ts": "x", "root": 1}', "not json")):
            session = f"{n}0000000-1111-4111-8111-111111111111"
            (claude_sessions._made() / f"{session}.json").write_text(text)
            claude_sessions.forget(session)
            bad.append(session)
        other = await _again(org.cfg)
        done = await _finish(other, t.id)
        assert done.status == "done" and "--resume" in calls()[1]["args"], done.result
        assert all((claude_sessions._made() / f"{s}.json").exists() for s in bad) and _records() == []
        await other.stop()
    run(go())


def _other_name(folder):
    """The same folder by another path: a short name on Windows, else a link."""
    if os.name != "nt":
        link = folder.with_name("linked")
        link.symlink_to(folder)
        return link
    import ctypes
    short = ctypes.create_unicode_buffer(1000)
    ctypes.windll.kernel32.GetShortPathNameW(str(folder), short, len(short))
    return Path(short.value) if "~" in short.value else None


def test_a_workspace_named_another_way_still_finds_its_session(tmp_path, claude):
    program, plan, calls = claude
    (tmp_path / "a long workspace name").mkdir()
    other_name = _other_name(tmp_path / "a long workspace name")
    if not other_name:
        pytest.skip("this disk makes no short names")

    async def go():
        cfg = make_cfg(tmp_path)
        cfg["workspace_root"] = str(other_name)
        org, w, t, claim = await _stopped(tmp_path, program, cfg=cfg)
        [session] = _records()
        assert (_folder(tmp_path, org) / f"{session}.jsonl").exists()
        other = await _again(org.cfg)
        await _finish(other, t.id)
        assert _resumed(calls()[1]) == session and _transcripts(tmp_path) == [] and _records() == []
        await other.stop()
    run(go())
