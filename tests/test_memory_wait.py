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
                                          ({"ram_free": 9, "commit_free": 20}, 5), ({"ram_free": 40, "commit_free": 9, "commit_total": 70}, 1),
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
    """31 GB of memory. Windows promises 70 GB, and made its page file bigger with less than 9% of that left, never with more."""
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
        self.grown += self.read()["commit_free"] < 6.3


def test_thirty_staff_whose_programs_grow_never_make_the_page_file_bigger(tmp_path, monkeypatch):
    """Jan 2: eight businesses, thirty engineers, and one in six ran commands of 1.7 GB some minutes later."""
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
                    pc.start(who, 0.3, 1.7 if i % 6 == 0 else 0.3, 120 + 40 * (i % 9))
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
            assert len(pool.engineers) <= 30
            for who in staff:
                if pool.may_start_run(who) and who not in pc.programs:
                    pc.start(who)
        assert not pc.grown
    run(go())


def test_no_flip_flop_around_the_limit(tmp_path, monkeypatch):
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pc = Computer(monkeypatch, pool, others=60.5)
        await pool.sample_memory()
        a, b, c = person(), person(), person()
        assert pool.may_start_run(a)
        pool.next_run = 0
        assert pool.may_start_run(b)
        pc.start(a), pc.start(b)
        assert not pool.may_start_run(c)
        for others, goes in ((59.6, False), (59, True)):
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
            pool._learn(compute.MemoryUse(1, kind=kind, peak=peak, total=peak, looks=1))
    learn("engineer", .4, .4, .4, .4, 30)
    assert pool._size("engineer") == 0.5, "too few to tell"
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


def test_an_engineer_counts_for_the_average_and_a_card_job_for_its_highest(tmp_path):
    pool = ComputePool(make_cfg(tmp_path))
    for kind, uses in (("engineer", (.2, .2, .2, 1.4)), ("gpu", (1, 9))):
        u = compute.MemoryUse(1, kind=kind)
        for gb in uses:
            u.used = lambda: gb
            u.look()
        pool._learn(u)
    assert list(pool.peaks["engineer"]) == [0.5] and list(pool.peaks["gpu"]) == [9]


def _card(pool):
    async def none(hosts):
        return set()
    pool._picture_ids = none


def test_engineers_who_waited_get_in_between_two_videos(tmp_path, monkeypatch):
    async def go():
        pool, free, said, order = ComputePool(make_cfg(tmp_path)), [3.0], [], []
        now = [1000.0]
        monkeypatch.setattr(compute, "time", Fields(monotonic=lambda: now[0], time=lambda: 1.8e9 + now[0]))
        _card(pool)
        pool.resource_probe = lambda: {"ram_free": free[0], "ram_total": 33}
        await look(pool)
        staff = [person() for _ in range(6)]
        assert pool.may_start_run(staff[0])
        over = asyncio.Event()

        async def video(name):
            async with pool.command_turn(name, said.append):
                order.append(name)
                await over.wait()

        def ask():
            return [pool.may_start_run(x) for x in staff[1:] if x not in pool.engineers]
        free[0] = 30
        await look(pool)
        first = asyncio.create_task(video("one"))
        assert await wait_for(lambda: order == ["one"])
        free[0] = 3.0
        await look(pool)
        assert not any(ask())
        now[0] += compute.FAIR_S
        assert not any(ask())
        second = asyncio.create_task(video("two"))
        free[0] = 30
        await look(pool)
        over.set()
        await first
        over.clear()
        assert await wait_for(lambda: compute.FAIR_TEXT in said) and order == ["one"]
        for _ in range(compute.FAIR_STARTS):
            assert sum(ask()) == 1
            now[0] += compute.RUN_GAP_S
        assert await wait_for(lambda: order == ["one", "two"], 8)
        over.set()
        await second
        assert not pool.parked and pool.hold_since is None
    run(go())


def test_the_card_waits_for_engineers_only_a_few_minutes_and_not_again_soon(tmp_path, monkeypatch):
    pool, now, who = ComputePool(make_cfg(tmp_path)), [1000.0], person()
    monkeypatch.setattr(compute, "time", Fields(monotonic=lambda: now[0], time=lambda: 1.8e9 + now[0]))

    def after(s):
        now[0] += s
        pool.memory_waiters[who] = now[0]
        return pool._engineers_turn()
    pool.waiting_since[who] = now[0]
    assert not after(compute.FAIR_S - 1)
    assert after(1) and after(compute.FAIR_HOLD_S - 1)
    assert not after(1), "no room for them either: the card goes on"
    assert not after(compute.FAIR_EVERY_S - 1)
    assert after(1)
    now[0] += compute.LINE_S + 1          # nobody asks any more
    assert not pool._engineers_turn()


def test_room_that_comes_free_goes_to_a_waiting_video_but_not_for_ever(tmp_path, monkeypatch):
    async def go():
        pool, now = ComputePool(make_cfg(tmp_path)), [1000.0]
        monkeypatch.setattr(compute, "time", Fields(monotonic=lambda: now[0], time=lambda: 1.8e9 + now[0]))
        pool.resource_probe = lambda: {"ram_free": 10, "ram_total": 33}
        await look(pool)
        assert resource_guard.room(pool.resources) == 10
        pool.parked["video"], pool.parked_gb["video"] = now[0] - 3000, (9.5, now[0])      # it stood in the card's line before
        less = compute.BURST_GB
        assert pool._coming(True) == less
        now[0] += compute.CLAIM_AFTER_S
        assert pool._coming(True) == 9.5 + less and pool._coming(False) == 0
        now[0] += compute.CLAIM_S
        assert pool._coming(True) == less
        now[0] += compute.FAIR_EVERY_S
        assert pool._coming(True) == 9.5 + less, "and another time later"
        pool.parked_gb["video"] = 10.5, now[0] - compute.CLAIM_AFTER_S
        assert pool._coming(True) == 10.5 + less, "too big to fit, but it will go alone: not on top of many engineers"
        pool.resource_probe = lambda: {"ram_free": 2, "ram_total": 33}
        await look(pool)
        assert pool._coming(True) == less, "it couldn't go even without engineers"
    run(go())


def test_what_a_video_takes_in_comfyui_counts_for_the_next_one(tmp_path, monkeypatch):
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        _card(pool)
        holds = [4.0]

        async def watch():
            pool.comfy_gb = holds[0]
            pool.comfy_least = min(holds[0], pool.comfy_least or 99)
        pool._watch_comfy_memory = watch
        async with pool.command_turn("Ann", lambda t: None, job="video") as use:
            use.memory = lambda: 0.5
            holds[0] = 10.5
            await watch()
            await look(pool)
            assert pool.memory_commands[0].seen == 7.0
        assert pool._card_need(("Ann", "video")) == (7.0, 6.5, True), "its model is still loaded: only half a GB more"
        holds[0] = 4.0
        await watch()
        assert pool._card_need(("Ann", "video")) == (7.0, 0.0, True)
        assert pool._card_need(("Ann", "picture")) == pool._card_need(("Ben", "video")) == (6.0, 0.0, False)
    run(go())


@pytest.mark.parametrize("others, least", [(45, 9), (49, 3)])
def test_engineers_work_beside_videos_made_back_to_back(tmp_path, monkeypatch, others, least):
    """Jan 2, 03:34: one 10.5 GB video after another. Here each begins a minute after the last, and keeps 8 GB between."""
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pc = Computer(monkeypatch, pool, others=others + 10.5)
        await pool.sample_memory()
        staff, began, counts = [person() for _ in range(200)], {}, []
        for step in range(1800):
            second = step * 5
            pc.others = others + (8 if second % 960 < 60 else 10.5)
            for i, who in enumerate(staff):
                if second < i * 60:
                    break
                if who in pc.programs and pc.now - pc.programs[who][0] > 700 + 37 * (i % 13):
                    del pc.programs[who]
                    pool.run_over(who)
                elif who not in began and pool.may_start_run(who):
                    began[who] = i
                    pc.start(who, 0.3, 0.9 if i % 6 == 0 else 0.35, 200)
            if second > 1500 and second % 960 >= 60:
                counts.append(len(pc.programs))
            await pc.tick()
            assert pc.read()["commit_free"] > 6.0, "Windows made its page file bigger from 91% on"
        assert sorted(counts)[len(counts) // 10] >= least
    run(go())


def test_a_small_job_after_a_big_one_isnt_refused(tmp_path):
    """Size belongs to the job. A job without a name may go after ten minutes, with the usual size."""
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pool.card_jobs = {("Ann", "video"): [(10.5, 0.0)], ("Ann", ""): [(10.5, 0.0)], ("Ann", "mixed"): [(0.5, 0.0), (10.5, 0.0)]}
        pool.resource_probe = lambda: {"ram_free": 9, "ram_total": 33}
        await look(pool)
        late = compute.PATIENCE_S
        assert pool._card_room(late, ("Ann", "small"))
        assert not pool._card_room(0, ("Ann", "")) and pool._card_room(late, ("Ann", ""))
        assert not pool._card_room(0, ("Ann", "mixed")) and pool._card_room(late, ("Ann", "mixed"))
        assert not pool._card_room(0, ("Ann", "video")) and pool._card_room(late, ("Ann", "video")), "won't fit anyway: its turn"
        pool.engineers = {person(): compute.MemoryUse(0.5, seen=3.0, started=-1e9) for _ in range(2)}
        assert not pool._card_room(late, ("Ann", "video")), "fits once the engineers are done"
        assert pool._card_room(compute.ANYWAY_S, ("Ann", "video")), "but not for ever"
    run(go())


def test_a_job_is_known_by_its_script():
    label = resource_guard.job_label
    assert label("python -B video/make.py --one a") == label('"C:\\Program Files\\Python\\python.exe" X:\\w\\video\\make.py --one b') != ""
    assert label("python video/other.py") != label("python video/make.py")
    assert label("ffmpeg -i a.mp4 b.mp4") == label("/usr/bin/ffmpeg -i c.mp4") != ""
    assert label("python -c 1") == label("") == ""


def test_a_page_file_that_grew_is_no_room_and_a_restart_remembers(tmp_path, monkeypatch):
    monkeypatch.setattr(compute, "_reload_note", lambda: str(tmp_path / "note.json"))
    cfg = {**make_cfg(tmp_path), "mock_mode": False}

    async def read(pool, free, total, boot=5000):
        pool.resource_probe = lambda: {"ram_free": 20, "commit_free": free, "commit_total": total, "boot": boot}
        await look(pool)
        return resource_guard.room(pool.resources)

    async def go():
        pool = ComputePool(cfg)
        assert await read(pool, 20, 70) == 13
        assert await read(pool, 15, 75) == 3, "the 5 GB more are no room"
        assert await read(pool, 25, 55) == 19.5, "Windows made it smaller: that counts"
        assert await read(pool, 20, 70) == 13, "and as big as before again"
        again = ComputePool(cfg)
        assert await read(again, 15, 75, 5003) == 3, "Workforce restarted"
        other = ComputePool(cfg)
        assert await read(other, 20, 75, 90000) == 12.5, "the computer restarted"
    run(go())


def test_a_page_file_that_may_have_grown_already_is_no_measure(tmp_path):
    """Workforce starts while memory is short: the smallest limit counts until there was a calm moment."""
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        for free, total, counts in (8, 75, 75), (8, 70, 70), (9, 75, 70), (25, 68, 68), (20, 75, 68):
            pool.resource_probe = lambda: {"ram_free": 20, "commit_free": free, "commit_total": total}
            await look(pool)
            assert pool.resources["commit_total"] == counts
    run(go())


@pytest.mark.parametrize("others", [54, 58])
def test_videos_go_on_when_the_owners_programs_take_most_of_the_memory(tmp_path, monkeypatch, others):
    """A video that can't fit even alone still gets its turn, and engineers theirs."""
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pc = Computer(monkeypatch, pool, others=others)
        pool.card_jobs = {("Ann", "video"): [(10.5, 0.0)] * 3}
        staff, began, videos, asked, ends = [person() for _ in range(200)], {}, [], 1000, 0
        while pc.now < 1000 + 9000:
            for who in [w for w in pc.programs if pc.now - began[w] > 900]:
                del pc.programs[who]
                pool.run_over(who)
            if ends and pc.now >= ends:
                ends, asked, pc.others, pool.memory_commands = 0, pc.now, others, []
            pool.parked, pool.parked_gb = ({}, {}) if ends else ({"Ann": asked}, {"Ann": (10.5, asked)})     # as command_turn does
            if not ends and pool._card_room(pc.now - asked, ("Ann", "video")):
                videos.append(pc.now)
                ends, pc.others, pool.memory_commands = pc.now + 960, others + 10.5, [compute.MemoryUse(10.5, seen=10.5)]
            for who in [w for w in staff if w not in began][:int((pc.now - 1000) // 75) + 1 - len(began)]:
                if pool.may_start_run(who):
                    began[who] = pc.now
                    pc.start(who, 0.3, 0.3)
            await pc.tick()
        assert len(videos) >= 5 and len(began) >= 10
    run(go())


def test_engineers_leave_room_for_the_bursts_that_were_measured(tmp_path):
    pool = ComputePool(make_cfg(tmp_path))
    pool.engineers = {person(): compute.MemoryUse(0.5, seen=0.5, started=-1e9) for _ in range(4)}
    assert pool._burst() == pytest.approx(2 * compute.BURST_GB) == pytest.approx(pool._coming(False))
    pool.peaks["engineer"].extend([.4] * 10)
    pool.tops.extend([1.4] * 9 + [30])
    assert pool._burst() == pytest.approx(2 * (1.51 - .4))


@pytest.mark.parametrize("others", [45, 47, 49])
def test_the_bursts_measured_that_night_dont_make_the_page_file_grow_and_grow(tmp_path, monkeypatch, others):
    """Each engineer's commands take their peak for two minutes in every eight, beside a video."""
    peaks = [1.22, 1.35, 2.55, 1.66, .76, .18, 1.71, 1.11, .83, 1.35, .98, 1.51, .07, 1.05, .27, .8, 1.19, 1.62]

    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pc = Computer(monkeypatch, pool, others=others + 10.5)
        limit, staff, began = [70], [person() for _ in range(150)], {}

        def used(who):
            i = began[who]
            return max(.25, peaks[i % 18]) if (pc.now - pc.programs[who][0] + 173 * i) % 480 < 120 else .25
        pc.used = used

        def read():
            total = pc.others + sum(map(used, pc.programs))
            while limit[0] - total < .09 * limit[0]:
                limit[0] += 1               # what Windows does; and it reads as free
            return {"ram_total": 33, "ram_free": max(0.0, 33 - total * .35), "commit_total": limit[0], "commit_free": limit[0] - total}
        pc.read = pool.resource_probe = read
        await pool.sample_memory()
        for step in range(1500):
            second = step * 6
            for i, who in enumerate(staff):
                if second < i * 60:
                    break
                if who in pc.programs and pc.now - pc.programs[who][0] > 600 + 37 * (i % 17):
                    del pc.programs[who]
                    pool.run_over(who)
                elif who not in began and pool.may_start_run(who):
                    began[who] = i
                    pc.start(who)
            await pc.tick(6)
        # Three that happen to peak together can still cost a step or two. It no longer feeds itself: it was 74 to 78.
        assert limit[0] <= 72 and len(began) >= 25
    run(go())
