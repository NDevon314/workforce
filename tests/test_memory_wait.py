"""Engineer programs wait while the computer is short of memory."""
import asyncio
import io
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
        free[0] = 8
        await look(pool)
        pool.next_run = 0
        assert pool.may_start_run(third)
        late = person()
        assert pool.may_start_run(late), "nobody waits any more: no gap"
        pool.run_over(late)
        pool.memory_waiters = {a := person(), b := person()}
        pool.next_run = 0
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
                                          ({"ram_free": 9, "commit_free": 20}, 8), ({"ram_free": 1, "pressure": 1}, 8), ({}, 8)])
def test_eight_at_once_start_together_only_with_ample_memory(tmp_path, stats, going):
    async def go():
        pool = ComputePool(make_cfg(tmp_path))
        pool.resource_probe = lambda: stats

        async def ask():
            await pool.sample_memory()
            return pool.may_start_run(person())
        assert sum(await asyncio.gather(*(ask() for _ in range(8)))) == going
        pool.next_run = 0
        assert pool.may_start_run(person()) == (resource_guard.room(stats) is None or resource_guard.room(stats) >= 3)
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
