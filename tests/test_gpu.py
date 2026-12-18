"""One graphics card shared by Ollama and ComfyUI: they take turns instead of both filling its memory."""
import asyncio
import json
import time

import httpx
import pytest

from conftest import make_cfg, run

from workforce.compute import ComputePool
from workforce.org import Org
from workforce.tools import media
from workforce.tools.base import ToolError


class FakeGpuBox:
    """Fake Ollama (11434) and ComfyUI (8188) on one machine. Records the calls that clear the card."""

    def __init__(self, comfy_status=200, history_status=200):
        self.calls: list[str] = []
        self.loaded = ["gemma4:12b"]
        self.comfy_status = comfy_status
        self.history_status = history_status

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {request.url.port} {path}")
        if request.url.port == 11434:
            if path == "/api/ps":
                return httpx.Response(200, json={"models": [{"name": m} for m in self.loaded]})
            if path == "/api/generate":
                body = json.loads(request.content)
                if body.get("keep_alive") == 0:
                    self.loaded = [m for m in self.loaded if m != body["model"]]
                return httpx.Response(200, json={"done": True})
            return httpx.Response(200, json={"models": []})
        if path == "/free":
            return httpx.Response(200)
        if path == "/system_stats":
            return httpx.Response(self.comfy_status, json={"devices": []})
        if self.comfy_status >= 500:
            return httpx.Response(self.comfy_status, text="CUDA error: unspecified launch failure")
        if path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "p1"})
        if path == "/history/p1":
            if self.history_status != 200:
                return httpx.Response(self.history_status, text="CUDA error")
            return httpx.Response(200, json={"p1": {"status": {"status_str": "success"},
                                                    "outputs": {"9": {"images": [{"filename": "a.png", "type": "output"}]}}}})
        if path == "/view":
            return httpx.Response(200, content=b"\x89PNG fake")
        return httpx.Response(404)

    def count(self, what: str) -> int:
        return sum(1 for c in self.calls if what in c)


@pytest.fixture
def box(monkeypatch):
    fake = FakeGpuBox()
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(fake.handler), **kw))
    return fake


def _shared_pool(**gpu):
    return ComputePool({"ollama": {"hosts": [{"name": "main", "url": "http://localhost:11434"}]},
                        "comfyui": {"hosts": [{"name": "main", "url": "http://127.0.0.1:8188"}]},
                        "gpu": gpu})


async def _enter(pool, kind, who, waits=None):
    """Start pool.use() in the background; returns (task, release) once it holds the slot."""
    release = asyncio.Event()
    got = asyncio.Event()

    async def job():
        async with pool.use(kind, who=who, on_wait=(waits.append if waits is not None else None)):
            got.set()
            await release.wait()
    task = asyncio.ensure_future(job())
    return task, release, got


async def _settle():
    for _ in range(20):
        await asyncio.sleep(0.01)


def test_image_job_waits_for_models_unloads_them_and_models_queue_behind_it(box):
    async def go():
        pool = _shared_pool()
        llm1, rel1, got1 = await _enter(pool, "ollama", "Ada")
        await _settle()
        assert got1.is_set()
        lease = pool.status()[0]["gpu_lease"]
        assert lease["mode"] == "llm" and lease["holders"] == ["Ada"]

        image_waits: list[str] = []
        img, rel_img, got_img = await _enter(pool, "comfyui", "Iris", image_waits)
        await _settle()
        assert not got_img.is_set(), "an image job never runs while a model request holds the card"
        assert any("Waiting for the GPU: local models are finishing (Ada)" in w for w in image_waits)

        llm_waits: list[str] = []
        llm2, rel2, got2 = await _enter(pool, "ollama", "Bob", llm_waits)
        await _settle()
        assert not got2.is_set(), "new model work queues behind a waiting image job"
        assert any("an image job is next" in w for w in llm_waits)
        assert pool.status()[0]["gpu_lease"]["image_waiting"] == 1

        rel1.set()
        await asyncio.wait_for(got_img.wait(), 5)
        assert box.count("/api/ps") >= 1 and box.loaded == [], "Ollama's models were unloaded before the image job"
        assert box.count("POST 11434 /api/generate") == 1
        assert not got2.is_set()
        lease = pool.status()[0]["gpu_lease"]
        assert lease["mode"] == "image" and lease["holders"] == ["Iris"]
        assert "image job: Iris" in lease["text"]

        rel_img.set()
        await asyncio.wait_for(got2.wait(), 5)
        assert box.count("POST 8188 /free") == 1, "ComfyUI is asked to free its memory before models resume"
        assert any("an image job is running" in w for w in llm_waits)
        rel2.set()
        await asyncio.gather(llm1, img, llm2)
        lease = pool.status()[0]["gpu_lease"]
        assert lease["mode"] == "" and lease["text"] == "free"
    run(go())


def test_models_on_one_card_run_together_and_comfyui_free_errors_are_not_fatal(monkeypatch):
    def handler(request):
        if request.url.path == "/free":
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"models": []})
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def go():
        pool = ComputePool({"ollama": {"hosts": [{"name": "main", "url": "http://localhost:11434", "max_concurrent": 2}]},
                            "comfyui": {"hosts": [{"name": "main", "url": "http://localhost:8188"}]}})
        async with pool.use("comfyui", who="Iris"):
            pass
        a, ra, ga = await _enter(pool, "ollama", "A")
        b, rb, gb = await _enter(pool, "ollama", "B")
        await asyncio.wait_for(asyncio.gather(ga.wait(), gb.wait()), 5)   # /free failed; models still run
        assert sorted(pool.status()[0]["gpu_lease"]["holders"]) == ["A", "B"]
        ra.set(), rb.set()
        await asyncio.gather(a, b)
    run(go())


def test_different_machines_dont_share_unless_grouped(box):
    async def go():
        apart = ComputePool({"ollama": {"hosts": [{"name": "main", "url": "http://localhost:11434"}]},
                             "comfyui": {"hosts": [{"name": "box", "url": "http://192.168.1.50:8188"}]}})
        assert all(h["gpu_lease"] is None for h in apart.status())
        llm, rl, gl = await _enter(apart, "ollama", "Ada")
        img, ri, gi = await _enter(apart, "comfyui", "Iris")
        await asyncio.wait_for(asyncio.gather(gl.wait(), gi.wait()), 5)   # both at once: different cards
        assert box.calls == [], "nothing is unloaded on another machine's card"
        rl.set(), ri.set()
        await asyncio.gather(llm, img)

        grouped = ComputePool({"ollama": {"hosts": [{"name": "a", "url": "http://10.0.0.5:11434", "gpu_group": "rx9070"}]},
                               "comfyui": {"hosts": [{"name": "b", "url": "http://10.0.0.6:8188", "gpu_group": "rx9070"}]}})
        assert {h["gpu_group"] for h in grouped.status()} == {"rx9070"}
        assert all(h["gpu_lease"] for h in grouped.status())
        off = _shared_pool(share="off")
        assert all(h["gpu_lease"] is None for h in off.status())
    run(go())


def test_image_batches_are_capped_so_models_get_a_turn(box):
    async def go():
        pool = _shared_pool(max_image_batch=2)
        order: list[str] = []
        i1, r1, g1 = await _enter(pool, "comfyui", "img1")
        await asyncio.wait_for(g1.wait(), 5)
        i2, r2, g2 = await _enter(pool, "comfyui", "img2")
        await _settle()
        llm, rl, gl = await _enter(pool, "ollama", "Ada")
        await _settle()
        i3, r3, g3 = await _enter(pool, "comfyui", "img3")
        await _settle()
        r1.set()
        await asyncio.wait_for(g2.wait(), 5)
        order.append("img2")
        assert not gl.is_set(), "an image job already waiting goes before models, until the batch is used up"
        r2.set()
        await asyncio.wait_for(gl.wait(), 5)
        order.append("llm")
        assert not g3.is_set(), "after 2 images, the waiting model request goes before the third image"
        rl.set()
        await asyncio.wait_for(g3.wait(), 5)
        order.append("img3")
        r3.set()
        await asyncio.gather(i1, i2, i3, llm)
        assert order == ["img2", "llm", "img3"]
    run(go())


def test_local_agent_run_holds_the_card_for_its_whole_run(box):
    async def go():
        pool = _shared_pool()
        held = asyncio.Event()
        done = asyncio.Event()

        async def claw():
            async with pool.hold_gpu(who="Claw"):
                held.set()
                await done.wait()
        agent = asyncio.ensure_future(claw())
        await asyncio.wait_for(held.wait(), 5)
        waits: list[str] = []
        img, ri, gi = await _enter(pool, "comfyui", "Iris", waits)
        await _settle()
        assert not gi.is_set() and any("local models are finishing (Claw)" in w for w in waits)
        # A short model request still runs: the card can't empty until the agent run ends anyway.
        llm, rl, gl = await _enter(pool, "ollama", "Ada")
        await asyncio.wait_for(gl.wait(), 5)
        rl.set()
        await llm
        # ...but a second whole agent run waits behind the image job.
        second = asyncio.Event()

        async def claw2():
            async with pool.hold_gpu(who="Claw2"):
                second.set()
        agent2 = asyncio.ensure_future(claw2())
        await _settle()
        assert not second.is_set()
        done.set()
        await asyncio.wait_for(gi.wait(), 5)
        assert not second.is_set()
        ri.set()
        await asyncio.wait_for(second.wait(), 5)
        await asyncio.gather(agent, img, agent2)

        # And an agent run waits for a running image job.
        img, ri, gi = await _enter(pool, "comfyui", "Iris")
        await asyncio.wait_for(gi.wait(), 5)
        waits.clear()

        async def claw3():
            async with pool.hold_gpu(who="Claw3", on_wait=waits.append):
                pass
        agent3 = asyncio.ensure_future(claw3())
        await _settle()
        assert not agent3.done() and any("an image job is running" in w for w in waits)
        ri.set()
        await asyncio.wait_for(agent3, 5)
        await img
    run(go())


def _rt(tmp_path, cfg):
    org = Org(cfg)
    rt = type("RT", (), {})()
    rt.org, rt.cfg = org, cfg
    rt.note_activity = rt.note_wait = rt.touch = lambda *a: None
    return rt


def test_broken_comfyui_fails_fast_without_unloading_models(tmp_path, box):
    async def go():
        box.comfy_status = 500
        rt = _rt(tmp_path, make_cfg(tmp_path, mock=False))
        t0 = time.monotonic()
        with pytest.raises(ToolError, match="ComfyUI needs a restart"):
            await media.generate_image(rt, {"prompt": "a fox", "output_path": "fox.png"})
        assert time.monotonic() - t0 < 3
        assert box.count("11434") == 0, "models were not unloaded for a job that can't run"
        comfy = [h for h in rt.org.compute.hosts if h.kind == "comfyui"][0]
        assert comfy.up is False and "needs a restart" in comfy.error

        box.comfy_status, box.history_status = 200, 500   # crashes mid-job: 500 from then on
        comfy.up = None
        with pytest.raises(ToolError, match="ComfyUI needs a restart"):
            await media.generate_image(rt, {"prompt": "a fox", "output_path": "fox.png"})
        assert box.count("/history/p1") == 3
    run(go())


def test_comfyui_down_fails_fast(tmp_path, monkeypatch):
    def handler(request):
        raise httpx.ConnectError("refused")
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def go():
        rt = _rt(tmp_path, make_cfg(tmp_path, mock=False))
        with pytest.raises(ToolError, match="isn't running"):
            await media.generate_image(rt, {"prompt": "a fox", "output_path": "fox.png"})
    run(go())


def test_image_job_through_the_tool_clears_the_card(tmp_path, box):
    async def go():
        rt = _rt(tmp_path, make_cfg(tmp_path, mock=False))
        out = await media.generate_image(rt, {"prompt": "a fox", "output_path": "fox.png", "seed": 1})
        assert "fox.png" in out
        assert box.loaded == [] and box.count("POST 11434 /api/generate") == 1
        assert rt.org.compute.status()[0]["gpu_lease"]["mode"] == ""
    run(go())
