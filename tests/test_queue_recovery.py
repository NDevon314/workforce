"""Queued requests can reuse the same model on a machine that returns during a wait."""
import asyncio

from conftest import run
from workforce.compute import ComputePool


def test_recovered_host_can_take_queued_work_without_changing_model_or_pin():
    async def check():
        pool = ComputePool({"ollama": {"hosts": [
            {"name": name, "url": f"http://{name}:11434"} for name in ("first", "backup")
        ]}, "comfyui": {"enabled": False}})
        first, backup = pool.hosts
        first.up, backup.up = True, False
        first.models = ["sample:latest"]
        backup.models = ["other:latest"]

        progress = asyncio.Queue()

        async def request(**kwargs):
            async with pool.use("ollama", "sample", on_wait=progress.put_nowait, **kwargs) as host:
                progress.put_nowait(host.name)
                return host.name

        async def wait_for_decisions():
            for _ in waits:
                await asyncio.wait_for(progress.get(), timeout=3)

        async def wake():
            async with pool._cond:
                pool._cond.notify_all()
            await wait_for_decisions()

        async with pool.use("ollama", "sample", pin="first"):
            waits = [asyncio.create_task(request(**kw)) for kw in
                     ({}, {"pin": "first"}, {"exclude": {"backup"}})]
            try:
                await wait_for_decisions()
                assert first.queued == 3
                backup.up = True
                await wake()
                assert not any(t.done() for t in waits)
                backup.models.append("sample:latest")
                await wake()
                assert waits[0].done() and waits[0].result() == "backup"
                assert not any(t.done() for t in waits[1:])
                assert (first.queued, backup.queued) == (2, 0)
            finally:
                for task in waits:
                    task.cancel()
                await asyncio.gather(*waits, return_exceptions=True)
        assert all(not h.queued and not h.inflight for h in pool.hosts)

    run(check())
