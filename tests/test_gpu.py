"""One graphics card shared by Ollama and ComfyUI: they take turns instead of both filling its memory."""
import asyncio
import json
import threading
import time

import httpx
import pytest

from conftest import make_cfg, run

from workforce import infra, local_models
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
                return httpx.Response(200, json={"models": [{"name": m, "expires_at": self.expires_at}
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
        assert "image job outside Workforce (ComfyUI queue: 1 running, 3 waiting)" in lease["text"]
        assert box.loaded == ["gemma4:12b"], "not unloaded under a running request"
        waits: list[str] = []
        llm2, r2, g2 = await _enter(pool, "ollama", "Bob", waits)
        await _settle()
        assert not g2.is_set() and any("outside Workforce" in w for w in waits)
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
        assert "gemma4:12b" in notes[0] and "mimo:9b" in notes[0]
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


def test_model_in_system_ram_is_reloaded_once_then_reported(box):
    async def go():
        notes: list[str] = []
        mem = {"now": (3.3, 6.4)}
        pool = _shared_pool(host_check_s=0.001)
        pool.on_alert = notes.append

        async def probe():
            return mem["now"]
        pool.gpu_memory_probe = probe

        # Busy: noticed and reported, but not unloaded under a running request.
        llm, rl, gl = await _enter(pool, "ollama", "Ada")
        await asyncio.wait_for(gl.wait(), 5)
        await pool.watch_once()
        lease = pool.status()[0]["gpu_lease"]
        assert lease["ollama_in_system_ram"] and lease["ollama_gpu_memory_gb"] == {"dedicated": 3.3, "shared": 6.4}
        assert "mostly in system RAM (3.3 GB VRAM, 6.4 GB shared)" in lease["text"]
        assert len(notes) == 1 and "6.4 GB in system RAM" in notes[0]
        assert box.loaded == ["gemma4:12b"]
        rl.set()
        await llm

        await asyncio.sleep(0.01)
        await pool.watch_once()                 # idle now: unloaded once, so it loads again into VRAM
        assert box.loaded == [] and box.count("POST 11434 /api/generate") == 1
        assert len(notes) == 1, "not reported twice"

        box.loaded = ["gemma4:12b"]             # it loaded again, still in system RAM
        g = pool.leases["local"]
        g.host_reload_ts -= 200
        await asyncio.sleep(0.01)
        await pool.watch_once()
        assert box.count("POST 11434 /api/generate") == 1, "no second unload: reloading didn't help"
        assert len(notes) == 2 and "still mostly in shared system RAM after a reload" in notes[1]

        mem["now"] = (7.6, 0.3)                 # a good load later: back to normal, a reload may be tried again
        await asyncio.sleep(0.01)
        await pool.watch_once()
        lease = pool.status()[0]["gpu_lease"]
        assert not lease["ollama_in_system_ram"] and not g.host_reload_tried and "system RAM" not in lease["text"]
    run(go())


def test_a_failed_reload_is_remembered_across_restarts(tmp_path):
    from workforce import compute
    now = time.time()
    assert not compute._reload_failed_recently(now)
    compute._remember_reload_failed(now)
    assert compute._reload_failed_recently(now + 3600)
    assert not compute._reload_failed_recently(now + 2 * 86400)



def test_the_system_ram_alert_is_not_repeated_after_a_restart():
    from workforce import compute
    now = time.time()
    assert not compute._alerted_recently(now)
    compute._remember_reload_failed(now)            # both notes live in one file and keep each other
    compute._remember_alerted(now)
    assert compute._alerted_recently(now + 3600) and compute._reload_failed_recently(now + 3600)
    assert not compute._alerted_recently(now + 7 * 3600)
    compute._forget_reload_failed()                  # a good load clears both
    assert not compute._alerted_recently(now) and not compute._reload_failed_recently(now)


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


def test_a_leader_gets_a_turn_on_a_small_card_next_to_an_agent_run(box):
    async def go():
        pool = _two_models(17.1, model_switch_after_s=0)
        box.loaded, box.answering = [RUN], {RUN}
        async with pool.hold_gpu(who="Hera", model=RUN, ctx=65536):
            seen, waits, t0 = [], [], time.monotonic()
            lead = asyncio.ensure_future(_leader(pool, seen, waits))
            await asyncio.sleep(0.9)
            assert not seen and box.loaded == [RUN], "the run's answer isn't cut off"
            assert any("finishes its answer, then makes room" in w for w in waits)
            assert all(infra.cause(w) for w in waits), "waiting for the card never counts as stuck"
            pool.cfg["gpu"]["model_switch_after_s"] = 60
            box.answering = set()          # its answer is done: Ollama can let the model go
            box.loaded = []
            await asyncio.wait_for(lead, 5)
            assert seen[0] - t0 >= 0.9
            # The run asked its model again meanwhile and is being answered. The leader's next request goes at once all
            # the same: it doesn't wait for that answer, nor the whole time again.
            box.loaded, box.answering, asked = [LEADER, RUN], {RUN}, box.count("/api/generate")
            t0 = time.monotonic()
            await asyncio.wait_for(_leader(pool, seen), 5)
            assert time.monotonic() - t0 < 2 and box.count("/api/generate") == asked
            # Once that turn is over, the next one waits for the run again (and isn't locked out for good).
            pool.leases["local"].turn = (pool.leases["local"].turn[0], 0)
            later = asyncio.ensure_future(_leader(pool, seen))
            await asyncio.sleep(0.3)
            assert not later.done()
            later.cancel()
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


@pytest.mark.parametrize("card_gb,run_gb", [(None, 6.6), (17.1, None)])
def test_nothing_changes_when_a_size_isnt_known(box, card_gb, run_gb):
    async def go():
        pool = _two_models(card_gb, model_switch_after_s=60)
        next(h for h in pool.hosts if h.kind == "ollama").model_gb[RUN] = run_gb
        box.loaded, box.answering = [RUN], {RUN}
        async with pool.hold_gpu(who="Hera", model=RUN, ctx=65536):
            for _ in range(2):
                await asyncio.wait_for(_leader(pool, []), 3)
            async with pool.use("ollama", LEADER, who="Ada", ctx=16384):
                async def second_run():
                    async with pool.hold_gpu(who="Hugo", model=RUN, ctx=65536):
                        pass
                await asyncio.wait_for(second_run(), 3)
            await pool.watch_once()
        assert not box.count("/api/generate") and not pool.leases["local"].turn
        # A model that the run's tier names counted before too: it still does.
        async with pool.hold_gpu(who="Claw", model=RUN, ctx=65536, named=True):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(_leader(pool, []), 0.4)
    run(go())


def test_one_model_with_two_context_sizes_gets_turns_too(box):
    async def go():
        pool = _two_models(34.2, model_switch_after_s=0)
        box.loaded, box.answering = [RUN], {RUN}

        async def ask():
            async with pool.use("ollama", RUN, who="Ada", ctx=16384):
                pass
        async with pool.hold_gpu(who="Hera", model=RUN, ctx=65536):
            await asyncio.wait_for(ask(), 3)
            pool.cfg["gpu"]["model_switch_after_s"] = 60
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(ask(), 0.4)
            pool.leases["local"].turn = (model_key(RUN, 16384), time.monotonic() + 60)
            await asyncio.wait_for(ask(), 3)
        assert not box.count("/api/generate"), "Ollama reloads it by itself"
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


def test_a_run_gets_the_card_back_after_a_leaders_turn(box):
    async def go():
        pool = _two_models(17.1, model_switch_after_s=0.1)
        next(h for h in pool.hosts if h.kind == "ollama").model_gb["my-chat:8b"] = 5.0
        async with pool.hold_gpu(who="Hera", model=RUN, ctx=65536):
            # Ollama put the run's model next to the leader's. Another program loaded a third one.
            box.loaded = there = [LEADER, RUN, "my-chat:8b"]
            lease = pool.leases["local"]
            await pool.watch_once()
            assert box.loaded == there, "nobody had a turn: nothing to clear"
            lease.turn = (model_key(LEADER, 16384), time.monotonic() + 60)
            await pool.watch_once()
            assert box.loaded == there, "still the leader's turn"
            lease.turn = (lease.turn[0], 0)
            await pool.watch_once()
            assert box.loaded == [RUN, "my-chat:8b"], "only the model whose turn is over"
            box.loaded = there
            await pool.watch_once()
            assert box.loaded == there and box.count("/api/generate") == 1, "once"
            lease.turn = (model_key(LEADER, 16384), 0)
        await pool.watch_once()
        assert box.loaded == there and not lease.turn, "no run holds the card: nothing to clear"
    run(go())


def test_the_next_leaders_turn_unloads_the_model_of_the_one_before(box):
    async def go():
        pool = _two_models(17.1, model_switch_after_s=0)
        next(h for h in pool.hosts if h.kind == "ollama").model_gb["qwen:14b"] = 9.0
        async with pool.hold_gpu(who="Hera", model=RUN, ctx=65536):
            box.loaded = [LEADER, RUN, "my-chat:8b"]
            pool.leases["local"].turn = (model_key(LEADER, 16384), 0)
            async with pool.use("ollama", "qwen:14b", who="Bob", ctx=16384):
                assert box.loaded == ["my-chat:8b"]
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
