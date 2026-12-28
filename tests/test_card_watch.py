"""A job too big for the graphics card is told, and a turn ComfyUI's crash left idle is ended. No real programs."""
import asyncio
import os
import sys

import pytest
from conftest import run, wait_for
from test_gpu_turn import fixture
from workforce import compute
from workforce.gpu_turn import cli_turns
from workforce.tools import workspace


def card(tmp_path, monkeypatch, shared=0.0, busy=0.0, pid=100):
    """A pool whose counters and ComfyUI process are whatever `now` says."""
    rt, pool, notes = fixture(tmp_path)
    now = {"shared": shared, "busy": busy, "pid": pid}
    pool.cfg["gpu"]["host_check_s"] = 30

    async def counters():
        return now["shared"], now["busy"]

    async def listening(port):
        return now["pid"]

    async def queue(hosts):
        return set()
    pool.card_probe, pool.listener_probe, pool._poll_pictures = counters, listening, queue
    monkeypatch.setattr(pool, "_comfy_port", lambda: 8188)
    monkeypatch.setattr(compute, "SPILL_S", 0)
    monkeypatch.setattr(compute, "IDLE_S", 0)
    return rt, pool, now


async def look(pool):
    pool.card_after = 0
    await pool.watch_card()


def test_counters_are_read_from_typeperf():
    text = ('"(PDH-CSV 4.0)","\\\\PC\\GPU Adapter Memory(luid_0x0_0x1_phys_0)\\Shared Usage",'
            '"\\\\PC\\GPU Adapter Memory(luid_0x0_0x2_phys_0)\\Shared Usage",'
            '"\\\\PC\\GPU Adapter Memory(luid_0x0_0x1_phys_0)\\Dedicated Usage",'
            '"\\\\PC\\GPU Adapter Memory(luid_0x0_0x2_phys_0)\\Dedicated Usage",'
            '"\\\\PC\\GPU Engine(pid_1_luid_0x0_0x1_phys_0_eng_0_engtype_3D)\\Utilization Percentage",'
            '"\\\\PC\\GPU Engine(pid_2_luid_0x0_0x1_phys_0_eng_0_engtype_3D)\\Utilization Percentage"\n'
            '"01/01/2000 00:00:00","7500000000","9900000000","12000000000","100000000","30","12"\n')
    assert compute.parse_card_use(text) == (7.5, 42.0)
    assert compute.parse_card_use("") == (None, None)


def test_a_spilling_job_is_told_once_and_not_stopped(tmp_path, monkeypatch):
    async def go():
        _, pool, now = card(tmp_path, monkeypatch, shared=9.2)
        told = []
        async with pool.command_turn("A", lambda t: None, lambda *a: told.append(a)) as use:
            await look(pool)
            await look(pool)
            assert len(told) == 1 and "about 9 GB" in told[0][0] and not use.over.is_set()
        now["shared"] = None
        async with pool.use("comfyui", tell=lambda *a: told.append(a)):
            pool.card_users.append(compute.CardUse(tell=lambda *a: told.append(a)))
            await look(pool)
            await look(pool)
        assert len(told) == 1, "no counter, no note"
    run(go())


@pytest.mark.parametrize("busy, works, ended", [(1.0, 0, True), (80.0, 0, False), (None, 0, False), (1.0, 9, False), (1.0, None, False)])
def test_comfyui_gone_is_said_once_and_only_an_idle_job_and_card_end_the_turn(tmp_path, monkeypatch, busy, works, ended):
    async def go():
        _, pool, now = card(tmp_path, monkeypatch, busy=busy)
        told = []
        async with pool.command_turn("A", lambda t: None, lambda *a: told.append(a)) as use:
            use.comfy, used = 100, [0.0]

            def cpu():
                if works is None:
                    return None
                used[0] += works
                return used[0]
            use.cpu = cpu
            await look(pool)
            assert not told and not use.over.is_set()
            now["pid"] = 0
            await look(pool)
            now["pid"] = 200
            await look(pool)
            assert told == [(compute.COMFY_NOTE, True)]
            assert use.over.is_set() == ended
    run(go())


@pytest.mark.parametrize("background", [False, True])
def test_the_ended_turn_stops_the_command(tmp_path, monkeypatch, background):
    async def go():
        rt, pool, _ = card(tmp_path, monkeypatch)
        rt.card_note = lambda *a: None
        rt.cfg["tools"]["shell_timeout_s"] = 60
        command = f'"{sys.executable}" -c "import time; time.sleep(40)"'
        work = asyncio.create_task(workspace.run_command(rt, {"command": command, "gpu": True, "background": background}))
        assert await wait_for(lambda: pool.card_users and (not background or work.done()))
        await asyncio.sleep(.3)
        pool.card_users[0].why = compute.COMFY_OVER
        pool.card_users[0].over.set()
        if background:
            await work
            job = next(iter(rt.jobs.values()))
            assert await wait_for(lambda: job.ended and not pool.card_users) and compute.COMFY_OVER in job.note
        else:
            with pytest.raises(workspace.ToolError, match="ComfyUI stopped"):
                await asyncio.wait_for(work, 20)
            assert not pool.card_users
    run(go())


def test_the_helper_prints_the_note_and_ends_with_the_turn(tmp_path, monkeypatch):
    async def go():
        rt, pool, now = card(tmp_path, monkeypatch)
        kept, logged, env = [], [], {}
        rt.card_note = kept.append
        rt.org.log = lambda a, kind, text: logged.append(text)
        async with cli_turns(rt, env):
            proc = await asyncio.create_subprocess_exec(
                sys.executable, env["WF_GPU_HELPER"], "5", sys.executable, "-c", "import time; time.sleep(40)",
                env={**os.environ, **env}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            assert await wait_for(lambda: pool.card_users)
            await asyncio.sleep(.5)
            use = pool.card_users[0]
            if sys.platform in ("win32", "linux"):
                assert await wait_for(lambda: use.cpu() is not None), "the helper says how much its job has worked"
            use.comfy, use.cpu = 100, lambda: 1.0
            now["pid"] = 0
            await look(pool)
            await look(pool)
            out, err = await asyncio.wait_for(proc.communicate(), 20)
        assert compute.COMFY_NOTE in out.decode() and compute.COMFY_OVER in out.decode()
        assert "ended this GPU turn" in err.decode() and not kept and logged == [compute.COMFY_NOTE, compute.COMFY_OVER]
        assert not pool.card_users
    run(go())


@pytest.mark.skipif(sys.platform != "win32", reason="job objects are Windows'")
def test_ending_a_turn_also_ends_what_an_exited_launcher_left(tmp_path, monkeypatch):
    async def go():
        rt, pool, _ = card(tmp_path, monkeypatch)
        rt.cfg["tools"]["shell_timeout_s"] = 60
        (tmp_path / "child.py").write_text("import time; time.sleep(40)")
        (tmp_path / "launch.py").write_text("import subprocess, sys\nsubprocess.Popen([sys.executable, sys.argv[1]])")
        command = f'"{sys.executable}" "{tmp_path / "launch.py"}" "{tmp_path / "child.py"}"'
        work = asyncio.create_task(workspace.run_command(rt, {"command": command, "gpu": True}))
        assert await wait_for(lambda: pool.card_users)
        await asyncio.sleep(2)
        assert not work.done() and pool.card_users[0].cpu() is not None
        pool.card_users[0].why = compute.COMFY_OVER
        pool.card_users[0].over.set()
        with pytest.raises(workspace.ToolError, match="ComfyUI stopped"):
            await asyncio.wait_for(work, 10)
        assert not pool.card_users
    run(go())


def test_linux_says_the_same_from_the_drivers_files(tmp_path):
    for n, own, shared, busy in ((0, 100, 9_000_000_000, 90), (1, 12_000_000_000, 7_500_000_000, 42)):
        d = tmp_path / f"card{n}" / "device"
        d.mkdir(parents=True)
        for name, v in (("mem_info_vram_used", own), ("mem_info_gtt_used", shared), ("gpu_busy_percent", busy)):
            (d / name).write_text(f"{v}\n")
    assert compute.linux_card_use(str(tmp_path)) == (7.5, 42.0)
    assert compute.linux_card_use(str(tmp_path / "none")) == (None, None)


@pytest.mark.skipif(sys.platform != "linux", reason="reads Linux's own process list")
def test_linux_finds_who_listens_and_how_much_a_job_worked():
    import socket
    import subprocess

    from workforce import winjob
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        assert compute.linux_listener(port) == os.getpid()
    assert compute.linux_listener(port) == 0
    proc = subprocess.Popen([sys.executable, "-c", "import time\nend = time.time() + 1\nwhile time.time() < end: pass\ntime.sleep(30)"],
                            start_new_session=True)
    try:
        import time
        time.sleep(2.5)
        used = winjob.cpu(None, proc.pid)
        assert used > 0.3 and winjob.cpu(None, proc.pid) - used < 0.1
    finally:
        proc.kill()
        proc.wait()
    assert winjob.cpu(None, proc.pid) is None
