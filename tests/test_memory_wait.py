"""Engineer programs wait while the computer is short of memory."""
import asyncio
import io
import sys
import time
from types import SimpleNamespace as Fields

import pytest
from conftest import make_cfg, run, wait_for
from workforce import codex_agent, compute, resource_guard, runtime
from workforce.compute import RUN_WAIT_TEXT, ComputePool


def pool_for(tmp_path, free):
    pool = ComputePool(make_cfg(tmp_path))
    pool.resource_probe = lambda: {"ram_free": free[0]}
    return pool


class SimpleNamespace(Fields):
    __hash__ = object.__hash__


def person():
    return SimpleNamespace(paused=False, held=False, queued=False)


async def look(pool, times=1):
    for _ in range(times):
        pool.sample_after = 0      # the next reading is due
        await pool.sample_memory()


def test_one_starts_anyway_and_the_rest_wait_then_go_one_at_a_time(tmp_path):
    async def go():
        free = [0.5]
        pool = pool_for(tmp_path, free)
        await look(pool, 2)
        first, second, third = person(), person(), person()
        assert pool.may_start_run(first), "nothing of Workforce's is going: waiting would be for ever"
        assert not pool.may_start_run(second) and not pool.may_start_run(third)
        first.paused = True
        assert pool.may_start_run(second), "a paused program frees nothing"
        first.paused = False
        free[0] = 20
        await look(pool)
        pool.next_run = 0
        assert pool.may_start_run(third)
        late = person()
        assert pool.may_start_run(late), "nobody waits any more: no gap"
        pool.run_over(late)
        a, b = person(), person()
        pool.memory_waiters = dict.fromkeys((a, b), compute.time.monotonic())
        pool.next_run = 0
        assert not pool.may_start_run(b), "first come, first served"
        assert pool.may_start_run(a) and not pool.may_start_run(b), "not all in the same moment"
        pool.next_run = 0
        assert pool.may_start_run(b) and not pool.memory_waiters
    run(go())


def test_the_wait_shows_in_plain_words_and_ends_by_itself(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "MEMORY_LOOK_S", 0.01)
    monkeypatch.setattr(compute, "RUN_GAP_S", 0)

    async def go():
        free, said = [0.5], []
        pool = pool_for(tmp_path, free)
        await look(pool, 2)
        other = person()
        pool.may_start_run(other)
        agent = Fields(activity="")
        rt = SimpleNamespace(paused=False, held=False, queued=False, agent=agent,
                             org=Fields(compute=pool, log=lambda a, kind, text: said.append(text)))

        def note_wait(text):
            rt.queued, agent.activity = True, text

        async def checkpoint():
            pool.sample_after = 0
        rt.note_wait, rt.checkpoint = note_wait, checkpoint
        rt.memory_allows = lambda: runtime.BaseRuntime.memory_allows(rt)
        waiting = asyncio.create_task(runtime.BaseRuntime.wait_for_memory(rt))
        assert await wait_for(lambda: agent.activity == RUN_WAIT_TEXT) and not waiting.done()
        free[0] = 8
        await asyncio.wait_for(waiting, 5)
        assert rt in pool.engineers and not rt.queued and said == [RUN_WAIT_TEXT + "."]
    run(go())


@pytest.mark.parametrize("stats, going", [({"ram_free": 4}, 1), ({"ram_free": 0.5}, 1), ({"ram_free": 9, "commit_free": 0.2}, 1),
                                          ({"ram_free": 9, "commit_free": 20}, 7), ({"ram_free": 40, "commit_free": 9, "commit_total": 70}, 1),
                                          ({"ram_free": 40, "commit_free": 40}, 8), ({"ram_free": 1, "pressure": 1}, 8), ({}, 8)])
def test_eight_at_once_start_together_only_with_ample_memory(tmp_path, stats, going):
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pool.resource_probe = lambda: stats

        async def ask():
            await pool.sample_memory()
            return pool.may_start_run(person())
        assert sum(await asyncio.gather(*(ask() for _ in range(8)))) == going
    run(go())


def test_programs_that_wait_for_a_picture_dont_let_everyone_in(tmp_path):
    async def go():
        pool = pool_for(tmp_path, [0.5])
        await look(pool)
        started = 0
        for _ in range(8):
            who = person()
            started += pool.may_start_run(who)
            who.queued = True
        assert started == 2, "one may be waiting for something; not all of them"
    run(go())


def test_little_left_to_promise_is_short_of_memory():
    guard = resource_guard.RamPressure()
    for _ in range(2):
        guard.observe({"ram_free": 9, "commit_free": 0.2})
    assert guard.short
    guard.observe({"ram_free": 9, "commit_free": 2})
    assert guard.short
    guard.observe({"ram_free": 9, "commit_free": 5})
    assert not guard.short


def test_linux_memory_is_read(monkeypatch):
    text = "MemTotal:       32000000 kB\nMemFree:          500000 kB\nMemAvailable:    9000000 kB\nHugePages_Total:       0\n"
    monkeypatch.setattr("builtins.open", lambda *a, **k: io.StringIO(text))
    assert resource_guard._linux_memory() == {"ram_free": 9.2, "ram_total": 32.8}


def test_a_stop_during_the_look_gives_the_gpt_turn_back(tmp_path, monkeypatch):
    async def go():
        turns = asyncio.Semaphore(1)
        monkeypatch.setattr(codex_agent, "_turns", lambda cfg: turns)
        monkeypatch.setattr(codex_agent, "may_use_shell", lambda cfg: True)
        monkeypatch.setattr(codex_agent.resume, "drop", lambda *a: None)
        looking = asyncio.Event()

        async def memory_allows():
            looking.set()
            await asyncio.sleep(30)

        async def checkpoint():
            pass
        rt = SimpleNamespace(paused=False, queued=False, cfg={}, checkpoint=checkpoint, memory_allows=memory_allows,
                             org=Fields(local_only=False, compute=pool_for(tmp_path, [8])))
        task = asyncio.create_task(codex_agent.run(rt, Fields(id="t1"), "engineer"))
        await asyncio.wait_for(looking.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not turns.locked()
    run(go())


class Computer:
    """31 GB of memory. Windows promises 70 GB, and makes its page file bigger when less than a tenth of that is left."""
    def __init__(self, monkeypatch, pool, others=48.0):
        self.now, self.others, self.programs, self.grown = 1000.0, others, {}, 0
        monkeypatch.setattr(compute, "time", Fields(monotonic=lambda: self.now, time=lambda: 1.8e9 + self.now))
        self.pool, pool.resource_probe = pool, self.read

    def used(self, who):
        since, small, big, when = self.programs[who]
        return big if self.now - since >= when else small

    def read(self):
        used = self.others + sum(map(self.used, self.programs))
        return {"ram_total": 33, "ram_free": max(0.0, 33 - used * 0.35), "commit_total": 70, "commit_free": 70 - used}

    def start(self, who, small=0.3, big=0.3, when=0):
        who.memory_used = lambda: self.used(who) if who in self.programs else None
        self.pool.engineers[who].used = who.memory_used
        self.programs[who] = (self.now, small, big, when)

    async def tick(self, s=5):
        self.now += s
        await self.pool.sample_memory()
        self.grown += self.read()["commit_free"] < 7


def test_thirty_staff_whose_programs_grow_never_make_the_page_file_bigger(tmp_path, monkeypatch):
    """Jan 2: eight businesses, thirty engineers, and one in six ran commands of 2.5 GB some minutes later."""
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pc = Computer(monkeypatch, pool)
        await pool.sample_memory()
        staff = [person() for _ in range(30)]
        began, most = {}, 0
        for _ in range(3000):
            for i, who in enumerate(staff):
                if who in began and who in pc.programs and pc.now - pc.programs[who][0] > 1200:
                    del pc.programs[who]
                    pool.run_over(who)
                elif who not in began and pool.may_start_run(who):
                    began[who] = i
                    pc.start(who, 0.3, 2.5 if i % 6 == 0 else 0.3, 120 + 40 * (i % 9))
            if pc.now == 1000:
                assert len(began) <= 17, "thirty ask in the same second"
            most = max(most, len(pc.programs))
            if len(began) == 30 and not pc.programs:
                break
            await pc.tick()
        assert list(began.values()) == list(range(30)), "all had their turn, in the order they came"
        assert not pc.grown and most >= 8
        assert not pool.engineers and not pool.memory_waiters
    run(go())


def test_after_a_restart_everyone_asks_at_once_and_only_what_fits_starts(tmp_path, monkeypatch):
    async def go():
        pool = ComputePool(make_cfg(tmp_path))          # knows nothing of the run before
        pc = Computer(monkeypatch, pool, others=52)
        staff = [person() for _ in range(30)]

        async def ask(who):
            await pool.sample_memory()
            return pool.may_start_run(who)
        assert sum(await asyncio.gather(*(ask(w) for w in staff))) == 11
        assert "19 waiting" in pool._line_text()
        for _ in range(100):
            await pc.tick()
            assert len(pool.engineers) <= 15
            for who in staff:
                if pool.may_start_run(who) and who not in pc.programs:
                    pc.start(who)
        assert not pc.grown
    run(go())


def test_no_flip_flop_around_the_limit(tmp_path, monkeypatch):
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pc = Computer(monkeypatch, pool, others=59.5)
        await pool.sample_memory()
        a, b, c = person(), person(), person()
        assert pool.may_start_run(a)
        pool.next_run = 0
        assert pool.may_start_run(b)
        pc.start(a), pc.start(b)
        assert not pool.may_start_run(c)
        for others, goes in ((59, False), (57, True)):
            pc.others = others
            await pc.tick(31)
            assert pool.may_start_run(c) is goes
    run(go())


def test_an_overestimate_is_given_back(tmp_path, monkeypatch):
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pc = Computer(monkeypatch, pool, others=40)
        await pool.sample_memory()
        mem = await pool._memory_turn("a", print, 6)
        assert pool._coming(False) == 6
        mem.used = lambda: 2.5
        await pc.tick(31)
        assert pool._coming(False) == 3.5
        await pc.tick(compute.GROW_S)
        assert pool._coming(False) == 0, "it isn't going to take more by now"
        pool._memory_over("a", mem)
        assert not pool.memory_commands
    run(go())


def test_sizes_are_learned_over_many_runs_and_one_odd_run_hardly_counts(tmp_path, monkeypatch):
    monkeypatch.setattr(compute, "_reload_note", lambda: str(tmp_path / "note.json"))
    cfg = {**make_cfg(tmp_path), "mock_mode": False}
    pool = ComputePool(cfg)

    def learn(kind, *peaks):
        for peak in peaks:
            pool._learn(compute.MemoryUse(1, kind=kind, peak=peak))
    learn("engineer", .4, .4, .4, .4, 30)
    assert pool._size("engineer") == 0.8, "too few to tell"
    learn("engineer", *[.4] * 7)
    assert pool._size("engineer") < 0.6
    learn("gpu", *[3] * 11, 60)
    assert pool._size("gpu") < 4
    again = ComputePool(cfg)
    assert again._size("gpu") == pool._size("gpu") and again._size("engineer") == pool._size("engineer"), "a restart keeps it"


def test_what_was_let_in_counts_no_more_after_a_crash_or_a_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(compute, "MEMORY_LOOK_S", 0.01)

    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pool.resource_probe = lambda: {"ram_free": 10, "ram_total": 33}
        with pytest.raises(ZeroDivisionError):
            async with pool.memory_turn(6, print):
                assert pool._coming(False) == 6
                second = asyncio.create_task(pool.memory_turn(6, lambda t: None).__aenter__())
                assert await wait_for(lambda: pool.memory_waiters)
                second.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await second
                assert not pool.memory_waiters
                1 / 0
        assert not pool.memory_commands and pool._coming(False) == 0
    run(go())


def test_a_job_larger_than_the_computer_is_told_so_at_once(tmp_path):
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pool.resource_probe = lambda: {"ram_free": 25, "ram_total": 33, "commit_free": 30, "commit_total": 70}
        with pytest.raises(RuntimeError, match="40 GB of memory is more than this computer can ever free"):
            async with pool.memory_turn(40, print):
                pass
        assert not pool.memory_waiters
    run(go())


def test_a_large_job_isnt_passed_for_ever_and_a_lone_one_goes_in_the_end(tmp_path, monkeypatch):
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pc = Computer(monkeypatch, pool, others=55)          # room for 8
        await pool.sample_memory()
        pool.memory_waiters["big"] = pc.now
        one, two = person(), person()
        assert pool.may_start_run(one), "nothing was going"
        assert not pool.may_start_run(two), "the large one came first"
        pc.now += compute.LINE_S + 1                         # the large one stopped asking
        pool.next_run = 0
        assert pool.may_start_run(two)
        assert not pool._may_start_command("big", 6.8, True, 60)
        assert pool._may_start_command("big", 6.8, True, compute.PATIENCE_S)
        assert not pool._may_start_command("big", 7.6, True, compute.PATIENCE_S), "never into what makes the page file grow"
    run(go())


def test_a_card_job_without_room_holds_neither_the_card_nor_engineers(tmp_path, monkeypatch):
    monkeypatch.setattr(compute, "MEMORY_LOOK_S", 0.01)

    async def go():
        pool, free, order = ComputePool(make_cfg(tmp_path)), [6.0], []

        async def none(hosts):
            return set()
        pool._picture_ids = none
        pool.resource_probe = lambda: {"ram_free": free[0], "ram_total": 33}
        await pool.sample_memory()
        assert pool.may_start_run(person())

        async def job(name):
            async with pool.command_turn(name, lambda t: None):
                order.append(name)
                await asyncio.sleep(0.05)

        async def picture():
            async with pool.use("comfyui"):
                order.append("picture")
        jobs = []
        for name in "ABC":
            jobs.append(asyncio.create_task(job(name)))
            assert await wait_for(lambda: len(pool.parked) == len(jobs))
        assert not any(g.turns or g.command or g.holders for g in pool.leases.values())
        pool.next_run = 0
        assert pool.may_start_run(person())
        assert "3 waiting" in pool._line_text()
        await asyncio.wait_for(picture(), 2)
        free[0] = 60
        await asyncio.wait_for(asyncio.gather(*jobs), 15)
        assert order == ["picture", "A", "B", "C"], "and the jobs keep their order"
        assert not pool.parked and not pool.memory_commands
        assert not any(g.turns or g.command or g.holders for g in pool.leases.values())
    run(go())


def test_what_comfyui_has_loaded_counts_as_room_for_a_card_job(tmp_path, monkeypatch):
    monkeypatch.setattr(compute, "MEMORY_LOOK_S", 0.01)

    async def go():
        pool, free, said = ComputePool(make_cfg(tmp_path)), [7.0], []

        async def none(hosts):
            return set()

        async def let_go():
            free[0] = 11.0
            return True
        pool._picture_ids, pool._free_comfyui = none, let_go
        pool.resource_probe = lambda: {"ram_free": free[0], "ram_total": 33}
        async with pool.command_turn("A", said.append):
            assert RUN_WAIT_TEXT not in said
    run(asyncio.wait_for(go(), 5))


def test_a_stop_while_a_card_job_waits_for_memory_leaves_nothing_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(compute, "MEMORY_LOOK_S", 0.01)

    async def go():
        pool = ComputePool(make_cfg(tmp_path))

        async def none(hosts):
            return set()
        pool._picture_ids = none
        pool.resource_probe = lambda: {"ram_free": 4, "ram_total": 33}
        job = asyncio.create_task(pool.command_turn("A", lambda t: None).__aenter__())
        assert await wait_for(lambda: pool.parked)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert not pool.parked and not pool.memory_commands and not any(g.turns or g.command for g in pool.leases.values())
    run(go())


def test_a_big_program_starts_when_there_is_room(tmp_path, monkeypatch):
    from workforce.gpu_turn import cli_turns
    monkeypatch.setattr(compute, "MEMORY_LOOK_S", 0.05)

    async def go():
        pool, free = ComputePool(make_cfg(tmp_path)), [5]
        pool.resource_probe = lambda: {"ram_free": free[0], "ram_total": 33}
        rt = SimpleNamespace(agent=Fields(name="x", activity="Working"), touch=lambda: None, org=Fields(compute=pool))
        env = {}

        async def start(gb):
            import os
            return await asyncio.create_subprocess_exec(
                sys.executable, env["WF_GPU_HELPER"], "memory", str(gb), sys.executable, "-c", "print('made it')",
                env={**os.environ, **env}, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        async with cli_turns(rt, env):
            p = await start(4)
            assert await wait_for(lambda: rt.agent.activity == RUN_WAIT_TEXT) and p.returncode is None
            free[0], pool.sample_after = 20, 0
            out, _ = await asyncio.wait_for(p.communicate(), 20)
            assert b"made it" in out and p.returncode == 0 and rt.agent.activity == "Working"
            assert await wait_for(lambda: not pool.memory_commands)
            out, _ = await asyncio.wait_for((p := await start(90)).communicate(), 20)
            assert b"more than this computer can ever free" in out and b"made it" not in out and p.returncode
    run(go())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")
def test_a_jobs_memory_includes_what_it_started():
    import subprocess
    from workforce import winjob
    child = "import time; b = bytearray(30_000_000); time.sleep(20)"
    p = subprocess.Popen([sys.executable, "-c", f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"],
                         creationflags=subprocess.CREATE_NO_WINDOW)
    job = winjob.hold(p.pid)
    try:
        end = time.time() + 15
        while (winjob.memory(job) or 0) < 0.035 and time.time() < end:
            time.sleep(0.1)
        assert 0.035 <= winjob.memory(job) < 1
    finally:
        winjob.end(job)


def test_one_that_never_fits_lets_smaller_work_pass_and_is_told_in_the_end(tmp_path, monkeypatch):
    monkeypatch.setattr(compute, "MEMORY_LOOK_S", 0.01)
    monkeypatch.setattr(compute, "PATIENCE_S", 0.1)
    monkeypatch.setattr(compute, "GIVE_UP_S", 1)
    monkeypatch.setattr(compute, "RUN_GAP_S", 0)

    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pool.resource_probe = lambda: {"ram_free": 9, "ram_total": 33}      # the owner's programs use the rest
        await pool.sample_memory()
        assert pool.may_start_run(person())
        big = asyncio.create_task(pool.memory_turn(20, lambda t: None).__aenter__())
        assert await wait_for(lambda: pool.memory_waiters)
        small = person()
        assert not pool.may_start_run(small)
        assert await wait_for(lambda: pool.may_start_run(small)) and not big.done()
        with pytest.raises(RuntimeError, match="never 20 GB of memory free"):
            await asyncio.wait_for(big, 10)
        assert not pool.memory_waiters and not pool.memory_commands
    run(go())
