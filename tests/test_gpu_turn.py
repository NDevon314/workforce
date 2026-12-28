"""Local synthetic GPU contenders. No models, servers or business files needed."""
import asyncio
import os
import sys
from types import SimpleNamespace

import pytest
from conftest import run, wait_for
from workforce.compute import ComputePool
from workforce.gpu_turn import cli_turns
from workforce.tools import workspace


def fixture(tmp_path):
    cfg = {"mock_mode": True, "tools": {"shell_timeout_s": 30},
           "gpu": {"watch_s": 0}, "comfyui": {"url": "http://127.0.0.1:8188"},
           "ollama": {"url": "http://127.0.0.1:11434"}}
    pool = ComputePool(cfg)
    notes = []
    rt = SimpleNamespace(org=SimpleNamespace(compute=pool, root=tmp_path), agent=SimpleNamespace(name="test"),
                         jobs={}, cfg=cfg, note_wait=notes.append, note_activity=notes.append,
                         attach_process=lambda p: None)
    rt.touch = lambda: notes.append(rt.agent.activity)
    return rt, pool, notes


def test_command_orders_jobs_and_ignores_later_external_jobs(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        ids = {"first"}
        async def external(hosts):
            return ids.copy()
        pool._picture_ids = external
        order = []
        async def take():
            async with pool.command_turn("A", notes.append):
                order.append("A")
                await asyncio.sleep(.05)
        async def picture():
            async with pool.use("comfyui"):
                order.append("picture")
        async with pool.use("comfyui"):
            a = asyncio.create_task(take())
            assert await wait_for(lambda: notes)
            b = asyncio.create_task(picture())
            ids.clear()
            ids.add("later")
            await asyncio.sleep(.05)
            assert not order
        await asyncio.wait_for(asyncio.gather(a, b), 6)
        assert order == ["A", "picture"]
        assert not pool.leases["local"].turns
    run(go())


def test_wait_cancel_and_failure_release_turn(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        async def external(hosts):
            return set()
        pool._picture_ids = external
        async with pool.command_turn("A", notes.append):
            waiter = asyncio.create_task(pool.command_turn("B", notes.append).__aenter__())
            assert await wait_for(lambda: notes)
            assert notes[-1] == "Waiting for GPU turn (A has the card, 0 others first, 0 min so far)"
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
        cmd = f'"{sys.executable}" -c "raise SystemExit(3)"'
        assert "exit code 3" in await workspace.run_command(rt, {"command":cmd, "gpu":True})
        assert "15 min" in notes[-1]
        assert not pool.leases["local"].turns
        with pytest.raises(workspace.ToolError):
            await workspace.run_command(rt, {"command":cmd, "gpu_minutes":61})
        await workspace.run_command(rt, {"command":cmd, "gpu_minutes":1, "background":True})
        await asyncio.wait_for(next(iter(rt.jobs.values())).watcher, 8)
        assert not pool.leases["local"].turns
    run(go())


def test_cli_turn_ends_with_child(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        async def external(hosts):
            return set()
        pool._picture_ids = external
        env = dict(os.environ)
        async with cli_turns(rt, env):
            proc = await asyncio.create_subprocess_exec(sys.executable, env["WF_GPU_HELPER"], "1", sys.executable,
                                                        "-c", "raise SystemExit(7)", env=env, cwd=tmp_path)
            assert await asyncio.wait_for(proc.wait(), 8) == 7
            assert await wait_for(lambda: not pool.leases["local"].turns)
        assert "1 min" in notes[-1]
    run(go())


def test_cli_task_stop_ends_child_and_releases(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        async def external(hosts):
            return set()
        pool._picture_ids = external
        env = dict(os.environ)
        async with cli_turns(rt, env):
            child = "import time,pathlib; pathlib.Path('started').touch(); time.sleep(2); pathlib.Path('late').touch()"
            proc = await asyncio.create_subprocess_exec(sys.executable, env["WF_GPU_HELPER"], "1", sys.executable,
                                                        "-c", child, env=env, cwd=tmp_path)
            assert await wait_for(lambda: (tmp_path / "started").exists())
            assert pool.leases["local"].command
        assert await asyncio.wait_for(proc.wait(), 6) != 0
        assert not pool.leases["local"].turns
        await asyncio.sleep(2.1)
        assert not (tmp_path / "late").exists()
    run(go())


def test_gpu_shell_timeout_releases(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        async def external(hosts):
            return set()
        pool._picture_ids = external
        rt.kill_process = lambda: None
        with pytest.raises(workspace.ToolError, match="timed out"):
            await workspace.run_command(rt, dict(gpu=True, timeout_s=1,
                                                  command=f'"{sys.executable}" -c "import time;time.sleep(5)"'))
        assert not pool.leases["local"].turns
    run(go())


def test_reservation_precedes_command_and_queued_cli_can_stop(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        async def external(hosts):
            return set()
        pool._picture_ids = external
        pool.reserve(1, "owner")
        env = dict(os.environ)
        async with cli_turns(rt, env):
            proc = await asyncio.create_subprocess_exec(sys.executable, env["WF_GPU_HELPER"], "1", sys.executable,
                                                        "-c", "raise SystemExit(0)", env=env, cwd=tmp_path)
            assert await wait_for(lambda: notes)
            assert not pool.leases["local"].command and proc.returncode is None
        assert await asyncio.wait_for(proc.wait(), 5) != 0
        assert not pool.leases["local"].turns and pool.reserved()
    run(go())


def test_stop_before_watcher_starts(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        async def empty(hosts):
            return set()
        pool._picture_ids = empty
        cmd = f'"{sys.executable}" -c "import time; time.sleep(5)"'
        await workspace.run_command(rt, dict(gpu=True, background=True, command=cmd))
        job = next(iter(rt.jobs.values()))
        job.watcher.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job.watcher
        assert await wait_for(lambda: not pool.leases["local"].turns)
        assert job.ended and not pool.leases["local"].command
        await asyncio.wait_for(job.proc.wait(), 4)
    run(go())


def test_model_after_command_frees_comfyui(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        async def empty(hosts):
            return set()
        async def clear(group, work, on_wait):
            notes.append(work)
        pool._picture_ids = empty
        pool._clear = clear
        async with pool.command_turn("Example", notes.append):
            pass
        async with pool.use("ollama"):
            assert "free" in notes
    run(go())


def test_slow_queue_poll_keeps_earlier_picture(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        polls = []
        async def poll(hosts):
            polls.append(1)
            if len(polls) == 2:
                raise RuntimeError("timed out")
            return {"first"} if len(polls) <= 3 else {"later"}
        pool._poll_pictures = poll
        async def take():
            async with pool.command_turn("Example", notes.append):
                assert len(polls) == 4
        task = asyncio.create_task(take())
        for n in (1, 2):
            assert await wait_for(lambda: len(notes) >= n)
            async with pool._cond:
                pool._cond.notify_all()
        await asyncio.wait_for(task, 5)
    run(go())


def test_double_cancel_while_condition_busy(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        async def empty(hosts):
            return set()
        pool._picture_ids = empty
        started = asyncio.Event()
        async def use():
            async with pool.command_turn("test", notes.append):
                started.set()
                await asyncio.Future()
        task = asyncio.create_task(use())
        await started.wait()
        async with pool._cond:
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            g = pool.leases["local"]
            assert not g.turns and not g.command and not g.holders
    run(go())

@pytest.mark.parametrize("queued", [False, True])
def test_background_helper_keeps_worker_queue_state(tmp_path, queued):
    from workforce.runtime import BaseRuntime

    async def go():
        rt, pool, notes = fixture(tmp_path)
        rt.queued = queued
        rt.org.touch = lambda agent: notes.append(agent.activity)
        rt.note_wait = lambda text: BaseRuntime.note_wait(rt, text)

        async def external(hosts):
            return set()
        pool._picture_ids = external
        pool.reserve(1, "owner")
        env = {}
        async with cli_turns(rt, env):
            port, token = env["WF_GPU_TURN"].split()
            reader, writer = await asyncio.open_connection("127.0.0.1", int(port))
            try:
                writer.write(f"{token} 1\n".encode())
                await writer.drain()
                assert await wait_for(lambda: notes)
                assert rt.queued is queued
                pool.reserve(0)
                assert await asyncio.wait_for(reader.readline(), 10) == b"ready\n"
                assert rt.queued is queued
            finally:
                writer.close()
                await writer.wait_closed()
        assert rt.queued is queued
    run(go())


def test_a_killed_helper_gives_up_the_card(tmp_path):
    async def go():
        rt, pool, notes = fixture(tmp_path)
        async def external(hosts):
            return set()
        pool._picture_ids = external
        env = dict(os.environ)
        async with cli_turns(rt, env):
            p = await asyncio.create_subprocess_exec(sys.executable, env["WF_GPU_HELPER"], "5", sys.executable, "-c",
                                                     "import time; time.sleep(60)", env=env)
            assert await wait_for(lambda: "local" in pool.leases and pool.leases["local"].command == "test", timeout=15)
            await asyncio.sleep(1)
            p.kill()                       # from outside, as after a crash: the connection is reset, not closed
            await p.wait()
            assert await wait_for(lambda: not pool.leases["local"].turns, timeout=10), "the next in line gets the card"
    run(go())
