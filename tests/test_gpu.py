"""One graphics card shared by Ollama and ComfyUI: they take turns instead of both filling its memory."""
import asyncio
import json
import os
import sys
import threading
import time
from types import SimpleNamespace

import httpx
import pytest

from conftest import make_cfg, run, wait_for

from workforce import compute, infra, local_models
from workforce.compute import ComputePool, model_key, same_model
from workforce.org import Org
from workforce.tools import media
from workforce.tools.base import ToolError


class FakeGpuBox:
    """Fake Ollama (11434) and ComfyUI (8188) on one machine. Records the calls that clear the card."""

    def __init__(self, comfy_status=200, history_status=200):
        self.calls: list[str] = []
        self.loaded = ["gemma4:12b"]
        self.answering: set[str] = set()     # Ollama unloads these only once they're done
        self.expires_at = ""
        self.comfy_status = comfy_status
        self.devices: list[dict] = []
        self.queue = {"queue_running": [], "queue_pending": []}
        self.history_status = history_status

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {request.url.port} {path}")
        if request.url.port == 11434:
            if path == "/api/ps":
                return httpx.Response(200, json={"models": [{"name": m, "expires_at": self.expires_at, **getattr(self, "sizes", {})}
                                                            for m in self.loaded]})
            if path == "/api/generate":
                body = json.loads(request.content)
                if body.get("keep_alive") == 0 and body["model"] not in self.answering:
                    self.loaded = [m for m in self.loaded if m != body["model"]]
                return httpx.Response(200, json={"done": True})
            return httpx.Response(200, json={"models": []})
        if path == "/free":
            return httpx.Response(200)
        if path == "/queue":
            return httpx.Response(200, json=self.queue)
        if path == "/system_stats":
            return httpx.Response(self.comfy_status, json={"devices": self.devices})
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
                        "gpu": {"watch_s": 0, "host_check_s": 0, **gpu}})


async def _enter(pool, kind, who, waits=None, model=None):
    """Start pool.use() in the background; returns (task, release) once it holds the slot."""
    release = asyncio.Event()
    got = asyncio.Event()

    async def job():
        async with pool.use(kind, model, who=who, on_wait=(waits.append if waits is not None else None)):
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
                            "comfyui": {"hosts": [{"name": "main", "url": "http://localhost:8188"}]},
                            "gpu": {"watch_s": 0}})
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
        apart = ComputePool({"gpu": {"watch_s": 0}, "ollama": {"hosts": [{"name": "main", "url": "http://localhost:11434"}]},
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


class _Line:
    """ComfyUI with a queue: a job is only in the history once `finish` was called."""

    def __init__(self, box, running, pending):
        self.box, self.done, self.stubborn, self.taken, self.stopped = box, False, False, [], []
        self.put(running, pending)
        real = box.handler

        def handler(request):
            path = request.url.path
            if path == "/history/p1" and not self.done:
                return httpx.Response(200, json={})
            if path == "/queue" and request.method == "POST":
                self.taken += json.loads(request.content)["delete"]
                self.put(self.running, [p for p in self.pending if p not in self.taken])
                return httpx.Response(200)
            if path == "/interrupt":
                self.stopped.append(json.loads(request.content)["prompt_id"])
                if not self.stubborn:
                    self.put([p for p in self.running if p not in self.stopped], self.pending)
                return httpx.Response(200)
            return real(request)
        box.handler = handler

    def put(self, running, pending):
        self.running, self.pending = running, pending
        self.box.queue = {"queue_running": [[0, p, {}, {}] for p in running],
                          "queue_pending": [[n + 1, p, {}, {}] for n, p in enumerate(pending)][::-1]}


@pytest.fixture
def quick_look(monkeypatch):
    monkeypatch.setattr(media, "LOOK_S", 0)
    real = asyncio.sleep
    monkeypatch.setattr(media.asyncio, "sleep", lambda s: real(min(s, 0.02)))


def _picture(tmp_path, **comfy):
    rt = _rt(tmp_path, make_cfg(tmp_path, mock=False))
    rt.cfg["comfyui"].update(comfy)
    said = []
    rt.note_wait = lambda text: (said.append(text), setattr(rt, "queued", True))
    return rt, said, {"prompt": "a fox", "output_path": "fox.png", "seed": 1}


def test_waiting_behind_other_pictures_is_not_rendering_time(tmp_path, box, quick_look):
    async def go():
        line = _Line(box, ["theirs"], ["theirs too", "p1"])
        rt, said, args = _picture(tmp_path, timeout_s=1)
        job = asyncio.create_task(media.generate_image(rt, args))
        await asyncio.sleep(0)
        end = time.monotonic() + 1.4                # longer than a render may take
        while time.monotonic() < end:
            await asyncio.sleep(0.02)
        assert not job.done() and "2 jobs before fox.png" in said[-1]
        line.put(["p1"], [])
        await asyncio.sleep(0.02)
        line.done = True
        assert "fox.png" in await job and not line.taken and not line.stopped and not rt.queued
    run(go())


def test_a_picture_nobody_waits_for_leaves_the_queue(tmp_path, box, quick_look):
    async def go():
        line = _Line(box, ["p1"], [])
        rt, said, args = _picture(tmp_path, timeout_s=1)
        with pytest.raises(ToolError, match="wasn't finished after 1 seconds of rendering, so it was taken out"):
            await media.generate_image(rt, args)
        assert line.stopped == ["p1"]

        line = _Line(box, ["theirs"], ["p1"])           # the task is stopped while it waits
        job = asyncio.create_task(media.generate_image(rt, args))
        while not any("jobs before" in x or "job before" in x for x in said):
            await asyncio.sleep(0.02)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert line.taken == ["p1"] and not line.stopped, "someone else's picture goes on"

        line = _Line(box, [], ["p1"])                   # first in line, but nothing renders: still waiting
        rt.cfg["comfyui"].update(queue_timeout_s=0)
        with pytest.raises(ToolError, match="taken out"):
            await media.generate_image(rt, args)
        assert line.taken == ["p1"] and not line.stopped

        line = _Line(box, ["p1"], [])
        line.stubborn = True                            # every answer is 200, and it renders on
        with pytest.raises(ToolError, match="didn't confirm that it stopped"):
            await media.generate_image(rt, args)
        assert set(line.stopped) == {"p1"} and line.running == ["p1"]

        line = _Line(box, ["p1"], [])
        real = box.handler
        box.handler = lambda r: httpx.Response(200, json={}) if r.url.path == "/queue" else real(r)
        with pytest.raises(ToolError, match="didn't confirm that it stopped"):      # an answer that says nothing
            await media.generate_image(rt, args)
    run(go())


def test_image_job_through_the_tool_clears_the_card(tmp_path, box):
    async def go():
        rt = _rt(tmp_path, make_cfg(tmp_path, mock=False))
        out = await media.generate_image(rt, {"prompt": "a fox", "output_path": "fox.png", "seed": 1})
        assert "fox.png" in out
        assert box.loaded == [] and box.count("POST 11434 /api/generate") == 1
        assert rt.org.compute.status()[0]["gpu_lease"]["mode"] == ""
    run(go())


# ------------------------------------------------------------------ image jobs outside Workforce, model grouping


def _job(pid, client):
    return [1, pid, {}, {"client_id": client}, ["9"]]


def test_image_jobs_outside_workforce_hold_the_card_until_comfyuis_queue_is_empty(box):
    async def go():
        pool = _shared_pool()
        pool.note_our_prompt("ours-2")
        box.queue = {"queue_running": [_job("theirs-1", "batch_generate")],
                     "queue_pending": [_job("theirs-2", "x"), _job("theirs-3", "x"), _job("theirs-4", None),
                                       _job("ours-1", pool.client_id), _job("ours-2", "other")]}
        llm, rl, gl = await _enter(pool, "ollama", "Ada")       # a request already running isn't interrupted
        await asyncio.wait_for(gl.wait(), 5)
        await pool.watch_once()
        lease = pool.status()[0]["gpu_lease"]
        assert lease["outside"] == {"running": 1, "waiting": 3}, "Workforce's own prompts aren't counted"
        assert "by a staff script or another program (1 running, 3 waiting)" in lease["text"]
        assert box.loaded == ["gemma4:12b"], "not unloaded under a running request"
        waits: list[str] = []
        llm2, r2, g2 = await _enter(pool, "ollama", "Bob", waits)
        await _settle()
        assert not g2.is_set() and any("sent straight to ComfyUI" in w for w in waits)
        assert infra.service_of(waits[-1]) == "gpu", "waiting for it counts as infrastructure, not stuck"
        rl.set()
        await llm
        await pool.watch_once()
        assert box.loaded == [] and box.count("POST 11434 /api/generate") == 1, "Ollama unloaded once the card is free"
        assert not g2.is_set()
        assert not [c for c in box.calls if "8188" in c and c.split()[0] != "GET"], "their jobs are never touched"

        box.queue = {"queue_running": [], "queue_pending": []}
        await pool.watch_once()
        await asyncio.wait_for(g2.wait(), 5)
        assert box.count("POST 8188 /free") == 1, "ComfyUI frees their model before models load again"
        r2.set()
        await llm2

        off = _shared_pool(yield_to_outside_jobs=False)
        box.queue = {"queue_running": [_job("theirs-9", "x")], "queue_pending": []}
        await off.watch_once()
        async with off.use("ollama", who="Cy"):
            pass
    run(go())


def test_requests_for_the_loaded_model_go_first(box):
    async def go():
        pool = _shared_pool(model_switch_after_s=60)
        order: list[str] = []

        async def ask(name, model, ctx, release):
            async with pool.use("ollama", model, who=name, ctx=ctx):
                order.append(name)
                await release.wait()
        go_ = {n: asyncio.Event() for n in ("g1", "m1", "g2", "g3")}
        tasks = [asyncio.ensure_future(ask("g1", "gemma4:12b", 16384, go_["g1"]))]
        await _settle()
        waits: list[str] = []

        async def ask_m():
            async with pool.use("ollama", "mimo-v2.6-ctx64k:9b", who="m1", ctx=65536, on_wait=waits.append):
                order.append("m1")
                await go_["m1"].wait()
        tasks.append(asyncio.ensure_future(ask_m()))
        await _settle()
        tasks.append(asyncio.ensure_future(ask("g2", "gemma4:12b", 16384, go_["g2"])))
        await _settle()
        assert any("gemma4:12b (ctx 16384) is loaded; switching to mimo" in w for w in waits)
        for n in ("g1", "g2"):
            go_[n].set()
            await _settle()
        await wait_for(lambda: "m1" in order, 5)     # unloading gemma takes a moment (_make_room looks again after 0.25 s)
        assert order == ["g1", "g2", "m1"], "gemma's queued request ran before the switch to mimo"
        assert pool.status()[0]["gpu_lease"]["loaded_model"] == "mimo-v2.6-ctx64k:9b (ctx 65536)"
        go_["m1"].set()
        await asyncio.gather(*tasks)
    run(go())


def test_a_waiting_model_switches_in_after_the_limit(box):
    async def go():
        pool = _shared_pool(model_switch_after_s=0.2)
        order: list[str] = []
        rel = {n: asyncio.Event() for n in ("g1", "m1", "g2")}

        async def ask(name, model):
            async with pool.use("ollama", model, who=name, ctx=16384):
                order.append(name)
                await rel[name].wait()
        t = [asyncio.ensure_future(ask("g1", "gemma4:12b"))]
        await _settle()
        t.append(asyncio.ensure_future(ask("m1", "mimo:9b")))
        await asyncio.sleep(0.3)
        t.append(asyncio.ensure_future(ask("g2", "gemma4:12b")))
        await _settle()
        rel["g1"].set()
        await wait_for(lambda: "m1" in order, 5)     # the loaded model leaves first
        await _settle()
        assert order == ["g1", "m1"], "after waiting model_switch_after_s, the other model gets its turn"
        rel["m1"].set(), rel["g2"].set()
        await asyncio.gather(*t)
        assert order == ["g1", "m1", "g2"]
    run(go())


def test_model_reloads_are_counted_and_reported(box):
    async def go():
        notes: list[str] = []
        pool = _shared_pool(reload_alert_per_hour=3)
        pool.on_alert = notes.append
        for loaded in (["gemma4:12b"], ["mimo:9b"], ["gemma4:12b"], ["mimo:9b"], ["gemma4:12b"], []):
            box.loaded = loaded
            await pool.watch_once()
        lease = pool.status()[0]["gpu_lease"]
        assert lease["reloads_last_hour"] == 5
        assert len(notes) == 1 and "4 times in the last hour" in notes[0], "noted as soon as it passes the limit"
        assert "gemma4:12b" in notes[0] and "mimo:9b" in notes[0] and "same model" in notes[0]
        await pool.watch_once()
        assert len(notes) == 1, "at most one note an hour"
    run(go())


def test_model_keys():
    assert model_key("ollama/qwen3.5:9b") == ("qwen3.5:9b", None)
    assert model_key("gemma4", 16384) == ("gemma4:latest", 16384)
    assert model_key("") is None
    assert same_model(("a:1", None), ("a:1", 65536)) and not same_model(("a:1", 16384), ("a:1", 65536))
    assert not same_model(("a:1", None), ("b:1", None)) and same_model(None, ("b:1", None))


# ------------------------------------------------------------------ Ollama's model sitting in system RAM, not VRAM
TYPEPERF = '''
"(PDH-CSV 4.0)","\\\\DEVON\\GPU Process Memory(pid_7212_luid_0x00000000_0x0001A772_phys_0)\\Dedicated Usage","\\\\DEVON\\GPU Process Memory(pid_7212_luid_0x00000000_0x0001CF4A_phys_0)\\Dedicated Usage","\\\\DEVON\\GPU Process Memory(pid_42124_luid_0x00000000_0x0001A772_phys_0)\\Dedicated Usage","\\\\DEVON\\GPU Process Memory(pid_7212_luid_0x00000000_0x0001A772_phys_0)\\Shared Usage","\\\\DEVON\\GPU Process Memory(pid_7212_luid_0x00000000_0x0001CF4A_phys_0)\\Shared Usage"
"12/18/2026 03:07:04.211","3260000000.000000","0.000000","2520000000.000000","6350000000.000000","4378624.000000"
'''


def test_reads_windows_gpu_memory_counters():
    from workforce.compute import parse_gpu_counters
    assert parse_gpu_counters(TYPEPERF, {7212}) == (3.26, 6.35), "the adapter it uses most; other processes ignored"
    assert parse_gpu_counters(TYPEPERF, {999}) is None
    assert parse_gpu_counters("", {7212}) is None


def test_majority_spill_keeps_resident_steps_and_releases_only_after_a_minute(box):
    async def go():
        pool = _shared_pool(host_check_s=1)
        notes = []
        pool.on_alert = notes.append
        async def probe():
            return 3.3, 6.4
        pool.gpu_memory_probe = probe
        await pool.watch_once()
        g = pool.leases["local"]
        assert g.host_backed and not notes and pool.memory_wait
        pool.memory_since -= 601
        await pool.watch_once()
        assert len(notes) == 1
        assert "mostly in system RAM" in g.view()["text"]
        async def step():
            async with pool.use("ollama", LEADER):
                await pool.watch_once()
            async with pool.hold_gpu(model=LEADER):
                await pool.watch_once()
        await asyncio.wait_for(step(), 2)
        g.last_use[LEADER] -= 59
        await pool.watch_once()
        assert box.loaded and not box.count("/api/generate")
        g.last_use[LEADER] -= 2
        await pool.watch_once()
        assert not box.loaded and box.count("/api/generate") == 1
        await pool.watch_once()
        assert not pool.memory_wait
        box.loaded = [LEADER]
        await pool.watch_once()
        assert pool.memory_wait and len(notes) == 1
    run(go())


def test_restart_respects_half_hour_notice_cooldown():
    from workforce import compute
    now = time.time()
    compute._remember_alerted(now)
    assert compute._alerted_recently(now + 1799)
    assert not compute._alerted_recently(now + 1801)


RUN, LEADER = "mimo-v2.6-ctx64k:9b", "gemma4:12b"


def _two_models(card_gb, **gpu):
    """A shared card with an agent run's model and a leader's, 6.6 and 8 GB on disk."""
    pool = _shared_pool(**gpu)
    for h in pool.hosts:
        if h.kind == "ollama":
            h.model_gb = {RUN: 6.6, LEADER: 8.0}
        else:
            h.vram_total_gb = card_gb
    return pool


async def _leader(pool, seen, waits=None):
    async with pool.use("ollama", LEADER, who="Ada", ctx=16384, on_wait=(waits.append if waits is not None else None)):
        seen.append(time.monotonic())


@pytest.mark.parametrize("card", [17.1, None])
def test_a_leader_waits_for_the_run_then_unloads_it(box, card):
    async def go():
        pool = _two_models(card, model_switch_after_s=0)
        box.loaded, box.answering = [RUN], {RUN}
        seen = []
        async with pool.hold_gpu(who="Hera", model=RUN, ctx=65536):
            task = asyncio.create_task(_leader(pool, seen))
            await asyncio.sleep(0.05)
            assert not task.done() and not box.count("/api/generate")
            box.answering.clear()
        await asyncio.wait_for(task, 3)
        assert seen and not box.loaded
    run(go())


def test_an_agent_run_gets_in_next_to_leaders_that_never_pause(box):
    async def go():
        pool = _two_models(17.1, model_switch_after_s=0.2)
        ollama = next(h for h in pool.hosts if h.kind == "ollama")
        ollama.max_concurrent, ollama.sem = 2, asyncio.Semaphore(2)
        box.loaded, stop, held = [LEADER], asyncio.Event(), asyncio.Event()

        async def leader(delay):           # two at a time, one always answering
            await asyncio.sleep(delay)
            while not stop.is_set():
                async with pool.use("ollama", LEADER, who="Ada", ctx=16384):
                    await asyncio.sleep(0.2)
        leaders = [asyncio.ensure_future(leader(d)) for d in (0, 0.1)]
        await asyncio.sleep(0.15)

        async def hera():
            async with pool.hold_gpu(who="Hera", model=RUN, ctx=65536):
                held.set()
        agent, t0 = asyncio.ensure_future(hera()), time.monotonic()
        await asyncio.wait_for(held.wait(), 8)
        assert time.monotonic() - t0 >= 0.2
        stop.set()
        await asyncio.wait_for(asyncio.gather(agent, *leaders), 10)
    run(go())


def test_models_that_fit_together_dont_take_turns(box):
    async def go():
        pool = _two_models(34.2, model_switch_after_s=60)
        box.loaded = [RUN]
        async with pool.hold_gpu(who="Hera", model=RUN, ctx=65536):
            await asyncio.wait_for(_leader(pool, []), 2)
            assert box.loaded == [RUN] and not box.count("/api/generate")
    run(go())


def test_different_contexts_wait_even_after_timeout(box):
    async def go():
        pool = _two_models(34.2, model_switch_after_s=0)
        async with pool.hold_gpu(model=RUN, ctx=65536):
            async with pool.use("ollama", RUN, ctx=65536):
                pass
            async def ask():
                async with pool.use("ollama", RUN, ctx=16384):
                    pass
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(ask(), 0.1)
        await asyncio.wait_for(ask(), 2)
    run(go())


def test_the_cards_size_is_kept_and_comes_from_its_driver_when_comfyui_cant_say(box, monkeypatch):
    asked = []
    monkeypatch.setattr(local_models, "card_memory", lambda: asked.append(threading.current_thread()) or 17_100_000_000)
    run_key, leader_key = model_key(RUN, 65536), model_key(LEADER, 16384)

    async def go():
        pool = _two_models(None)
        comfy = next(h for h in pool.hosts if h.kind == "comfyui")
        for box.devices, box.comfy_status in (([{"vram_total": 17_100_000_000}], 200), ([{"vram_total": None}], 200), ([], 503)):
            await pool.refresh()
            assert comfy.vram_total_gb == 17.1 and not asked, "the last known size"
        pool = _two_models(None)      # ComfyUI hasn't run since Workforce started
        await pool.refresh()
        await pool.refresh()
        assert pool.card_gb == 17.1 and len(asked) == 1 and asked[0] is not threading.main_thread()
        next(h for h in pool.hosts if h.kind == "ollama").model_gb = {RUN: 6.6, LEADER: 8.0}
        g = pool._lease("local")
        assert pool._fits(g, run_key, leader_key) is False
        pool.card_gb = 34.2
        assert pool._fits(g, run_key, leader_key) is True
        pool.card_gb = 0.0
        assert pool._fits(g, run_key, leader_key) is None
    run(go())


def test_unconfirmed_unload_does_not_allow_second_load(box):
    async def go():
        pool = _two_models(17.1)
        pool.MAKE_ROOM_S = 0
        box.loaded = [RUN]
        with pytest.raises(TimeoutError):
            await _leader(pool, [])
        assert not pool.leases["local"].llm
    run(go())


def test_model_state_tells_answering_from_loaded(box):
    async def go():
        pool = _shared_pool()
        box.loaded = [RUN]
        for stamp, want in (("2020-01-01T10:00:00.5395094-07:00", "busy"), ("2099-01-01T10:00:00.539509412Z", "loaded"),
                            ("0001-01-01T00:00:00Z", "loaded"), ("", "loaded")):
            box.expires_at = stamp
            assert await pool.model_state("ollama/" + RUN) == want, stamp
        box.loaded = []
        assert await pool.model_state(RUN) == "unloaded" and await pool.model_state("") == ""
        async with pool.use("ollama", LEADER, who="Ada", ctx=16384):
            assert await pool.model_state(RUN) == "waiting", "another request has the card"
    run(go())


def test_low_memory_drains_work_then_recovers(box):
    async def go():
        pool = _shared_pool(host_check_s=1)
        stats = {"ram_free": 1.2, "page_used": 9, "disk_free": 40}
        pool.resource_probe = lambda: stats.copy()
        async def video():
            return (8, 0)
        pool.gpu_memory_probe = video
        notes = []
        pool.on_alert = notes.append
        running, release, started = await _enter(pool, "ollama", "A")
        await asyncio.wait_for(started.wait(), 2)
        await pool.watch_once()
        assert not pool.memory_wait
        await pool.watch_once()
        assert not pool.memory_wait, "polls between RAM readings do not count"
        pool.sample_after = 0
        await pool.watch_once()
        queued, finish, admitted = await _enter(pool, "ollama", "B", model=RUN)
        await asyncio.sleep(0.05)
        assert not admitted.is_set() and box.loaded and pool.memory_wait and not notes, "a short squeeze is no news"
        pool.memory_since -= 601
        await pool.watch_once()
        assert len(notes) == 1 and "by itself" in notes[0]
        assert pool.status()[0]["resources"]["page_used"] == 9
        release.set()
        await running
        await pool.watch_once()
        assert box.loaded
        pool.leases["local"].last_use[LEADER] -= 61
        await pool.watch_once()
        assert not box.loaded and not admitted.is_set() and len(notes) == 1
        stats["ram_free"] = 3
        pool.sample_after = 0
        await pool.watch_once()
        assert pool.memory_wait
        stats["ram_free"] = 7
        pool.sample_after = 0
        await pool.watch_once()
        await asyncio.wait_for(admitted.wait(), 2)
        finish.set()
        await queued
    run(go())


def test_ollama_only_spill_blocks_local_work_but_not_a_remote_card(box):
    async def go():
        pool = ComputePool({"ollama": {"hosts": [
            {"name": "desk", "url": "http://localhost:11434"},
            {"name": "other", "url": "http://other.invalid:11434"}]},
            "comfyui": {"enabled": False}, "gpu": {"watch_s": 0, "reload_from_system_ram": False}})
        pool.resource_probe = lambda: {"ram_free": 8, "disk_free": 20}
        async def probe():
            return None
        pool.gpu_memory_probe = probe
        box.loaded = [RUN]
        box.sizes = {"size": 8e9, "size_vram": 3e9}
        await pool.watch_once()
        assert pool.memory_wait and not box.count("/api/generate")
        async with pool.use("ollama", LEADER) as host:
            assert host.name == "other"
        async def local():
            async with pool.use("ollama", LEADER, pin="desk"):
                raise AssertionError("new local work started under pressure")
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(local(), 0.1)
    run(go())


def test_an_unknown_agent_model_never_loses_the_card(box):
    async def go():
        pool = _two_models(17.1, model_switch_after_s=0)
        async with pool.hold_gpu(who="Unknown"):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(_leader(pool, []), 0.1)
            assert not box.count("/api/generate")
    run(go())

@pytest.mark.parametrize("name,ded,shared,free", [
    ("example:9b", 6.1, 2.1, [5, 6, 7, 9, 5]),
    ("example:14b", 7.4, 4.3, [1.9, 2.2, 3.8, 1.9, 2.1]),
    ("example:14b", 7.4, 4.3, [1, 1, 1, 1, 1]),
])
def test_five_local_steps_no_reload(box, name, ded, shared, free):
    async def go():
        pool = _shared_pool(host_check_s=1)
        box.loaded = [name]
        box.sizes = {"size": (ded + shared) * 1e9, "size_vram": ded * 1e9}
        async def probe():
            return ded, shared
        pool.gpu_memory_probe = probe
        for ram in free:
            pool.resource_probe = lambda: {"ram_free": ram}
            pool.sample_after = 0
            await pool.watch_once()
            assert bool(pool.memory_wait) == (ram < 1.5 and pool.hosts[0].served > 0)
            async with pool.use("ollama", name, ctx=65536):
                assert box.loaded == [name]
            await pool.watch_once()
        assert pool.hosts[0].served == 5 and not box.count("/api/generate")
        assert len(pool.leases["local"].loads) == 1
    run(asyncio.wait_for(go(), 3))


def test_starved_model_drains_long_runs(box):
    async def go():
        pool = _two_models(17.1, model_switch_after_s=0)
        box.loaded = [RUN]
        order = []
        async def next_run():
            async with pool.hold_gpu(model=RUN):
                order.append("another run")
        async def leader():
            async with pool.use("ollama", LEADER):
                order.append("leader")
        async with pool.hold_gpu(model=RUN):
            first = asyncio.create_task(leader())
            await asyncio.sleep(0)
            second = asyncio.create_task(next_run())
            await asyncio.sleep(0)
            assert not order
        await asyncio.gather(first, second)
        assert order == ["leader", "another run"]
    run(asyncio.wait_for(go(), 3))


def test_idle_comfyui_counts_towards_capacity(box):
    pool = _two_models(22)
    g = pool._lease("local")
    keys = model_key(RUN, 65536), model_key(LEADER, 16384)
    assert pool._fits(g, *keys) is False
    next(h for h in pool.hosts if h.kind == "comfyui").up = False
    assert pool._fits(g, *keys) is True
    assert not box.count("/free")


def _short_of_memory(pool, box, ram=2.2):
    """The state the guard leaves after two low readings, with one model loaded."""
    pool.memory_wait = "This computer is low on memory."
    pool.resources = {"ram_free": ram}
    pool._lease("local").ps_seen = set(box.loaded)


def test_short_of_memory_others_still_get_their_turn_and_the_loaded_model_leaves_first(box):
    async def go():
        pool = _shared_pool(model_switch_after_s=0.2)
        box.loaded = [LEADER]
        _short_of_memory(pool, box)
        seen, stop = [], False
        async def stream():                       # staff who always have more work for the loaded model
            while not stop:
                async with pool.use("ollama", LEADER):
                    await asyncio.sleep(0.01)
        async def other():
            async with pool.use("ollama", RUN):
                seen.append(list(box.loaded))
        busy = [asyncio.create_task(stream()) for _ in range(2)]
        await asyncio.sleep(0.05)
        waiting = asyncio.create_task(other())
        await asyncio.sleep(0.05)
        assert not seen, "it waits its time first"
        await asyncio.wait_for(waiting, 3)
        assert seen == [[]], "the other model was gone before this one loads"
        stop = True
        pool.memory_wait = ""
        await asyncio.wait_for(asyncio.gather(*busy), 3)
    run(go())


def test_short_of_memory_an_image_gets_its_turn_once_the_model_is_unloaded(box):
    async def go():
        pool = _shared_pool()
        box.loaded = [LEADER]
        _short_of_memory(pool, box)
        async with pool.use("comfyui"):
            assert not box.loaded
    run(asyncio.wait_for(go(), 3))


def test_nothing_of_ours_to_unload_waits_only_while_memory_is_really_short(box):
    pool = _shared_pool(model_switch_after_s=0)
    box.loaded = []
    _short_of_memory(pool, box, ram=1.0)
    g, key = pool._lease("local"), model_key(LEADER)
    assert not pool._memory_ok(g, "llm", key, 0) and not pool._memory_ok(g, "image", None, 0)
    pool.resources = {"ram_free": 2.0}       # between the two limits: a small computer may never reach the upper one
    assert pool._memory_ok(g, "llm", key, 0) and pool._memory_ok(g, "image", None, 0)


def test_two_models_that_fit_together_are_not_a_shortage(box):
    async def go():
        pool = _shared_pool(host_check_s=1)
        box.loaded = ["small:1b", "small:3b"]
        mem = (5.0, 0.3)
        async def probe():
            return mem
        pool.gpu_memory_probe = probe
        box.sizes = {"size": 2.5e9, "size_vram": 2.5e9}
        await pool.watch_once()
        assert not pool.memory_wait
        mem = (13.5, 6.0)                        # together they spill
        pool.leases["local"].host_checked = 0
        await pool.watch_once()
        assert pool.memory_wait
    run(go())


def test_short_of_memory_an_image_waits_for_a_model_that_is_still_answering(box):
    async def go():
        pool = _shared_pool()
        box.loaded, box.answering, box.expires_at = [LEADER], {LEADER}, "2020-01-01T10:00:00Z"
        _short_of_memory(pool, box)
        started = asyncio.Event()
        async def image():
            async with pool.use("comfyui"):
                started.set()
        job = asyncio.create_task(image())
        await asyncio.sleep(0.4)
        assert not started.is_set()
        box.answering, box.loaded = set(), []
        await asyncio.wait_for(job, 2)
    run(go())


def test_short_of_memory_an_image_never_holds_up_staff_when_the_owner_keeps_both_on_the_card(box):
    async def go():
        pool = _shared_pool(unload_ollama=False)
        box.loaded = [LEADER]
        _short_of_memory(pool, box)
        async with pool.use("comfyui"):
            assert box.loaded == [LEADER]
        async with pool.use("ollama", LEADER):
            pass
    run(asyncio.wait_for(go(), 3))


def test_an_agent_with_an_unknown_model_gets_its_turn_alone_while_memory_is_short(box):
    async def go():
        pool = _shared_pool(model_switch_after_s=0.2)
        box.loaded = [LEADER]
        _short_of_memory(pool, box)
        stop = False
        async def stream():
            while not stop:
                async with pool.use("ollama", LEADER):
                    await asyncio.sleep(0.01)
        busy = [asyncio.create_task(stream()) for _ in range(2)]
        await asyncio.sleep(0.02)
        async def agent():
            async with pool.hold_gpu(who="Unknown"):
                assert not box.loaded
        await asyncio.wait_for(agent(), 3)
        stop, pool.memory_wait = True, ""
        await asyncio.wait_for(asyncio.gather(*busy), 3)
    run(go())


def test_the_card_counts_as_empty_only_when_every_model_is_gone():
    async def go():
        answers = []
        async def ask(*replies, only=None):
            answers[:] = replies
            def handler(request):
                if request.url.path == "/api/generate":
                    return httpx.Response(200, json={"done": True})
                r = answers.pop(0) if len(answers) > 1 else answers[0]
                if isinstance(r, Exception):
                    raise r
                return r
            pool = _shared_pool()
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
                return await pool._unload_ollama(c, pool.hosts[0], only=only)
        def ps(*models):
            return httpx.Response(200, json={"models": [{"name": n, "expires_at": "2020-01-01T10:00:00Z" if busy else ""}
                                                        for n, busy in models]})
        idle, busy = ("a:1", False), ("b:1", True)
        assert await ask(ps(idle, busy), ps(busy)) is False, "one left, the other is still answering"
        assert await ask(ps(idle, busy), ps()) is True
        assert await ask(ps(idle), httpx.Response(500)) is False
        assert await ask(httpx.ReadTimeout("slow")) is False
        assert await ask(httpx.Response(200, text="not json")) is False
        assert await ask(ps(idle, busy), ps(busy), only={"a:1"}) is True
        for data in ({}, {"error": "busy"}, [], {"models": None}, {"models": {}},
                     {"models": [{}]}, {"models": [None]}, {"models": [{"name": ["a:1"]}]}):
            assert await ask(httpx.Response(200, json=data)) is False
            assert await ask(ps(idle), httpx.Response(200, json=data), only={"a:1"}) is False

        def failed(cause):
            error = httpx.ConnectError("connection failed")
            error.__cause__ = cause
            return error

        import errno
        refused = OSError(errno.ECONNREFUSED, "refused")
        unreachable = OSError(errno.ENETUNREACH, "unreachable")
        assert await ask(failed(refused)) is True
        assert await ask(failed(OSError(10061, "refused"))) is True
        assert await ask(httpx.ConnectError("refused")) is False, "text alone is not proof"
        assert await ask(ps(idle), failed(unreachable)) is False
        assert await ask(failed(ExceptionGroup("addresses", [refused, unreachable]))) is False
        assert await ask(failed(ExceptionGroup("addresses", [refused, refused]))) is True
    run(asyncio.wait_for(go(), 5))


def test_the_same_model_loaded_again_and_again_asks_nothing_of_the_owner(box):
    async def go():
        notes: list[str] = []
        pool = _shared_pool(reload_alert_per_hour=2)
        pool.on_alert = notes.append
        for _ in range(3):
            for loaded in (["gemma4:12b"], []):
                box.loaded = loaded
                await pool.watch_once()
        assert len(notes) == 1 and "gemma4:12b 3 times" in notes[0] and "nothing you need to do" in notes[0]
    run(go())


def test_one_late_answer_is_not_offline():
    import httpx

    from workforce.compute import ComputePool, Host

    class Client:
        def __init__(self, *answers):
            self.answers = list(answers)

        async def get(self, url):
            a = self.answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return httpx.Response(200, json={"models": []}, request=httpx.Request("GET", url))

    async def go():
        pool, late, gone = ComputePool({}), httpx.ReadTimeout("late"), httpx.ConnectError("refused")
        h = Host(name="main", url="http://localhost:11434", kind="ollama")
        c, seen = Client(1, late, 1, late, late, late, 1, gone), []
        while c.answers:
            await pool._check(c, h)
            seen.append(h.up)
        assert seen == [True, True, True, True, False, False, True, False]
        new = Host(name="main", url="http://localhost:11434", kind="ollama")
        await pool._check(Client(late), new)
        assert new.up is False and "no answer" in new.error, "never seen running: nothing to give the benefit of the doubt"
    run(go())


@pytest.mark.parametrize("default,amount", [("txt2img.json", None), ("krea2_turbo.json", 0.32)])
@pytest.mark.parametrize("explicit", [False, True])
def test_reference_picture_uses_the_selected_host_and_queue(tmp_path, box, default, amount, explicit):
    import re
    rt = _rt(tmp_path, make_cfg(tmp_path, mock=False))
    rt.cfg["comfyui"]["default_workflow"] = default
    src = rt.org.root / "source.png"
    data = b"\x89PNG\r\n\x1a\nmock pixels"
    src.write_bytes(data)
    original = box.handler
    events = []

    def handle(req):
        if req.url.path == "/upload/image":
            assert data in req.content and b"source.png" not in req.content
            name = re.search(rb'filename="([^"]+)"', req.content)[1].decode()
            events.append((req.url.host, name))
            return httpx.Response(200, json={"name": name, "subfolder": ""})
        if req.url.path == "/prompt":
            nodes = json.loads(req.content)["prompt"]
            by_type = {v["class_type"]: v["inputs"] for v in nodes.values()}
            assert events == [(req.url.host, by_type["LoadImage"]["image"])]
            assert by_type["KSampler"]["denoise"] == (0.55 if amount is None else amount)
            assert by_type["VAEEncode"]["vae"] == by_type["VAEDecode"]["vae"]
            assert by_type["ImageScale"]["width"] == 768
            events.append("submitted")
        return original(req)

    box.handler = handle
    args = dict(prompt="test", output_path="result.png", reference_image="source.png", width=768)
    if explicit:
        args["workflow"] = default
        rt.cfg["comfyui"]["default_workflow"] = "unused.json"
    if amount is not None:
        args["denoise"] = amount
    assert "result.png" in run(media.generate_image(rt, args))
    assert events[-1] == "submitted" and src.read_bytes() == data


def test_bad_references_fail_before_gpu_use(tmp_path, box):
    rt = _rt(tmp_path, make_cfg(tmp_path, mock=False))
    args = dict(prompt="test", output_path="result.png", reference_image="source.png")
    (rt.org.root / "source.png").write_bytes(b"not an image")
    from pathlib import Path
    import shutil
    templates = tmp_path / "templates"
    shutil.copytree(Path(rt.cfg["comfyui"]["workflows_dir"]), templates)
    (templates / "custom.json").write_text("{}", encoding="utf8")
    rt.cfg["comfyui"]["workflows_dir"] = str(templates)
    for overrides, reason in [({"reference_image": "../outside.png"}, "outside"),
                              ({"workflow": "custom.json"}, "cannot use"),
                              ({"denoise": 1.5}, "denoise"), ({"output_path": "source.png"}, "different"),
                              ({"reference_image": "", "workflow": "img2img.json"}, "requires"),
                              ({}, "not a PNG")]:
        with pytest.raises(ToolError, match=reason):
            run(media.generate_image(rt, {**args, **overrides}))
    assert not box.calls


def test_rejected_reference_never_submits(tmp_path, box):
    rt = _rt(tmp_path, make_cfg(tmp_path, mock=False))
    (rt.org.root / "input.jpg").write_bytes(b"\xff\xd8\xffmock")
    with pytest.raises(ToolError, match="rejected the reference"):
        run(media.generate_image(rt, dict(prompt="test", output_path="out.png", reference_image="input.jpg")))
    assert box.count("POST 8188 /upload/image") == 1 and not box.count("POST 8188 /prompt")
    assert rt.org.compute.status()[0]["gpu_lease"]["mode"] == ""


def test_short_of_memory_an_idle_comfyui_lets_its_model_go_and_a_busy_one_doesnt(box):
    async def go():
        pool = _shared_pool(host_check_s=1)
        pool.resource_probe = lambda: {"ram_free": 20, "commit_free": 7.5, "commit_total": 70}     # RAM alone looks fine
        box.loaded = []

        async def look():
            pool.sample_after = 0
            await pool.watch_once()
        async with pool.use("comfyui"):
            assert sum(gb for _, gb, _ in pool.loading) == 6.0, "engineers leave room for what it loads"
            pool.last_busy = 0
            await look()
            await look()
            assert pool.memory_wait and not box.count("/free")
        await look()
        assert not box.count("/free"), "it has only just finished"
        pool.last_busy = 0
        await look()
        await look()
        assert not box.count("/free"), "nobody needs the room"
        pool._lease("local").llm_waiting = 1
        await look()
        pool._lease("local").llm_waiting = 0
        assert box.count("/free") == 1
        g = pool._lease("local")
        assert not pool.comfy_warm and not pool._memory_ok(g, "image", None, time.monotonic())
        assert pool._memory_ok(g, "image", None, time.monotonic() - 601), "pictures don't wait all night"
        g.ps_seen = {LEADER}
        async with pool.use("comfyui"):          # let in because a local model could make way
            pass
        g.ps_seen = set()
        assert pool.comfy_warm and pool._memory_ok(g, "image", None, time.monotonic()), "the next ones need nothing new"
    run(asyncio.wait_for(go(), 10))


def _engineers_wait(box, monkeypatch, commit_free=7.5, **gpu):
    """Room is a little too small for the next engineer, and nothing used the card for a while."""
    now = [5000.0]
    monkeypatch.setattr(compute, "time", SimpleNamespace(monotonic=lambda: now[0], time=lambda: 1.8e9 + now[0],
                                                         strftime=time.strftime, localtime=time.localtime))
    pool = _shared_pool(host_check_s=1, **gpu)
    free = {"ram_free": 20, "ram_total": 33, "commit_free": commit_free, "commit_total": 70}
    pool.resource_probe = lambda: dict(free)

    async def nobody(port):
        return None
    pool.listener_probe = nobody
    box.loaded = []
    one = object()

    async def later(s, waiting=True):
        now[0] += s
        pool.short_of_room, pool.memory_waiters = waiting, {one: now[0]} if waiting else {}
        await pool.watch_once()
    return pool, free, later


def test_engineers_waiting_get_the_room_of_an_idle_comfyui_but_not_over_and_over(box, monkeypatch):
    async def go():
        pool, free, later = _engineers_wait(box, monkeypatch)
        box.devices = [{"name": "card", "torch_vram_total": 6e9}]
        async with pool.use("comfyui"):
            await later(400)
            assert not box.count("/free"), "a picture is being made"
        await later(60)
        assert not box.count("/free"), "the next picture may come any moment"
        await later(300)
        assert box.count("/free") == 1
        for _ in range(12):                 # a picture every ten minutes, engineers waiting all along
            pool.memory_wait = ""
            async with pool.use("comfyui"):
                pass
            await later(600)
        assert box.count("/free") == 1 + 4, "at most every half hour"
        pool.memory_wait = ""
        async with pool.use("comfyui"):
            pass
        await later(4000, waiting=False)
        assert box.count("/free") == 5, "nobody waits"
    run(asyncio.wait_for(go(), 20))


def test_nothing_is_unloaded_when_it_wouldnt_let_an_engineer_start(box, monkeypatch):
    async def go():
        pool, free, later = _engineers_wait(box, monkeypatch, commit_free=6.0)
        held = [1.6]

        async def holds(c, local):
            return held[0], 0.0
        pool._comfy_holds = holds
        await later(400)
        assert not box.count("/free"), "1.6 GB more is still not enough for one"
        held[0] = 4.0
        await later(31, waiting=False)
        assert not box.count("/free")
        await later(31)
        assert box.count("/free") == 1
    run(asyncio.wait_for(go(), 10))


def test_what_comfyui_keeps_after_unloading_isnt_counted_as_a_gain(box, monkeypatch):
    async def go():
        pool, free, later = _engineers_wait(box, monkeypatch)
        size = [(5.0, 2.0)]

        async def pid(port):
            return 77
        pool.listener_probe, pool._comfy_port = pid, lambda: 8188
        monkeypatch.setattr(compute.resource_guard, "process_gb", lambda p: size[0])
        await later(400)
        assert box.count("/free") == 1
        size[0] = (4.0, 0.6)                 # it gave back one GB only
        for _ in range(3):
            await later(2000)
        assert box.count("/free") == 1, "asking again brings nothing"
        size[0] = (12.0, 3.0)
        await later(31)
        assert box.count("/free") == 2
    run(asyncio.wait_for(go(), 10))


def test_an_idle_ollama_model_makes_room_for_engineers_and_a_used_one_stays(box, monkeypatch):
    async def go():
        pool, free, later = _engineers_wait(box, monkeypatch, free_comfyui=False)
        h = next(h for h in pool.hosts if h.kind == "ollama")
        h.model_gb = {LEADER: 9.0}
        box.loaded = [LEADER]
        await later(10)
        pool._lease("local").last_use[LEADER] = compute.time.monotonic()
        await later(200)
        assert box.loaded == [LEADER]
        await later(200)
        assert box.loaded == [] and pool.unloaded_at > 0
    run(asyncio.wait_for(go(), 10))


def test_a_programs_memory_is_read():
    got = compute.resource_guard.process_gb(os.getpid())
    if sys.platform == "darwin":
        assert got is None
    else:
        assert 0.01 < got[1] < 4 and 0.01 < got[0] < 8
    assert compute.resource_guard.process_gb(2 ** 30 + 1) is None


def test_a_local_model_someone_else_uses_isnt_idle(box, monkeypatch):
    async def go():
        pool, free, later = _engineers_wait(box, monkeypatch, free_comfyui=False)
        next(h for h in pool.hosts if h.kind == "ollama").model_gb = {LEADER: 9.0}
        box.loaded = [LEADER]
        for i in range(30):              # a chat outside Workforce: Ollama moves the time it lets the model go
            box.expires_at = f"2099-01-01T00:{i:02}:00Z"
            await later(30)
        assert box.loaded == [LEADER]
        await later(200)
        assert box.loaded == [LEADER]
        await later(200)
        assert box.loaded == []
    run(asyncio.wait_for(go(), 60))


def test_a_comfyui_whose_queue_cant_be_read_isnt_asked_to_unload(box, monkeypatch):
    async def go():
        pool, free, later = _engineers_wait(box, monkeypatch)
        box.devices = [{"name": "card", "torch_vram_total": 6e9}]
        queue, box.queue = box.queue, {"error": "busy"}
        await later(400)
        await later(400)
        assert not box.count("/free") and pool.unloaded_at < 0
        box.queue = queue
        await later(31)
        assert box.count("/free") == 1
    run(asyncio.wait_for(go(), 10))
