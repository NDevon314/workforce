"""Local-first features: local-only mode, Claude budget, CLI agents (OpenClaw/Hermes), GPU machine pool, ComfyUI."""
import asyncio
import json
import stat

import httpx

from conftest import make_cfg, run, wait_for

from workforce.compute import ComputePool
from workforce.config import resolve_local
from workforce.org import Org
from workforce.tools import media


def test_local_only_switches_brains_and_back(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        coder = org.hire(kind="worker", tier="coder", title="Eng", specialty="", parent_id=ceo.id, by="human")
        org.set_local_only(True)
        assert ceo.effective_tier == "local_lead"
        assert coder.effective_tier == "openclaw"   # demo mode pretends OpenClaw is installed
        d = org.directive("Do something cheaply")
        assert await wait_for(lambda: org.directives[d.id].status == "closed")
        assert org.claude_usage["tokens"] == 0, "nothing billed to Claude in local-only mode"
        org.set_local_only(False)
        assert ceo.effective_tier is None and coder.effective_tier is None
        await org.stop()
    run(go())


def test_claude_budget_trips_local_only(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg["limits"]["claude_daily_token_budget"] = 2000
        org = Org(cfg)
        await org.start(load=False)
        d = org.directive("Build a big thing")
        assert await wait_for(lambda: org.local_only, timeout=10)
        assert any("budget" in f.text.lower() and f.kind == "alert" for f in org.feed)
        assert await wait_for(lambda: org.directives[d.id].status == "closed")
        await org.stop()
    run(go())


def test_fallback_resolution_skips_missing_agents(tmp_path):
    cfg = make_cfg(tmp_path, mock=False)
    cfg["detected_agents"] = {"openclaw": None, "hermes": "/usr/bin/hermes"}
    assert resolve_local(cfg, "coder") == "hermes"
    cfg["detected_agents"] = {"openclaw": None, "hermes": None}
    assert resolve_local(cfg, "coder") == "local"
    assert resolve_local(cfg, "manager") == "local_lead"
    assert resolve_local(cfg, "local") is None


FAKE_OPENCLAW = r'''#!/usr/bin/env python3
import json, sys
assert sys.argv[1:4] == ["agent", "exec", "--message-file"], sys.argv
prompt = sys.stdin.read()
assert "Task" in prompt and "--model" in sys.argv and "--local-model-lean" in sys.argv
print("warming up local model", file=sys.stderr, flush=True)
open("claw.txt", "w").write("made by openclaw")
print(json.dumps({"payloads": [{"text": "Created claw.txt"}], "meta": {"durationMs": 5}}))
'''

FAKE_HERMES = r'''#!/usr/bin/env python3
import sys
assert sys.argv[1] == "-z"
print("Thinking...")
print("Wrote the summary to notes.md")
open("notes.md", "w").write("hermes notes")
'''


def _exe(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def test_cli_agents_as_workers(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path, mock=False)
        cfg["cli_agents"]["openclaw"]["bin"] = _exe(tmp_path / "openclaw", FAKE_OPENCLAW)
        cfg["cli_agents"]["hermes"]["bin"] = _exe(tmp_path / "hermes", FAKE_HERMES)
        cfg["detected_agents"] = {"openclaw": "x", "hermes": "x"}
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        claw = org.hire(kind="worker", tier="openclaw", title="Claw", specialty="", parent_id=ceo.id, by="human")
        herm = org.hire(kind="worker", tier="hermes", title="Hermes", specialty="", parent_id=ceo.id, by="human")
        t1 = org.assign(by="human", assignee_id=claw.id, title="Make claw.txt", instructions="Create claw.txt")
        t2 = org.assign(by="human", assignee_id=herm.id, title="Write notes", instructions="Write notes.md")
        assert await wait_for(lambda: not t1.open and not t2.open, timeout=15)
        assert t1.status == "done" and t1.result == "Created claw.txt", t1.result
        assert t2.status == "done" and "notes.md" in t2.result
        assert (org.root / "claw.txt").exists() and (org.root / "notes.md").exists()
        assert any("warming up" in e.text for e in claw.log)
        assert org.claude_usage["tokens"] == 0
        await org.stop()
    run(go())


def _pool(hosts, kind="ollama"):
    cfg = {"ollama": {"enabled": kind == "ollama", "hosts": hosts},
           "comfyui": {"enabled": kind == "comfyui", "hosts": hosts}}
    return ComputePool(cfg)


def test_pool_routes_by_model_load_and_health():
    async def go():
        pool = _pool([{"name": "main", "url": "http://a:11434"}, {"name": "gpu-box", "url": "http://b:11434"}])
        main, box = pool.hosts
        main.up, box.up = True, True
        main.models, box.models = ["qwen2.5:32b"], ["llama3.1:8b", "qwen2.5-coder:7b"]
        assert pool.candidates("ollama", "llama3.1:8b")[0] is box
        assert pool.candidates("ollama", "qwen2.5:32b")[0] is main
        # equal capability: least busy wins
        main.models = box.models = []
        async with pool.use("ollama") as h1:
            async with pool.use("ollama") as h2:
                assert {h1.name, h2.name} == {"main", "gpu-box"}
                # both busy: a third caller queues until one frees up
                waits = []
                third = asyncio.ensure_future(pool.use("ollama", on_wait=waits.append).__aenter__())
                await asyncio.sleep(0.1)
                assert not third.done() and waits
            got = await asyncio.wait_for(third, 6)
            assert got.inflight == 1
        # a down machine is skipped
        box.up = False
        assert [h.name for h in pool.candidates("ollama")] == ["main"]
    run(go())


def test_ollama_fails_over_to_second_machine(tmp_path, monkeypatch):
    seen = []

    def handler(request: httpx.Request):
        seen.append(request.url.host)
        if request.url.host == "dead":
            raise httpx.ConnectError("refused")
        if request.url.path != "/api/chat":
            return httpx.Response(200, json={"models": []})
        return httpx.Response(200, json={"message": {"content": "", "tool_calls": [
            {"function": {"name": "finish", "arguments": {"result": "done on box"}}}]}})

    real = httpx.AsyncClient
    from workforce.providers import ollama as oll
    monkeypatch.setattr(oll.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def go():
        cfg = make_cfg(tmp_path, mock=False)
        cfg["ollama"]["hosts"] = [{"name": "main", "url": "http://dead:11434"}, {"name": "gpu-box", "url": "http://box:11434"}]
        org = Org(cfg)
        org.compute.hosts[0].up = None
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="local", title="W", specialty="", parent_id=ceo.id, by="human")
        t = org.assign(by="human", assignee_id=w.id, title="x", instructions="y")
        assert await wait_for(lambda: t.status == "done")
        assert org.compute.hosts[0].up is False and org.compute.hosts[1].served >= 1
        await org.stop()
    run(go())


def test_comfyui_renders_on_gpu_box(tmp_path, monkeypatch):
    png = b"\x89PNG\r\n\x1a\nfake"
    posted = {}

    def handler(request: httpx.Request):
        assert request.url.host == "gpubox"
        if request.url.path == "/prompt":
            posted.update(json.loads(request.content))
            return httpx.Response(200, json={"prompt_id": "p1"})
        if request.url.path == "/history/p1":
            return httpx.Response(200, json={"p1": {"status": {"status_str": "success"},
                                                    "outputs": {"9": {"images": [{"filename": "a.png", "subfolder": "", "type": "output"}]}}}})
        if request.url.path == "/view":
            return httpx.Response(200, content=png)
        return httpx.Response(404)

    real = httpx.AsyncClient
    monkeypatch.setattr(media.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    async def go():
        cfg = make_cfg(tmp_path, mock=False)
        cfg["comfyui"]["hosts"] = [{"name": "gpu-box", "url": "http://gpubox:8188"}]
        org = Org(cfg)
        ceo_less = type("RT", (), {})()
        ceo_less.org, ceo_less.cfg = org, cfg
        ceo_less.note_activity = ceo_less.note_wait = ceo_less.touch = lambda *a: None
        out = await media.generate_image(ceo_less, {"prompt": "a red fox", "output_path": "art/fox.png", "seed": 7})
        assert "art/fox.png" in out and (org.root / "art/fox.png").read_bytes() == png
        assert posted["prompt"]["6"]["inputs"]["text"] == "a red fox" and posted["prompt"]["3"]["inputs"]["seed"] == 7
    run(go())


def test_toggle_local_only_mid_run_is_safe(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path, think_min_s=0.05, think_max_s=0.1))
        await org.start(load=False)
        d = org.directive("Big project")
        for i in range(8):
            await asyncio.sleep(0.15)
            org.set_local_only(i % 2 == 0)
        assert await wait_for(lambda: org.directives[d.id].status == "closed", timeout=30)
        errs = [e.text for a in org.agents.values() for e in a.log if "crash" in e.text.lower()]
        assert not errs, errs
        await org.stop()
    run(go())


def test_web_tools(tmp_path, monkeypatch):
    from workforce.tools import web
    from workforce.tools.base import ToolError
    page = "<html><head><title>Coffee Market 2026</title><script>x()</script></head><body><nav>menu</nav><h1>Size</h1><p>The market is $5B.</p></body></html>"
    ddg = ('<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fcoffee">Coffee <b>market</b></a>'
           '<a class="result__snippet" href="x">Big and growing</a>')

    def handler(request):
        if "duckduckgo" in request.url.host:
            return httpx.Response(200, text=ddg)
        return httpx.Response(200, text=page, headers={"content-type": "text/html"})
    real = httpx.AsyncClient
    monkeypatch.setattr(web.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(web, "_check_public", lambda url, allow: None)

    class RT:
        cfg = make_cfg(tmp_path)
        def note_activity(self, *a): pass

    async def go():
        res = await web.web_search(RT(), {"query": "coffee market size"})
        assert "https://example.com/coffee" in res and "Coffee market" in res and "Big and growing" in res
        txt = await web.fetch_url(RT(), {"url": "https://example.com/coffee"})
        assert "Coffee Market 2026" in txt and "$5B" in txt and "x()" not in txt and "menu" not in txt
    run(go())
    monkeypatch.undo()
    try:
        web._check_public("http://127.0.0.1:8765/api/state", False)
        assert False
    except ToolError:
        pass
