"""The installed models on the Settings page: what they take, turning them off, and uninstalling them."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import installer as inst
from workforce import local_models as lm
from workforce.config import load_config
from workforce.server import create_app

GB = 10 ** 9
SHAPE = {"general.architecture": "x", "x.block_count": 32, "x.attention.head_count": 32, "x.attention.head_count_kv": 8,
         "x.embedding_length": 4096, "x.context_length": 131072}


class FakeOllama:
    """An Ollama with a few models: lists, shows, unloads, deletes and downloads them, and notes what it was asked."""

    def __init__(self, models):
        self.models, self.loaded, self.asked = dict(models), {}, []      # name: (size, download, saved context)
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj, code=200):
                self.send_response(code)
                self.end_headers()
                self.wfile.write(json.dumps(obj).encode())

            def do_GET(self):
                if self.path == "/api/ps":
                    return self._send({"models": [{"name": m, **v} for m, v in fake.loaded.items()]})
                self._send({"models": [{"name": m, "size": s, "digest": m + b} for m, (s, b, _) in fake.models.items()]})

            def _act(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                name = body["model"]
                fake.asked.append((self.path, name))
                if self.path == "/api/show":
                    _, blob, ctx = fake.models[name]
                    return self._send({"model_info": SHAPE, "parameters": f"num_ctx    {ctx}" if ctx else "",
                                       "modelfile": f"FROM /models/blobs/sha256-{blob * 64}\n"})
                if self.path == "/api/delete":
                    return self._send({}, 200 if fake.models.pop(name, None) else 404)
                if self.path == "/api/pull":
                    fake.models[name] = (GB, "e", 0)
                    return self._send({"status": "success"})
                fake.loaded.pop(name, None)
                self._send({})
            do_POST = do_DELETE = _act
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


@pytest.fixture
def ollama():
    f = FakeOllama({"mistral:7b": (4 * GB, "a", 0), "qwen3.5:9b": (6 * GB, "b", 0),
                    "qwen3.5-ctx64k:9b": (6 * GB + 16, "b", 65536)})
    yield f
    f.srv.shutdown()


@pytest.fixture
def client(tmp_path, monkeypatch, ollama):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OLLAMA_KV_CACHE_TYPE", raising=False)
    monkeypatch.setattr(lm, "_card", [16 * lm.GIB])
    (tmp_path / "config.yaml").write_text(json.dumps({
        "workspace_root": str(tmp_path / "ws"), "auto_setup_agents": False, "comfyui": {"enabled": False},
        "ollama": {"autostart": False, "hosts": [{"name": "main", "url": ollama.url}]},
        "cli_agents": {"openclaw": {"bin": "no-such-openclaw"}, "hermes": {"bin": "no-such-hermes"}}}))

    def start():
        cfg = load_config(str(tmp_path / "config.yaml"))
        cfg["config_path"] = str(tmp_path / "config.yaml")
        cfg["gpu"].update(watch_s=0, host_check_s=0)
        return TestClient(create_app(cfg))
    with start() as c:
        c.restart = start
        c.portal.call(c.app.state.org.compute.refresh)
        yield c


def _rows(c):
    return {i["model"]: i for i in c.get("/api/install/catalog").json()["models"]["installed"]}


def _switch(c, model, on):
    return c.post("/api/install/model/switch", json={"model": model, "on": on})


def _uninstall(c, model, confirm=True):
    return c.post("/api/install/model/uninstall", json={"model": model, "host": "main", "confirm": confirm})


# ------------------------------------------------------------------ what a model takes
def test_context_memory_follows_the_models_shape():
    assert lm.context_memory(SHAPE, 16384) == 32 * 8 * 256 * 16384 * 2
    mixed = {**SHAPE, "x.full_attention_interval": 4}                  # only every 4th layer keeps the context
    assert lm.context_memory(mixed, 16384) == 8 * 8 * 256 * 16384 * 2
    sliding = {**SHAPE, "x.block_count": 2, "x.attention.sliding_window": 1024, "x.attention.head_count_kv": [8, 1],
               "x.attention.sliding_window_pattern": [True, False]}
    assert lm.context_memory(sliding, 16384) == 8 * 256 * 1024 * 2 + 1 * 256 * 16384 * 2
    assert lm.context_memory({}, 16384) is None
    short = {**SHAPE, "x.context_length": 32768}                       # Ollama never gives a model more than it can use
    assert lm.context_memory(short, 65536) == lm.context_memory(SHAPE, 32768)
    assert lm.context_memory({**SHAPE, "x.attention.head_count_kv": None}, 16384) is None      # there, but left empty


GEMMA3 = {"general.architecture": "gemma3", "gemma3.block_count": 48, "gemma3.attention.head_count": 16,
          "gemma3.attention.head_count_kv": 8, "gemma3.embedding_length": 3840, "gemma3.attention.key_length": 256,
          "gemma3.attention.value_length": 256, "gemma3.context_length": 131072, "gemma3.attention.sliding_window": 1024}


def test_a_window_without_a_pattern_is_not_counted_as_a_full_context(tmp_path, monkeypatch):
    monkeypatch.delenv("OLLAMA_KV_CACHE_TYPE", raising=False)
    cfg = make_cfg(tmp_path, mock=False)
    layer = 8 * 512 * 2
    assert lm.context_memory(GEMMA3, 65536) == layer * (8 * 65536 + 40 * 1024)                 # one layer in six is full
    assert lm.fit(lm.estimate(cfg, 8_100_000_000, GEMMA3, 16384), 12 * lm.GIB) == "fits"
    for arch, full in (("gemma2", 24), ("gptoss", 24)):                                        # every second one
        info = {k.replace("gemma3", arch): arch if k == "general.architecture" else v for k, v in GEMMA3.items()}
        assert lm.context_memory(info, 65536) == layer * (full * 65536 + (48 - full) * 1024)
    other = {k.replace("gemma3", "newer"): "newer" if k == "general.architecture" else v for k, v in GEMMA3.items()}
    assert lm.context_memory(other, 65536) is None and lm.context_memory(other, 1024) == 48 * layer * 1024
    seen = {"tags": {"m:12b": {"size": 8 * GB}}, "show": {"m:12b": {"info": other, "ctx": 0, "blob": ""}}, "loaded": {}}
    got = lm.memory_need(cfg, seen, "m:12b", 8 * lm.GIB)
    assert got["part"] and got["fit"] == "" and got["gb"] == 8.0                               # its weights; no claim


def test_fit():
    card = 16 * lm.GIB
    assert [lm.fit(x * lm.GIB, card) for x in (10, 15.5, 17)] == ["fits", "tight", "big"]
    assert lm.fit(GB, None) == "" == lm.fit(None, card)


def test_the_list_and_the_hermes_card_say_the_same_about_a_model(client, monkeypatch):
    monkeypatch.setattr(lm, "_card", [15 * lm.GIB])
    row = _rows(client)["qwen3.5-ctx64k:9b"]["memory"]                                         # 6 GB with a 64K context
    note = {m["model"]: m["note"] for m in client.get("/api/agents/models").json()["hermes"]["models"]}["qwen3.5:9b"]
    assert row["fit"] == "tight" and f"about {row['gb']:.0f} GB" in note and "nearly all" in note


def test_a_wrong_figure_from_ollama_is_not_shown(tmp_path):
    cfg = make_cfg(tmp_path, mock=False)
    seen = {"tags": {"m:12b": {"size": 8 * GB}}, "show": {"m:12b": {"info": SHAPE, "ctx": 0, "blob": ""}}, "loaded": {}}

    def need(**ps):
        seen["loaded"] = {"m:12b": ps} if ps else {}
        return lm.memory_need(cfg, seen, "m:12b", 16 * lm.GIB)
    assert need()["estimate"] and not need()["loaded"]
    odd = need(size=1_455_591_259, size_vram=1_455_591_259, context_length=16384)      # the weights are missing
    assert odd["estimate"] and odd["loaded"] and odd["gb"] > 8
    real = need(size=10 * GB, size_vram=10 * GB, context_length=16384)
    assert not real["estimate"] and real["gb"] == 9.3 and real["fit"] == "fits"
    part = need(size=10 * GB, size_vram=6 * GB, context_length=16384)
    assert part["spill"] == 3.7 and part["fit"] == "big"


def test_copies_share_one_download(client):
    d = client.get("/api/install/catalog").json()["models"]
    rows = {i["model"]: i for i in d["installed"]}
    assert d["machines"]["main"] == {"disk_gb": 10.0, "card_gb": 16}            # 4 + 6, not 16
    assert rows["qwen3.5:9b"]["shares_with"] == ["qwen3.5-ctx64k:9b"] and rows["mistral:7b"]["shares_with"] == []
    assert rows["qwen3.5-ctx64k:9b"]["memory"]["ctx"] == 65536 and rows["qwen3.5:9b"]["memory"]["ctx"] == 16384
    assert rows["qwen3.5-ctx64k:9b"]["memory"]["gb"] > rows["qwen3.5:9b"]["memory"]["gb"]


# ------------------------------------------------------------------ turning one off
def test_a_model_that_is_off_is_not_used_and_stays_off_after_a_restart(client, tmp_path):
    tiers = client.app.state.org.cfg["tiers"]
    assert tiers["local"]["model"].startswith("qwen3.5")
    r = _switch(client, "qwen3.5:9b", False)
    assert r.status_code == 200 and "mistral:7b instead" in r.json()["message"]
    assert {tiers[t]["model"] for t in ("local", "local_lead")} == {"mistral:7b"}
    assert tiers["openclaw"]["model"] == "ollama/mistral:7b"
    rows = _rows(client)
    assert not rows["qwen3.5:9b"]["on"] and "mistral:7b" in rows["qwen3.5:9b"]["instead"]
    assert rows["qwen3.5-ctx64k:9b"]["off_with"] == "qwen3.5:9b"                # a copy is the same model
    assert "workspace_root" in (tmp_path / "config.yaml").read_text() and "qwen" not in (tmp_path / "config.yaml").read_text()
    with client.restart() as c2:
        c2.portal.call(c2.app.state.org.compute.refresh)
        assert c2.app.state.org.cfg["tiers"]["local"]["model"] == "mistral:7b"
        assert _switch(c2, "qwen3.5:9b", True).status_code == 200
        assert c2.app.state.org.cfg["tiers"]["openclaw"]["model"] == "ollama/qwen3.5:9b"


def test_the_last_usable_model_cannot_be_turned_off(client):
    assert _switch(client, "mistral:7b", False).status_code == 200              # no tier runs it
    r = _switch(client, "qwen3.5:9b", False)
    assert r.status_code == 409 and "no local model left" in r.json()["detail"]
    assert _rows(client)["qwen3.5:9b"]["on"]
    r = _uninstall(client, "qwen3.5:9b")                                         # its copy can still run
    assert r.status_code == 200
    r = _uninstall(client, "qwen3.5-ctx64k:9b")
    assert r.status_code == 409 and "turned off" in r.json()["detail"]


def test_staff_and_tools_leave_a_model_that_is_off_alone(client):
    from workforce import memory, recommend
    from workforce.providers.base import ProviderError
    from workforce.providers.ollama import OllamaProvider
    from workforce.tools.base import ToolError
    from workforce.tools.media import ask_local_model, list_local_models
    org = client.app.state.org
    _switch(client, "qwen3.5:9b", False)
    assert recommend.capacity(org)["ollama"][0]["models"] == ["mistral:7b"]
    assert memory.local_brain(org).model == "mistral:7b"
    rt = SimpleNamespace(cfg=org.cfg, org=org)
    assert "qwen3.5" not in client.portal.call(list_local_models, rt, {})
    with pytest.raises(ToolError, match="turned qwen3.5:9b off"):
        asyncio.run(ask_local_model(rt, {"prompt": "x", "model": "qwen3.5:9b"}))
    with pytest.raises(ProviderError, match="turned off"):
        asyncio.run(OllamaProvider({"model": "qwen3.5:9b"}, org.cfg["ollama"]).chat("", [], []))


def test_after_a_restart_with_ollama_off_a_tier_waits_and_uses_the_stand_in(client, ollama, tmp_path, monkeypatch):
    from workforce.compute import ComputePool
    from workforce.providers.base import ProviderError
    from workforce.providers.ollama import OllamaProvider
    assert _switch(client, "qwen3.5:9b", False).status_code == 200
    cfg = load_config(str(tmp_path / "config.yaml"))        # the restart: what stands in isn't known yet
    tier = cfg["tiers"]["local"]
    tier["model"] = "qwen3.5:9b"
    pool, started, asked, sleep = ComputePool(cfg), [], [], asyncio.sleep
    host = pool.hosts[0]
    host.url = "http://127.0.0.1:9"                         # nothing answers there

    async def autostart(kind):
        started.append(kind)
        if len(started) == 2:
            host.url = ollama.url
        return ""

    async def stay(*a):
        pass

    async def post(self, payload):
        asked.append(payload["model"])
        return {"message": {"content": "hi"}}
    pool.autostart, pool._relocate = autostart, stay
    monkeypatch.setattr(OllamaProvider, "_post", post)
    monkeypatch.setattr(asyncio, "sleep", lambda s: sleep(min(s, 0.05)))

    def ask(wait_s):
        cfg["limits"]["local_outage_wait_s"] = wait_s
        pool._autostart_ts.clear()
        rt = SimpleNamespace(org=SimpleNamespace(compute=pool), agent=SimpleNamespace(activity=""), touch=lambda: None)
        return asyncio.run(OllamaProvider(tier, cfg["ollama"], rt).chat("", [], [])).text
    for wait_s in (0, 0.1):                                 # it never comes up: says that, not "no other model"
        with pytest.raises(ProviderError, match="no Ollama machine reachable"):
            ask(wait_s)
    assert started == ["ollama"] and not asked              # 0: fails at once, starts nothing
    pool._refreshed_at = 0
    assert ask(60) == "hi" and started == ["ollama"] * 2 and asked == ["mistral:7b"]
    cfg["ollama"]["models_off"].append("mistral:7b")
    tier["model"] = "qwen3.5:9b"
    with pytest.raises(ProviderError, match="no other to use"):
        ask(60)


def test_hermes_own_model_cannot_be_turned_off_under_it(client, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    (hermes / "config.yaml").write_text("model: {provider: custom, default: 'qwen3.5-ctx64k:9b'}")
    client.app.state.org.cfg["detected_agents"]["hermes"] = "hermes"
    assert _rows(client)["qwen3.5-ctx64k:9b"]["agent"] == "Hermes"
    r = _switch(client, "qwen3.5:9b", False)
    assert r.status_code == 409 and "on the Hermes card" in r.json()["detail"]
    _switch(client, "mistral:7b", False)
    got = client.get("/api/agents/models").json()["hermes"]
    assert got["current"] == "qwen3.5:9b" and got["fix"] == ""                  # it runs on the 64K copy
    assert {m["model"]: m["on"] for m in got["models"]} == {"mistral:7b": False, "qwen3.5:9b": True}
    assert "Hermes is set up to run on it" in _uninstall(client, "qwen3.5-ctx64k:9b", confirm=False).json()["ask"]


# ------------------------------------------------------------------ uninstalling
def test_uninstall_asks_first_then_deletes(client, ollama):
    ask = _uninstall(client, "qwen3.5:9b", confirm=False).json()["ask"]
    assert "frees no disk space" in ask and "qwen3.5-ctx64k:9b" in ask and "download it again" in ask
    assert "qwen3.5:9b" in ollama.models                                        # only asked
    assert "frees 4.0 GB" in _uninstall(client, "mistral:7b", confirm=False).json()["ask"]
    ollama.loaded["qwen3.5:9b"] = {"size": 7 * GB, "size_vram": 7 * GB}
    assert _uninstall(client, "qwen3.5:9b").status_code == 200
    assert ("/api/generate", "qwen3.5:9b") in ollama.asked and "qwen3.5:9b" not in ollama.models
    org = client.app.state.org
    assert "qwen3.5:9b" not in _rows(client) and "qwen3.5:9b" not in org.compute.hosts[0].models
    assert org.cfg["tiers"]["openclaw"]["model"] != "ollama/qwen3.5:9b"         # moved at once
    r = _uninstall(client, "qwen3.5-ctx64k:9b")
    assert "freed 6.0 GB" in r.json()["message"]
    assert _uninstall(client, "nothing:1b").status_code == 404
    assert "can't work until you download one" in _uninstall(client, "mistral:7b", confirm=False).json()["ask"]


def test_the_copy_of_an_uninstalled_model_stays_off(client, ollama):
    _switch(client, "qwen3.5:9b", False)
    tiers = client.app.state.org.cfg["tiers"]
    assert "qwen3.5-ctx64k:9b stays turned off" in _uninstall(client, "qwen3.5:9b", confirm=False).json()["ask"]
    assert "qwen3.5-ctx64k:9b stays turned off" in _uninstall(client, "qwen3.5:9b").json()["message"]
    row = _rows(client)["qwen3.5-ctx64k:9b"]
    assert not row["on"] and row["off_with"] == ""                              # off by itself: it has its own switch
    assert tiers["local"]["model"] == "mistral:7b" and tiers["openclaw"]["model"] == "ollama/mistral:7b"
    assert _switch(client, "qwen3.5-ctx64k:9b", True).status_code == 200
    assert _rows(client)["qwen3.5-ctx64k:9b"]["on"]


def test_uninstall_is_refused_while_in_use(client, ollama):
    h = client.app.state.org.compute.hosts[0]
    h.inflight = 1                                                              # a request is running on it
    ollama.loaded["qwen3.5-ctx64k:9b"] = {"size": 7 * GB}
    r = _uninstall(client, "qwen3.5-ctx64k:9b")
    assert r.status_code == 409 and "in use" in r.json()["detail"] and "qwen3.5-ctx64k:9b" in ollama.models
    h.inflight = 0
    assert _uninstall(client, "qwen3.5-ctx64k:9b").status_code == 200


def test_uninstall_is_refused_on_a_shared_card_and_during_a_download(tmp_path):
    from workforce.compute import ComputePool
    cfg = make_cfg(tmp_path, mock=False)
    pool = ComputePool(cfg)
    h = next(x for x in pool.hosts if x.kind == "ollama")
    g = pool._shared_lease(h)
    assert not lm.in_use(cfg, pool, h, "a:7b", True)
    g.waiting_keys[("a:7b", 16384)] += 1
    assert lm.in_use(cfg, pool, h, "a:7b", False) and not lm.in_use(cfg, pool, h, "b:7b", True)
    jobs = inst.Jobs()
    jobs.new("model", "b:7b", "Download b", host=h.name)
    seen = {"tags": {"b:7b": {"size": GB}}, "show": {}, "loaded": {}}
    with pytest.raises(lm.Refused, match="being downloaded"):
        lm.check_uninstall(cfg, pool, h, "b:7b", seen, jobs)


def test_an_uninstalled_model_only_comes_back_when_you_ask(client, ollama, tmp_path):
    for m in ("qwen3.5-ctx64k:9b", "qwen3.5:9b"):
        assert _uninstall(client, m).status_code == 200
    cfg = load_config(str(tmp_path / "config.yaml"))                            # remembered over a restart
    jobs = inst.Jobs(refuse=lambda m: lm.no_auto_download(cfg, m))
    job = jobs.new("model", "qwen3.5:9b", "Download for OpenClaw and Hermes")   # what agent_setup.ensure does
    assert job.status == "failed" and "uninstalled" in job.log[-1]
    assert jobs.new("model", "other:7b", "x").status == "running"
    r = client.post("/api/install/model", json={"model": "qwen3.5:9b"}).json()["job"]
    for _ in range(100):
        if "qwen3.5:9b" in ollama.models:
            break
        threading.Event().wait(0.05)
    assert r["status"] == "running" and "qwen3.5:9b" in ollama.models
    assert lm.read_choices(tmp_path / lm.CHOICES_FILE)["models_removed"] == ["qwen3.5-ctx64k:9b"]


def test_other_websites_cannot_change_models(client):
    evil = {"Origin": "https://evil.example"}
    assert client.post("/api/install/model/switch", json={"model": "mistral:7b", "on": False}, headers=evil).status_code == 403
    r = client.post("/api/install/model/uninstall", json={"model": "mistral:7b", "confirm": True}, headers=evil)
    assert r.status_code == 403


def test_the_demo_never_touches_a_real_ollama(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")

    def boom(*a, **k):
        raise AssertionError("the demo asked a real Ollama")
    monkeypatch.setattr(lm.httpx, "AsyncClient", boom)
    with TestClient(create_app(cfg)) as c:
        assert len(_rows(c)) == len(lm._DEMO)
        assert c.post("/api/install/model/uninstall", json={"model": "llama3.1:8b", "confirm": True}).status_code == 200
        assert "llama3.1:8b" not in _rows(c)
        assert "llama3.1:8b" not in [m["model"] for m in c.get("/api/agents/models").json()["hermes"]["models"]]
        assert _switch(c, "qwen2.5-coder:14b", False).status_code == 200
        assert not (tmp_path / lm.CHOICES_FILE).exists()


def test_a_model_that_was_never_downloaded_is_swapped_for_an_installed_one_on_its_first_use(client, ollama, tmp_path, monkeypatch):
    """Right after a start nobody has looked yet at what Ollama has, and a stand-in step failed with a bare 404."""
    import httpx

    from workforce.compute import ComputePool
    from workforce.providers.base import ProviderError
    from workforce.providers.ollama import OllamaProvider
    cfg = load_config(str(tmp_path / "config.yaml"))
    tier = cfg["tiers"]["local"]
    tier["model"] = "never-downloaded:32b"
    pool, asked = ComputePool(cfg), []
    pool.hosts[0].url = ollama.url

    async def post(self, payload):
        asked.append(payload["model"])
        if payload["model"] == "never-downloaded:32b":
            req = httpx.Request("POST", "http://x/api/chat")
            raise httpx.HTTPStatusError("404 Not Found", request=req, response=httpx.Response(404, request=req))
        return {"message": {"content": "hi"}}
    monkeypatch.setattr(OllamaProvider, "_post", post)
    rt = SimpleNamespace(org=SimpleNamespace(compute=pool), agent=SimpleNamespace(activity=""), touch=lambda: None)
    assert asyncio.run(OllamaProvider(tier, cfg["ollama"], rt).chat("", [], [])).text == "hi"
    assert asked[0] == "never-downloaded:32b" and len(asked) == 2 and asked[1] == tier["model"] != asked[0]
    asked.clear()
    with pytest.raises(ProviderError, match="never-downloaded"):      # no machine pool to ask: says so, and tries once
        asyncio.run(OllamaProvider({"model": "never-downloaded:32b"}, cfg["ollama"]).chat("", [], []))
    assert len(asked) == 1


def test_mac_model_recommendations_follow_local_architecture(monkeypatch):
    from workforce.setup_api import recommended_models

    monkeypatch.setattr(lm, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(lm, "platform", SimpleNamespace(machine=lambda: "x86_64"))
    host = SimpleNamespace(kind="ollama", url="http://localhost:11434")
    org = SimpleNamespace(cfg={}, compute=SimpleNamespace(hosts=[host]))
    assert lm._read_card() is None
    assert recommended_models(org, set(), None) == []
    host.url = "http://remote.invalid:11434"
    assert recommended_models(org, set(), None)
    host.url = "http://localhost:11434"
    org.cfg["mock_mode"] = True
    assert recommended_models(org, set(), 16)
    org.cfg["mock_mode"] = False
    lm.platform.machine = lambda: "arm64"
    monkeypatch.setattr(lm, "os", SimpleNamespace(sysconf={"SC_PAGE_SIZE": 16384, "SC_PHYS_PAGES": 1048576}.get))
    assert lm._read_card() == 12 * lm.GIB
    assert recommended_models(org, set(), 12)
