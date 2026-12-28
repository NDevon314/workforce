"""run_command's background option: longer work that belongs to its task and ends with it."""
import asyncio
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import make_cfg, run, wait_for

from workforce import parked
from workforce.org import Org
from workforce.providers.base import ToolCall
from workforce.tools import approval as gates
from workforce.tools import tools_for, workspace

TICKER = """import sys, time
while True:
    with open(sys.argv[1], "a") as f:
        f.write(".")
    time.sleep(0.05)
"""
PARENT = """import subprocess, sys, time
subprocess.Popen([sys.executable, "ticker.py", sys.argv[1]])
print("parent up")
time.sleep(60)
"""


async def _setup(tmp_path, gated=()):
    cfg = make_cfg(tmp_path)
    cfg["tools"]["require_approval"] = list(gated)
    org = Org(cfg)
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    org.runtimes[ceo.id].pause()
    w = org.hire(kind="worker", tier="junior", title="Builder", specialty="", parent_id=ceo.id, by="human")
    (org.root / "ticker.py").write_text(TICKER)
    (org.root / "parent.py").write_text(PARENT)
    return org, ceo, w, org.runtimes[w.id]


async def _call(rt, tool, **args):
    return await asyncio.wait_for(rt.exec_tool(ToolCall("c1", tool, args)), 10)


def _py(script: str) -> str:
    return f'"{sys.executable}" {script}'


async def _start(rt, command):
    res = await _call(rt, "run_command", command=command, background=True)
    assert not res["is_error"], res["content"]
    return rt.jobs[re.search(r"job_\w+", res["content"]).group()]


async def _ticking(org, name="ticks"):
    f = org.root / name
    size = f.stat().st_size if f.exists() else 0
    return await wait_for(lambda: f.exists() and f.stat().st_size > size, timeout=1)


async def _tree(org, rt, name="ticks"):
    """A job whose own child keeps writing, so we can see whether the whole tree went."""
    job = await _start(rt, _py(f"parent.py {name}"))
    assert await wait_for(lambda: (org.root / name).exists(), timeout=20)
    return job


async def _all_ended(org, job, name="ticks"):
    assert await wait_for(lambda: not job.running(), timeout=20)
    await asyncio.sleep(0.2)
    assert not await _ticking(org, name), "a child of the job is still running"


def test_returns_at_once_the_log_fills_and_the_exit_code_shows(tmp_path):
    async def go():
        org, _, _, rt = await _setup(tmp_path)
        (org.root / "slow.py").write_text("import time\nprint('one')\ntime.sleep(1)\nprint('two')\nraise SystemExit(3)\n")
        assert "command_status" not in [s["name"] for s in rt.tool_specs()]
        job = await _start(rt, _py("slow.py"))
        assert job.running() and "two" not in (org.root / job.log).read_text()
        assert "command_status" in [s["name"] for s in rt.tool_specs()]
        assert job.log == f".cache/jobs/{job.id}.log"
        assert await wait_for(lambda: "one" in (org.root / job.log).read_text(), timeout=20)
        res = await _call(rt, "command_status", job=job.id)         # waits for the end
        assert "exit code 3" in res["content"] and "two" in res["content"], res["content"]
        read = await _call(rt, "read_file", path=job.log)
        assert "one" in read["content"] and "two" in read["content"]
        assert not org.artifacts
        from workforce import history, search
        assert history._private(job.log) and ".cache" in search.SKIP_DIRS
        await org.stop()
    run(go())


def test_stop_ends_the_children_too_and_others_cannot_see_the_job(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "STATUS_WAIT_S", 0.1)

    async def go():
        org, ceo, _, rt = await _setup(tmp_path)
        mate = org.hire(kind="worker", tier="junior", title="Builder", specialty="", parent_id=ceo.id, by="human")
        job = await _tree(org, rt)
        assert "running" in (await _call(rt, "command_status", job=job.id))["content"]
        other = await _call(org.runtimes[mate.id], "command_status", job=job.id, stop=True)
        assert other["is_error"] and "No job" in other["content"] and job.running()
        res = await _call(rt, "command_status", job=job.id, stop="true")
        assert "(stopped)" in res["content"], res["content"]
        await _all_ended(org, job)
        await org.stop()
    run(go())


@pytest.mark.parametrize("how", ["finish", "fail", "cancel", "reassign", "parked", "restart", "halt", "fire", "quit"])
def test_every_way_a_task_ends_ends_its_jobs(tmp_path, how):
    async def go():
        org, ceo, w, rt = await _setup(tmp_path)
        started, leave = asyncio.Event(), asyncio.Event()
        outcome = {}

        async def fake_run(t):      # stands in for the model: holds the task until told how it ends
            started.set()
            await leave.wait()
            org.complete(t.id, by=w.id, **outcome)
        rt.run_task = fake_run
        task = org.assign(by=ceo.id, assignee_id=w.id, title="Render the clip", instructions="Make it.")
        await asyncio.wait_for(started.wait(), 5)
        started.clear()
        job = await _tree(org, rt)
        if how in ("finish", "fail", "parked"):
            result = parked.mark("Stopped here.", "the owner's OK") if how == "parked" else "All done."
            outcome.update(result=result, ok=how != "fail")
            leave.set()
        elif how == "cancel":
            org.cancel_task(task.id, by="human", reason="not needed")
        elif how == "reassign":
            mate = org.hire(kind="worker", tier="junior", title="Builder", specialty="", parent_id=ceo.id, by="human")
            org.runtimes[mate.id].pause()
            org.reassign(task.id, mate.id, by="human")
        elif how == "restart":
            org.restart_agent(w.id, by="human", fresh=True)
        elif how == "halt":
            await org.halt()
        elif how == "fire":
            org.fire(w.id, by="human", reason="test")
        else:
            await org.stop()
        await _all_ended(org, job)
        assert not rt.jobs
        leave.set()
        await org.stop()
    run(go())


def test_limits(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "JOB_MAX_S", 4)
    monkeypatch.setattr(workspace, "MAX_JOBS", 2)

    async def go():
        org, _, _, rt = await _setup(tmp_path)
        jobs = [await _start(rt, _py(f"parent.py t{i}")) for i in range(2)]
        third = await _call(rt, "run_command", command="echo no", background=True)
        assert third["is_error"] and "already running" in third["content"]
        assert await wait_for(lambda: all(not j.running() and j.ended for j in jobs), timeout=20)
        assert "limit" in (await _call(rt, "command_status", job=jobs[0].id))["content"]
        assert not (await _call(rt, "run_command", command="echo yes", background=True))["is_error"]

        rt.cfg["tools"]["shell_timeout_s"] = 1
        res = await _call(rt, "run_command", command=_py("parent.py x"), timeout_s=600)
        assert res["is_error"] and "limit here is 1s" in res["content"] and "background=true" in res["content"]
        desc = next(s for s in rt.tool_specs() if s["name"] == "run_command")["description"]
        assert "180s" in desc and "background=true" in desc and "detached" in desc
        await org.stop()
    run(go())


def test_finish_is_refused_once_while_a_job_runs(tmp_path):
    async def go():
        org, _, _, rt = await _setup(tmp_path)
        await _start(rt, _py("parent.py ticks"))
        first = await _call(rt, "finish", result="Done.")
        assert first["is_error"] and "Still running" in first["content"] and rt._finish is None
        second = await _call(rt, "finish", result="Done.")
        assert not second["is_error"] and rt._finish == ("Done.", True)
        await org.stop()
    run(go())


def test_approval_covers_background_and_always_is_separate(tmp_path):
    async def go():
        org, _, _, rt = await _setup(tmp_path, gated=("shell",))
        job = asyncio.ensure_future(_call(rt, "run_command", command="echo hi", background=True))
        assert await wait_for(lambda: any(q.gated_tool for q in org.questions.values()), timeout=20)
        q = next(q for q in org.questions.values() if q.gated_tool)
        assert "background" in q.text and not rt.jobs
        org.answer(q.id, by="human", answer="B: Deny")
        assert (await job)["is_error"] and not rt.jobs
        await org.stop()
    run(go())
    key = lambda **a: gates.action_key("run_command", {"command": "echo hi", **a})   # noqa: E731
    assert key() == key(background=False) == key(background="false") != key(background=True)


def test_started_with_a_hidden_console_on_windows(tmp_path, monkeypatch):
    async def go():
        org, _, _, rt = await _setup(tmp_path)
        seen = {}

        async def fake(command, **kw):
            seen.update(kw)
            raise OSError("not started")
        monkeypatch.setattr(asyncio, "create_subprocess_shell", fake)
        for windows in (True, False):
            seen.clear()
            monkeypatch.setattr(workspace, "IS_WINDOWS", windows)
            monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
            monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
            await _call(rt, "run_command", command="echo", background=True)
            if windows:
                assert seen["creationflags"] == 0x08000200 and not seen["creationflags"] & 0x8
            else:
                assert seen["start_new_session"] and "creationflags" not in seen
        await org.stop()
    run(go())


def test_only_workers_get_it(tmp_path):
    cfg = make_cfg(tmp_path)
    assert {"run_command", "command_status"} <= {t.name for t in tools_for("worker", cfg)}
    for kind, tag in (("leader", ""), ("leader", "comms")):
        assert not {"run_command", "command_status"} & {t.name for t in tools_for(kind, cfg, tag)}


LAUNCHER = """import subprocess, sys
subprocess.Popen([sys.executable, "ticker.py", sys.argv[1]], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
"""


def test_what_a_launcher_left_running_ends_with_the_task(tmp_path):
    async def go():
        org, ceo, w, rt = await _setup(tmp_path)
        (org.root / "launch.py").write_text(LAUNCHER)
        job = await _start(rt, _py("launch.py ticks"))
        assert await wait_for(lambda: job.proc.returncode is not None and (org.root / "ticks").exists(), timeout=20)
        assert await _ticking(org) and job.running(), "the launcher is gone and its child works on: the job isn't over"
        rt.end_jobs()
        await _all_ended(org, job)
        await org.stop()
    run(go())


def test_what_a_launcher_left_running_counts_and_meets_the_deadline(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(workspace, "JOB_MAX_S", 6)
        monkeypatch.setattr(workspace, "MAX_JOBS", 1)
        monkeypatch.setattr(workspace, "STATUS_WAIT_S", 0.1)
        org, ceo, w, rt = await _setup(tmp_path)
        (org.root / "launch.py").write_text(LAUNCHER)
        job = await _start(rt, _py("launch.py ticks"))
        assert await wait_for(lambda: job.proc.returncode is not None and (org.root / "ticks").exists(), timeout=5)
        assert "running" in (await _call(rt, "command_status", job=job.id))["content"]
        assert "already running" in (await _call(rt, "run_command", command="echo hi", background=True))["content"]
        assert "Still running" in (await _call(rt, "finish", result="done"))["content"]
        await _all_ended(org, job)
        assert "over the 6s limit" in (await _call(rt, "command_status", job=job.id))["content"]
        await org.stop()
    run(go())


@pytest.mark.skipif(os.name != "nt", reason="Windows ends a job object with its owner")
def test_nothing_outlives_a_workforce_that_crashed(tmp_path):
    (tmp_path / "ticker.py").write_text(TICKER)
    owner = ("import subprocess, sys, time; from workforce import winjob; "
             "p = subprocess.Popen([sys.executable, 'ticker.py', 'ticks']); assert winjob.hold(p.pid); time.sleep(60)")
    here = str(Path(__file__).resolve().parents[1])
    p = subprocess.Popen([sys.executable, "-c", owner], cwd=tmp_path, env={**os.environ, "PYTHONPATH": here},
                         creationflags=subprocess.CREATE_NO_WINDOW)
    ticks = tmp_path / "ticks"
    try:
        end = time.time() + 20
        while not ticks.exists() and time.time() < end:
            time.sleep(0.05)
        assert ticks.exists()
        time.sleep(0.3)      # it is held right after it starts
    finally:
        # not taskkill /T: only the owner dies, as in a crash. A venv's python.exe is a launcher, which takes its child along.
        p.kill()
        p.wait()
    time.sleep(1)
    size = ticks.stat().st_size
    time.sleep(0.5)
    assert ticks.stat().st_size == size, "still running after its owner died"


def test_looking_through_the_workspace_before_a_task_holds_nobody_up(tmp_path, monkeypatch):
    """It can take seconds in a big workspace: it runs beside the loop, once, before the task starts."""
    import sys
    import threading

    from conftest import make_cfg, run, wait_for

    from workforce import guardrails
    from workforce.org import Org

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        seen, real = [], guardrails.walk_customer_files

        def walk(*a):
            if sys._getframe(1).f_code.co_name == "snapshot_start":      # not the check at the end: a quick task gets there too
                seen.append(threading.current_thread() is threading.main_thread())
            return real(*a)
        monkeypatch.setattr(guardrails, "walk_customer_files", walk)
        w = org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=org.top_leaders()[0].id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="Note", instructions="Write a note")
        assert await wait_for(lambda: t.first_started_ts)
        assert seen == [False]
        await org.stop()
    run(go())


@pytest.mark.parametrize("background", [False, True])
def test_a_command_of_several_lines_is_never_half_run(tmp_path, background):
    async def go():
        org, ceo, w, rt = await _setup(tmp_path)
        args = {"command": "echo one>first.txt\necho two>second.txt", "background": background}
        r = await rt.exec_tool(ToolCall("c", "run_command", args))
        if os.name == "nt":           # cmd.exe stops at the line break and says all went well
            assert r["is_error"] and "Nothing was run" in r["content"] and not (org.root / "first.txt").exists()
        else:
            assert not r["is_error"]
        for n, start in enumerate(("\n", "\r\n", "  ")):     # around the command they do no harm
            r = await rt.exec_tool(ToolCall("d", "run_command", {**args, "command": f"{start}echo x>third{n}.txt\n"}))
            assert not r["is_error"] and await wait_for(lambda: (org.root / f"third{n}.txt").exists(), timeout=10)
        if os.name == "nt":
            assert (await rt.exec_tool(ToolCall("e", "run_command", {**args, "command": "echo a\recho b"})))["is_error"]
        await org.stop()
    run(go())


def test_a_huge_output_keeps_its_start_and_no_half_key(tmp_path, monkeypatch):
    seen = []
    from workforce import runtime
    real = runtime.redact
    monkeypatch.setattr(runtime, "redact", lambda s: seen.append(len(s)) or real(s))

    async def go():
        org, ceo, w, rt = await _setup(tmp_path)
        (org.root / "big.py").write_text("print('first line'); print(('x' * 99 + chr(10)) * 60000)")
        r = await rt.exec_tool(ToolCall("c", "run_command", {"command": f'"{sys.executable}" big.py'}))
        assert r["content"].startswith("exit code 0 (6 MB of output, only the start is kept)\nfirst line")
        assert "[truncated" in r["content"] and len(r["content"]) < 13000 and max(seen) < 100_000
        key, most = "sk-ant-" + "a1B2" * 10, int(org.cfg["limits"]["tool_output_chars"])
        for at in (most - 20, most + 50_000 - 20):       # over the cut that's shown, and over the one that's searched
            (org.root / "keys.txt").write_text("y" * at + " " + key + " " + "z" * 90_000)
            r = await rt.exec_tool(ToolCall(f"k{at}", "run_command", {"command": f'"{sys.executable}" -c "print(open(\'keys.txt\').read())"'}))
            assert not r["is_error"] and "sk-ant-" not in r["content"]
        # Allowed to see more than what's kept, and a "key" longer than all that's searched: the first line stays.
        org.cfg["limits"]["tool_output_chars"] = 1_050_000
        (org.root / "keys.txt").write_text("y" * (workspace.MAX_OUTPUT - 21) + " " + key + "z " * 90_000)
        r = await rt.exec_tool(ToolCall("e", "run_command", {"command": f'"{sys.executable}" -c "print(open(\'keys.txt\').read())"'}))
        assert "sk-ant-" not in r["content"] and len(r["content"]) > 900_000
        org.cfg["limits"]["tool_output_chars"] = most
        (org.root / "keys.txt").write_text("useful line\nsk-ant-" + "a1B2" * 20_000)
        r = await rt.exec_tool(ToolCall("f", "run_command", {"command": f'"{sys.executable}" -c "print(open(\'keys.txt\').read())"'}))
        assert "useful line" in r["content"] and "[REDACTED]" in r["content"] and "a1B2" not in r["content"]
        # The end of a background command's log starts anywhere, also in the middle of a key.
        (org.root / "tail.py").write_text(f"print({key!r} + ' ' + 'z' * 1985)")
        job = (await rt.exec_tool(ToolCall("g", "run_command", {"command": f'"{sys.executable}" tail.py', "background": True})))["content"].split()[1]
        r = await rt.exec_tool(ToolCall("h", "command_status", {"job": job}))
        assert "zzz" in r["content"] and "a1B2" not in r["content"]
        (org.root / "tail.py").write_text(f"print({key!r} + ' ' + ('sk-ant-' + 'b' * 90 + ' ') * 122, end='')")     # 12,004 bytes
        job = (await rt.exec_tool(ToolCall("i", "run_command", {"command": f'"{sys.executable}" tail.py', "background": True})))["content"].split()[1]
        r = await rt.exec_tool(ToolCall("j", "command_status", {"job": job}))
        assert "[REDACTED]" in r["content"] and "a1B2" not in r["content"]
        await org.stop()
    run(go())


def test_looking_again_while_a_background_command_runs_isnt_a_loop(tmp_path):
    async def go():
        org, ceo, w, rt = await _setup(tmp_path)
        started = (await rt.exec_tool(ToolCall("s", "run_command", {"command": f'"{sys.executable}" ticker.py ticks.txt', "background": True})))["content"]
        look = lambda n: rt.exec_tool(ToolCall(f"l{n}", "read_file", {"path": "parent.py"}))       # noqa: E731
        for n in range(6):
            r = await look(n)
        assert not w.stuck and "times in a row" not in r["content"]
        job = started.split()[1]
        for n in range(5):
            r = await rt.exec_tool(ToolCall(f"g{n}", "run_command", {"command": f"echo looking at {job}"}))
        assert not w.stuck and "times in a row" not in r["content"], "a command that names the running one"
        for n in range(3):
            r = await rt.exec_tool(ToolCall(f"w{n}", "write_file", {"path": "same.md", "content": "same"}))
        assert w.stuck and "times in a row" in r["content"], "doing something again and again is still a loop"
        await rt.exec_tool(ToolCall("e", "command_status", {"job": job, "stop": True}))
        for n in range(6, 10):
            r = await look(n)
        assert w.stuck and "times in a row" in r["content"], "nothing runs any more: now it's a loop"
        await org.stop()
    run(go())
