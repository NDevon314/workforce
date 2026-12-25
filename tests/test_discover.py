"""Finding Ollama/ComfyUI already on this computer, and setting up OpenClaw/Hermes on them."""
import asyncio
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import agent_setup, discover, local_models
from workforce import installer as inst
from workforce.compute import ComputePool, Host
from workforce.server import create_app


def test_candidate_urls():
    env = {"OLLAMA_HOST": "0.0.0.0:11434", "COMFYUI_URL": "localhost:8001"}
    o = discover.candidate_urls("ollama", ["http://localhost:11434", "http://192.168.1.50:11434"], env)
    assert o[0] == "http://localhost:11434" and "http://192.168.1.50:11434" not in o
    assert o == ["http://localhost:11434"]          # OLLAMA_HOST=0.0.0.0 and the default are the same place
    c = discover.candidate_urls("comfyui", ["http://127.0.0.1:8188"], env)
    assert c[:2] == ["http://127.0.0.1:8188", "http://localhost:8001"] and "http://127.0.0.1:8000" in c
    assert discover.is_local_url("http://127.0.0.1:8000") and not discover.is_local_url("http://10.0.0.2:8188")


def _touch(p, text=""):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_find_comfy_folders(tmp_path):
    root = tmp_path / "Desktop"
    port = root / "ComfyUI_windows_portable"
    _touch(port / "run_nvidia_gpu.bat")
    _touch(port / "ComfyUI" / "main.py")
    _touch(port / "ComfyUI" / "models" / "checkpoints" / "sd_xl_turbo.safetensors")
    man = root / "comfy-git"
    _touch(man / "main.py")
    (man / "comfy").mkdir()
    _touch(man / "venv" / "bin" / "python")
    sm = root / "StabilityMatrix"
    _touch(sm / "Data" / "Packages" / "ComfyUI" / "main.py")
    _touch(root / "comfy-notes" / "readme.txt")     # has "comfy" in its name but isn't ComfyUI
    _touch(root / "Photos" / "main.py")             # not looked at
    found = discover.find_comfy_installs(roots=[root, tmp_path / "missing"])
    kinds = {f["kind"]: f for f in found}
    assert set(kinds) == {"portable", "manual", "stabilitymatrix"}
    assert kinds["portable"]["start"][0].endswith("run_nvidia_gpu.bat")
    assert kinds["manual"]["start"][1] == "main.py" and "venv" in kinds["manual"]["start"][0]
    assert discover.checkpoints_on_disk(kinds["portable"]["comfy_dir"]) == ["sd_xl_turbo.safetensors"]


def test_picking_models_and_checkpoints():
    have = ["llama3.1:8b", "qwen2.5-coder:7b", "nomic-embed-text:latest", "qwen2.5:32b"]
    assert discover.pick_model("qwen2.5-coder:14b", have) == "qwen2.5-coder:7b"      # same family, smaller
    assert discover.pick_model("qwen2.5:72b", have) == "llama3.1:8b"                 # same family is 32b, over the cap
    assert discover.pick_model("mistral:7b", have) == "qwen2.5-coder:7b"                # largest that isn't bigger
    assert discover.pick_model("llama3.1:8b", have) is None                           # installed: keep it
    assert discover.pick_model("x:7b", ["nomic-embed-text:latest"]) is None           # embeddings only: keep
    assert discover.pick_checkpoint("sd_xl_base_1.0.safetensors", ["v1-5.ckpt", "juggernautXL.safetensors"]) == "juggernautXL.safetensors"
    assert discover.pick_checkpoint("a.safetensors", ["a.safetensors"]) is None
    old = {"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["a.safetensors", "b.ckpt"]]}}}}
    new = {"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": ["COMBO", {"options": ["c.safetensors"]}]}}}}
    assert discover.parse_checkpoint_list(old) == ["a.safetensors", "b.ckpt"]
    assert discover.parse_checkpoint_list(new) == ["c.safetensors"]
    assert discover.parse_checkpoint_list({}) == []


def test_adapt_uses_installed_and_switches_back():
    cfg = {"tiers": {"local": {"provider": "ollama", "model": "qwen2.5-coder:14b"},
                     "openclaw": {"provider": "cli_agent", "model": "ollama/qwen3.5:9b"},
                     "senior": {"provider": "anthropic", "model": "claude"}},
           "comfyui": {"checkpoint": "sd_xl_base_1.0.safetensors"}}
    ol = Host("main", "http://127.0.0.1:11434", "ollama", up=True, models=["llama3.1:8b"])
    cu = Host("main", "http://127.0.0.1:8000", "comfyui", up=True, checkpoints=["dreamshaperXL.safetensors"])
    notes = discover.adapt(cfg, [ol, cu])
    assert cfg["tiers"]["local"]["model"] == "llama3.1:8b" and cfg["tiers"]["local"]["wanted_model"] == "qwen2.5-coder:14b"
    assert cfg["tiers"]["openclaw"]["model"] == "ollama/llama3.1:8b"
    assert cfg["comfyui"]["checkpoint"] == "dreamshaperXL.safetensors" and len(notes) == 3
    assert cfg["tiers"]["senior"]["model"] == "claude"
    assert inst.tier_models(cfg)[0]["model"] == "qwen2.5-coder:14b"     # Setup still offers the configured one
    ol.models.append("qwen2.5-coder:14b")
    discover.adapt(cfg, [ol, cu])
    assert cfg["tiers"]["local"]["model"] == "qwen2.5-coder:14b" and "wanted_model" not in cfg["tiers"]["local"]
    assert cfg["tiers"]["openclaw"]["model"] == "ollama/llama3.1:8b"     # qwen3.5:9b still not installed
    assert discover.adapt(cfg, [ol, cu]) == []                          # nothing more to change


def test_krea2_workflow_when_no_checkpoints():
    cfg = {"tiers": {}, "comfyui": {"checkpoint": "sd_xl_base_1.0.safetensors", "default_workflow": "txt2img.json"}}
    cu = Host("main", "http://127.0.0.1:8188", "comfyui", up=True, unets=["krea2_turbo_fp8_scaled.safetensors"])
    notes = discover.adapt(cfg, [cu])
    assert cfg["comfyui"]["default_workflow"] == "krea2_turbo.json" and notes
    assert cfg["comfyui"]["checkpoint"] == "sd_xl_base_1.0.safetensors"     # untouched: the workflow doesn't use it
    cu.checkpoints = ["dreamshaperXL.safetensors"]                          # a checkpoint appears: back to txt2img
    discover.adapt(cfg, [cu])
    assert cfg["comfyui"]["default_workflow"] == "txt2img.json" and "wanted_workflow" not in cfg["comfyui"]
    from pathlib import Path
    from workforce.tools.media import render_workflow
    wf = render_workflow((Path(discover.__file__).parent / "workflows" / "krea2_turbo.json").read_text(encoding="utf-8"),
                         {"prompt": 'a "cat" line art', "negative": "", "width": 832, "height": 1248, "steps": 25, "seed": 7, "checkpoint": "x"})
    assert wf["8"]["inputs"]["seed"] == 7 and wf["8"]["inputs"]["steps"] == 8 and wf["7"]["inputs"]["width"] == 832
    assert wf["5"]["inputs"]["text"] == 'a "cat" line art'


def test_pool_finds_comfy_desktop_on_its_port(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, mock=False)
    cfg["comfyui"]["checkpoint"] = "sd_xl_base_1.0.safetensors"

    def handler(req: httpx.Request):
        port = req.url.port
        if port == 8000 and req.url.path == "/system_stats":
            return httpx.Response(200, json={"devices": [{"name": "RTX 3060", "vram_free": 8e9}]})
        if port == 8000 and req.url.path == "/object_info/CheckpointLoaderSimple":
            return httpx.Response(200, json={"CheckpointLoaderSimple": {"input": {"required": {"ckpt_name": [["realvisXL.safetensors"]]}}}})
        if port == 11434 and req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "llama3.1:8b"}]})
        raise httpx.ConnectError("refused", request=req)

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(*a, **{**k, "transport": httpx.MockTransport(handler)}))
    pool = ComputePool(cfg)
    asyncio.run(pool.refresh())
    comfy = next(h for h in pool.hosts if h.kind == "comfyui")
    assert comfy.up and comfy.url == "http://127.0.0.1:8000" and comfy.gpu == "RTX 3060"
    assert cfg["comfyui"]["checkpoint"] == "realvisXL.safetensors"
    assert any("8000" in n for n in pool.notes)
    assert cfg["tiers"]["local"]["model"] == "llama3.1:8b"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    for v in ("OPENCLAW_CONFIG_PATH", "OPENCLAW_STATE_DIR", "HERMES_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(v, raising=False)
    return h


def test_agent_readiness(home):
    assert not agent_setup.openclaw_state()["ready"] and not agent_setup.hermes_state()["ready"]
    _touch(home / ".openclaw" / "openclaw.json", '{ models: { providers: { anthropic: {} } } }')
    assert "not with Ollama" in agent_setup.openclaw_state()["detail"]
    _touch(home / ".openclaw" / "openclaw.json", '{ agents: { defaults: { model: { primary: "ollama/qwen3.5:9b" } } } }')
    assert agent_setup.openclaw_state()["ready"]
    _touch(home / ".hermes" / "config.yaml", "model:\n  provider: auto\n")
    assert not agent_setup.hermes_state()["ready"]
    _touch(home / ".hermes" / "config.yaml", "model:\n  provider: custom\n  default: llama3.1:8b\n  base_url: http://127.0.0.1:11434/v1\n")
    assert agent_setup.hermes_state()["ready"]
    (home / ".hermes" / "config.yaml").unlink()
    _touch(home / "AppData" / "Local" / "hermes" / "config.yaml", 'model:\n  default: "mimo-v2.6-ctx64k:9b"\n')
    import os as _os
    _os.environ["LOCALAPPDATA"] = str(home / "AppData" / "Local")     # where Hermes lives on Windows
    try:
        assert agent_setup.hermes_state()["ready"]
    finally:
        del _os.environ["LOCALAPPDATA"]
    cfg = {"tiers": {"openclaw": {"model": "ollama/qwen3.5:9b"}, "local": {"model": "qwen2.5-coder:14b"}}}
    assert agent_setup.agent_model(cfg, ["llama3.1:8b"]) == "llama3.1:8b"
    assert agent_setup.agent_model(cfg, []) == "qwen3.5:9b"
    # Nothing on the list, but a close model is downloaded: use it rather than download another.
    mine = ["mimo-v2.6:9b", "gemma4:12b", "hf.co/someone/Qwen3.8-27B-GGUF:IQ3_M"]
    assert agent_setup.agent_model(cfg, mine) == "mimo-v2.6:9b"
    assert agent_setup.agent_model({**cfg, "ollama": {"models_off": ["mimo-v2.6:9b"]}}, mine) != "mimo-v2.6:9b"
    assert agent_setup.agent_model({**cfg, "ollama": {"models_off": ["llama3.1:8b"]}}, ["llama3.1:8b", "gemma4:12b"]) == "gemma4:12b"
    assert discover.pick_model("qwen2.5-coder:14b", mine) == "gemma4:12b"
    assert discover.pick_model("qwen2.5:32b", mine) == "gemma4:12b"          # stand-ins stay small enough to be quick
    assert discover.pick_model("qwen2.5:32b", ["hf.co/someone/Qwen3.8-27B-GGUF:IQ3_M"]) == "hf.co/someone/Qwen3.8-27B-GGUF:IQ3_M"


@pytest.mark.skipif(sys.platform == "win32", reason="fake agents are shell scripts")
def test_workforce_sets_up_both_agents(tmp_path, home, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.txt"
    fake = {
        "openclaw": f'echo "openclaw $*" >> {calls}\nmkdir -p "$HOME/.openclaw"\n'
                    'echo "{ agents: { defaults: { model: { primary: \\"ollama/x\\" } } } }" > "$HOME/.openclaw/openclaw.json"\n',
        "hermes": f'echo "hermes $*" >> {calls}\nmkdir -p "$HOME/.hermes"\n'
                  'if [ "$3" = "model.default" ]; then printf "model:\\n  provider: custom\\n  default: %s\\n" "$4" > "$HOME/.hermes/config.yaml"; fi\n',
    }
    for name, body in fake.items():
        p = bin_dir / name
        p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    cfg = make_cfg(tmp_path, mock=False)
    cfg["cli_agents"]["openclaw"]["bin"] = "openclaw"
    cfg["cli_agents"]["hermes"]["bin"] = "hermes"

    async def fake_local(compute, jobs_for):
        return "http://127.0.0.1:11434"

    async def fake_models(url):
        return ["qwen3.5:9b"]

    async def fake_ctx(url, base, job, ctx=65536):
        return "qwen3.5-ctx64k:9b"

    monkeypatch.setattr(agent_setup, "local_ollama", fake_local)
    monkeypatch.setattr(agent_setup, "ollama_models", fake_models)
    monkeypatch.setattr(agent_setup, "make_ctx_model", fake_ctx)
    notes, jobs = [], inst.Jobs()
    st = asyncio.run(agent_setup.ensure(cfg, ComputePool(cfg), jobs, notes.append))
    log = calls.read_text(encoding="utf-8")
    assert "openclaw onboard --non-interactive --accept-risk --skip-health --mode local --auth-choice ollama" in log
    assert "--custom-base-url http://127.0.0.1:11434 --custom-model-id qwen3.5:9b" in log
    assert "hermes config set model.base_url http://127.0.0.1:11434/v1" in log
    assert "hermes config set model.default qwen3.5-ctx64k:9b" in log
    assert st["openclaw"]["ready"] and st["hermes"]["ready"]
    assert all(j.status == "done" for j in jobs.items.values()) and len(notes) == 2
    # Already set up: nothing runs again.
    calls.write_text("", encoding="utf-8")
    asyncio.run(agent_setup.ensure(cfg, ComputePool(cfg), jobs, notes.append))
    assert calls.read_text(encoding="utf-8") == ""


BIG = "hf.co/someone/Demo-27B-GGUF:IQ3_M"
TAGS = [{"name": "qwen3.5:9b", "size": 6_500_000_000, "capabilities": ["completion", "tools"]},
        {"name": "qwen3.5-ctx64k:9b", "size": 6_500_000_000, "capabilities": ["completion", "tools"]},
        {"name": BIG, "size": 13_200_000_000, "capabilities": ["completion", "tools"], "details": {"context_length": 262144}},
        {"name": "small-window:14b", "size": 9_000_000_000, "details": {"context_length": 32768}},
        {"name": "talker:3b", "size": 2_000_000_000, "capabilities": ["completion"]},
        {"name": "finder:latest", "size": 300_000_000, "capabilities": ["embedding"]},
        {"name": "nomic-embed-text:latest", "size": 300_000_000}]


def _shape(arch="llama", **kv):
    """/api/show's model_info for an 8B of the usual kind: 32 layers that all keep the whole context."""
    d = {"block_count": 32, "attention.head_count": 32, "attention.head_count_kv": 8, "embedding_length": 4096,
         "context_length": 262144, **kv}
    return {"general.architecture": arch, **{f"{arch}.{k}": v for k, v in d.items()}}


def _seen(tags, **show):
    """What local_models.look returns; show: {name: model_info, or the context size saved in the model}."""
    mixed = _shape("mixed", full_attention_interval=4)          # like the 9B and 27B: one layer in four keeps the context
    by = {t["name"]: show.get(t["name"], mixed) for t in tags}
    return {"tags": {t["name"]: t for t in tags}, "loaded": {},
            "show": {n: {"info": mixed if isinstance(s, int) else s, "ctx": s if isinstance(s, int) else 0, "blob": ""}
                     for n, s in by.items()}}


def test_names_of_long_memory_copies():
    assert agent_setup.ctx_name("qwen3.5:9b") == "qwen3.5-ctx64k:9b" and agent_setup.ctx_name("demo") == "demo-ctx64k:latest"
    assert agent_setup.ctx_name(BIG) == "hf.co/someone/Demo-27B-GGUF-ctx64k:IQ3_M"
    assert agent_setup.ctx_name("registry:5000/me/demo:7b") == "registry:5000/me/demo-ctx64k:7b"   # a port is not a tag
    assert agent_setup.ctx_name("qwen3.5-ctx64k:9b") == "qwen3.5-ctx64k:9b"                        # no copy of a copy
    long = agent_setup.ctx_name(f"hf.co/someone/{'x' * 90}:Q4")
    assert len(long.split("/")[-1].split(":")[0]) == 80 and long.endswith("-ctx64k:Q4")


def test_the_memory_warning_follows_the_models_shape(monkeypatch):
    monkeypatch.delenv("OLLAMA_KV_CACHE_TYPE", raising=False)

    def note(size, info, gib=12):
        return agent_setup.model_note({}, {"name": "m", "size": size}, {"info": info}, gib << 30)
    assert "about 13 GB" in note(4_900_000_000, _shape()) and "more than your 12 GB" in note(4_900_000_000, _shape())
    assert "nearly all of what your 16 GB" in note(6_500_000_000, _shape(), 16)
    gemma = _shape("gemma3", **{"block_count": 48, "attention.key_length": 256, "attention.value_length": 256,
                                "attention.sliding_window": 1024})
    assert note(6_000_000_000, gemma) == ""                                                   # a window, and no pattern
    assert note(6_000_000_000, {**_shape("newer"), "newer.attention.sliding_window": 1024}) == "" == note(6_000_000_000, {})
    assert "at least 19 GB, more than your 16 GB" in note(20_000_000_000, {}, 16)              # the file alone is too big
    small = note(9_000_000_000, _shape(context_length=32768, block_count=48))                 # it never gets more than 32K
    assert "about 15 GB with a 32K memory" in small and "only remember 32K" in small


def test_hermes_without_its_64k_copy_can_be_fixed(tmp_path, home, monkeypatch):
    monkeypatch.delenv("OLLAMA_KV_CACHE_TYPE", raising=False)
    cfg, conf = make_cfg(tmp_path, mock=False), home / ".hermes" / "config.yaml"

    def choices(name, *models, **show):
        _touch(conf, f"model: {{provider: custom, default: '{name}'}}")
        return agent_setup.model_choices(cfg, _seen([{"name": m, "size": 10 ** 9} for m in models], **show))
    got = choices(BIG, BIG, agent_setup.ctx_name(BIG))                                        # picked in Hermes' own list
    assert got["current"] == BIG and "without its 64K copy" in got["fix"]
    assert choices("demo-ctx64k:7b", "demo:7b", "demo-ctx64k:7b")["fix"] == ""
    assert choices("demo-ctx64k", "demo:latest", "demo-ctx64k:latest")["fix"] == ""           # Ollama's default tag
    assert choices("mine:7b", "mine:7b", **{"mine:7b": 65536})["fix"] == ""                   # has the 64K saved in it
    gone = choices("demo-ctx64k:7b", "demo:7b")                                               # the copy was uninstalled
    assert gone["current"] == "demo:7b" and "isn't installed any more" in gone["fix"]
    cfg["ollama"]["models_off"] = ["demo:7b"]
    off = choices("demo:7b", "demo:7b", "other:7b")
    assert off["fix"] == "" and [(m["model"], m["on"]) for m in off["models"]] == [("demo:7b", False), ("other:7b", True)]
    assert "turned off" in off["models"][0]["note"]


def test_models_hermes_can_use(tmp_path, home, monkeypatch):
    monkeypatch.delenv("OLLAMA_KV_CACHE_TYPE", raising=False)
    cfg = make_cfg(tmp_path, mock=False)
    _touch(home / ".hermes" / "config.yaml", "model: {provider: custom, default: 'qwen3.5-ctx64k:9b'}")
    got = agent_setup.model_choices(cfg, _seen(TAGS, **{BIG: _shape("mixed", full_attention_interval=4, block_count=64)}),
                                    card=16 << 30)
    notes = {m["model"]: m["note"] for m in got["models"]}
    assert got["current"] == "qwen3.5:9b"                           # shown as the original, not as our copy
    assert list(notes) == [BIG, "qwen3.5:9b", "small-window:14b", "talker:3b"]       # no copies, no embedding models
    assert "about 17 GB" in notes[BIG] and "16 GB graphics card" in notes[BIG] and "slow" in notes[BIG]
    assert notes["qwen3.5:9b"] == "" and "32K" in notes["small-window:14b"] and "tools" in notes["talker:3b"]
    for card in (None, 24 << 30):
        assert {m["model"]: m["note"] for m in agent_setup.model_choices(cfg, _seen(TAGS), card)["models"]}[BIG] == ""
    only_copy = agent_setup.model_choices(cfg, _seen([TAGS[1]]))    # the original was deleted: the copy is a model
    assert only_copy["current"] == "qwen3.5-ctx64k:9b" == only_copy["models"][0]["model"]


@pytest.fixture
def hermes(tmp_path, home, monkeypatch):
    """Hermes installed, with a fake `hermes config set` that edits its real settings file format."""
    cfg = make_cfg(tmp_path, mock=False)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    path, calls, made = home / "hh" / "config.yaml", [], []
    monkeypatch.setenv("HERMES_HOME", str(path.parent))
    monkeypatch.setattr("workforce.config.detect_agents", lambda c: c.update(detected_agents={"hermes": True}))
    tags = list(TAGS)

    async def fake_run(argv, job, timeout=600):
        assert argv[1:3] == ["config", "set"]
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else {}
        *folders, last = argv[3].split(".")
        at = data
        for f in folders:
            at = at.setdefault(f, {})
        at[last] = argv[4]
        _touch(path, yaml.safe_dump(data))
        calls.append(argv[3])
        return 0

    async def fake_models(url):
        return [t["name"] for t in tags] if setup.answers else None

    async def fake_ctx(url, base, job, ctx=65536):
        made.append(base)
        return agent_setup.ctx_name(base, ctx)

    async def fake_local(compute, jobs_for):
        return "http://localhost:11434"

    for name, fn in (("run", fake_run), ("ollama_models", fake_models), ("make_ctx_model", fake_ctx), ("local_ollama", fake_local)):
        monkeypatch.setattr(agent_setup, name, fn)

    def setup(**kw):
        jobs = inst.Jobs()
        calls.clear()
        asyncio.run(agent_setup.ensure(cfg, ComputePool(cfg), jobs, lambda note: None, only=["hermes"], **kw))
        return next(iter(jobs.items.values()), None)
    setup.path, setup.calls, setup.made, setup.tags, setup.cfg, setup.answers = path, calls, made, tags, cfg, True
    return setup


def test_the_model_chosen_for_hermes_is_used_and_kept(hermes):
    assert hermes().status == "done" and hermes.made == ["qwen3.5:9b"]               # Workforce's own pick
    assert hermes(model=BIG, force=True).status == "done"
    data = yaml.safe_load(hermes.path.read_text(encoding="utf-8"))
    assert data["model"]["default"] == "hf.co/someone/Demo-27B-GGUF-ctx64k:IQ3_M" and data["model"]["provider"] == "custom"
    hermes.tags.append({"name": data["model"]["default"]})
    assert hermes() is None                                                          # a restart leaves it alone
    assert hermes(force=True).status == "done" and hermes.made[-1] == BIG            # so does "Set up again"
    gone = hermes(model="deleted:7b", force=True)                                    # not downloaded behind your back
    assert gone.status == "failed" and "isn't installed" in gone.log[-1] and not hermes.calls


def test_hermes_never_gets_a_model_that_is_off(hermes):
    oc = hermes.cfg["ollama"]
    oc["models_off"] = ["qwen3.5:9b"]
    assert hermes().status == "done" and hermes.made == ["talker:3b"]                # not the one it would pick first
    refused = hermes(model="qwen3.5:9b", force=True)
    assert refused.status == "failed" and "turned off" in refused.log[-1] and not hermes.calls
    oc["models_off"] = ["talker:3b"]                                                 # "Set up again" leaves it too
    assert hermes(force=True).status == "done" and hermes.made[-1] == "qwen3.5:9b"
    oc["models_off"] = [t["name"] for t in hermes.tags]
    none = hermes(force=True)
    assert none.status == "failed" and "turned off" in none.log[-1]


def test_an_installed_model_is_not_refused_as_uninstalled(hermes):
    oc = hermes.cfg["ollama"]
    oc["models_removed"], oc["models_off"] = [BIG, "gone:7b"], [agent_setup.ctx_name(BIG)]     # back through `ollama pull`
    assert hermes(model=BIG, force=True).status == "done"
    assert oc["models_removed"] == ["gone:7b"] and oc["models_off"] == []
    assert not local_models.no_auto_download(hermes.cfg, BIG)
    hermes.answers = False
    silent = hermes(model=BIG, force=True)
    assert silent.status == "failed" and "stopped answering" in silent.log[-1]


def test_hermes_own_picker_gets_ollama_as_a_named_provider(hermes):
    hermes()
    data = yaml.safe_load(hermes.path.read_text(encoding="utf-8"))
    assert data["providers"] == {"workforce-ollama": {"name": "Ollama (this computer)", "context_length": "65536",
                                                      "base_url": "http://localhost:11434/v1"}}
    hermes(force=True)
    assert not [c for c in hermes.calls if c.startswith("providers.")]               # once is enough
    _touch(hermes.path, "providers: {mine: {api: 'http://127.0.0.1:11434/v1/'}}")    # the boss already has one
    hermes(force=True)
    assert list(yaml.safe_load(hermes.path.read_text(encoding="utf-8"))["providers"]) == ["mine"]


def test_hermes_model_endpoints(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    asked = {}

    async def fake_ensure(cfg, compute, jobs, notify, **kw):
        asked.update(kw)

    with TestClient(create_app(cfg)) as c:
        got = c.get("/api/agents/models").json()["hermes"]
        assert got["current"] in [m["model"] for m in got["models"]] and got["fix"] == ""
        assert c.post("/api/agents/setup", json={"key": "hermes", "model": BIG}).json()["ok"]
        assert c.post("/api/agents/setup", json={"key": "openclaw", "model": BIG}).status_code == 400
        assert c.post("/api/agents/setup", json={"key": "hermes", "model": "no good; name"}).status_code == 400
        monkeypatch.setattr(agent_setup, "ensure", fake_ensure)
        cfg["mock_mode"] = False
        assert c.post("/api/agents/setup", json={"key": "hermes", "model": BIG}).json()["ok"]
        cfg["mock_mode"] = True
    assert asked == {"only": ["hermes"], "force": True, "model": BIG}


CHOOSER_JS = r"""
const asked = [], bySel = {}, agents = { innerHTML: "" };
let answer;
const el = (o) => Object.assign({ dataset: {}, matches: () => false, style: {} }, o);
const other = el({ innerHTML: "", value: "", addEventListener() {} });
globalThis.document = { activeElement: null, addEventListener() {}, querySelector: (s) => bySel[s] || null, querySelectorAll: () => [] };
const $ = (s) => s === "#agents" ? agents : other, esc = String, msg = () => {}, loadStatus = () => {};
const CATALOG = { items: [{ key: "hermes", name: "Hermes", installed: true, what: "", ready: { ready: true, detail: "" } }],
  models: { hosts: [], installed: [], recommended: [], tier_models: [] }, jobs: [] };
const call = async (method, url) => { asked.push(url); return url.endsWith("catalog") ? CATALOG : new Promise((r) => { answer = r; }); };
%s
(async () => {
  await Promise.race([loadCatalog(), new Promise((r) => setTimeout(r, 200))]);
  const early = agents.innerHTML.includes("Hermes") && !agents.innerHTML.includes("data-agentmodel");
  answer({ hermes: { current: "a:7b", fix: "No copy.", models: [{ model: "a:7b", size_gb: 4, on: true, note: "" },
    { model: "b:7b", size_gb: 4, on: false, note: "It's off." }, { model: "c:7b", size_gb: 4, on: true, note: "Too big." }] } });
  await new Promise((r) => setTimeout(r, 20));
  const html = agents.innerHTML, button = el({ disabled: false }), note = el({ textContent: "", hidden: true });
  const list = el({ dataset: { agentmodel: "hermes" }, value: "c:7b", matches: () => true });
  bySel['[data-usemodel="hermes"]'] = button; bySel['[data-modelnote="hermes"]'] = note;
  document.activeElement = list;
  pickModel(list);
  const c = [note.textContent, button.disabled], kept = agents.innerHTML === html;
  list.value = "b:7b"; pickModel(list);
  console.log(JSON.stringify({ early, kept, c, off: button.disabled,
    fixable: /data-usemodel="hermes" >/.test(html) && html.includes("No copy."), marked: /value="b:7b" disabled>[^<]*turned off/.test(html) }));
})();
"""


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_the_page_draws_the_cards_first_and_keeps_the_keyboard_in_the_list():
    js = (Path(__file__).resolve().parent.parent / "static" / "setup.js").read_text(encoding="utf-8")
    part = js[js.index("let CAT = null"):js.index("async function pull(model)")]
    out = subprocess.run(["node", "-"], input=CHOOSER_JS.replace("%s", part).encode(), capture_output=True, timeout=30)
    assert out.returncode == 0, out.stderr.decode()
    assert json.loads(out.stdout) == {"early": True, "kept": True, "c": ["Too big.", False], "off": True, "fixable": True,
                                      "marked": True}


def test_setup_endpoints_demo(tmp_path):
    cfg = make_cfg(tmp_path)
    with TestClient(create_app(cfg)) as c:
        d = c.get("/api/setup/discover").json()
        assert d["mock"] and d["comfy_installs"] and "agents" in d
        assert c.post("/api/agents/setup", json={}).json()["ok"]
        assert c.post("/api/agents/setup", json={"key": "nope"}).status_code == 400
        assert c.post("/api/setup/start", json={"what": "ollama"}).json()["ok"]
        cat = c.get("/api/install/catalog").json()
        oc = next(i for i in cat["items"] if i["key"] == "openclaw")
        assert oc["ready"]["ready"] is True
        assert any(t["model"] == "qwen3.5:9b" for t in cat["models"]["tier_models"])
        assert c.post("/api/agents/setup", json={}, headers={"Origin": "https://evil.example"}).status_code == 403


def test_tier_models_show_stand_ins_and_port_fallback():
    cfg = {"tiers": {"local": {"provider": "ollama", "model": "gemma4:12b", "wanted_model": "qwen2.5-coder:14b"},
                     "openclaw": {"provider": "cli_agent", "model": "ollama/mimo-v2.6:9b", "wanted_model": "ollama/qwen3.5:9b"},
                     "junior": {"provider": "anthropic", "model": "claude-haiku-5-5"}}}
    rows = {r["model"]: r for r in inst.tier_models(cfg)}
    assert rows["qwen2.5-coder:14b"]["using"] == {"local": "gemma4:12b"}
    assert rows["qwen3.5:9b"]["using"] == {"openclaw": "mimo-v2.6:9b"}
    assert inst.tiers_using(cfg) == {"gemma4:12b": ["local"], "mimo-v2.6:9b": ["openclaw"]}
    import socket
    from workforce.app import free_port, port_free
    p = free_port()
    assert port_free(p)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", p))
        s.listen()
        assert not port_free(p)


def test_manual_comfy_start_turns_off_pinned_memory_when_supported(tmp_path):
    man = tmp_path / "ComfyUI"
    _touch(man / "main.py")
    _touch(man / "venv" / "bin" / "python")
    (man / "comfy").mkdir()
    (man / "comfy" / "cli_args.py").write_text('parser.add_argument("--fast")\n', encoding="utf-8")
    old = discover.find_comfy_installs(roots=[tmp_path])[0]
    assert old["start"][1:] == ["main.py"]          # an older ComfyUI would refuse an unknown flag
    (man / "comfy" / "cli_args.py").write_text('parser.add_argument("--disable-pinned-memory")\n', encoding="utf-8")
    new = discover.find_comfy_installs(roots=[tmp_path])[0]
    assert new["start"][1:] == ["main.py", "--disable-pinned-memory"]


def _fake_comfy(tmp_path):
    c = tmp_path / "Comfy Install" / "ComfyUI"
    (c / "comfy").mkdir(parents=True)
    (c / "comfy" / "cli_args.py").write_text("parser.add_argument('--disable-pinned-memory')")
    (c / "main.py").write_text("")
    py = c / ".venv" / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
    py.parent.mkdir(parents=True)
    py.write_text("")
    return c, py


def test_comfy_is_started_the_way_it_last_ran(tmp_path, monkeypatch):
    c, py = _fake_comfy(tmp_path)
    q = '"' if os.name == "nt" else "'"
    lines = [f"{q}{py}{q} other.py --port 8188",
             f"{q}{py}{q} -s main.py --port 8189",
             f"{q}{py}{q} -s main.py --port 8188 --output-directory {q}D:/Shared Out{q}"]
    hit = discover.comfy_command_from(lines, 8188)
    assert hit["cwd"] == str(c) and hit["argv"][-1] == "D:/Shared Out" and "main.py" in hit["argv"]
    assert discover.comfy_command_from(lines, 8000) is None

    saved = tmp_path / "comfyui_start.json"
    monkeypatch.setattr(discover, "_python_cmdlines", lambda: lines)
    discover.remember_comfy(8188, saved)
    plan = discover.comfy_autostart_plan(8188, saved)
    assert plan["kind"] == "remembered" and plan["cwd"] == str(c)
    assert plan["start"][-1] == "--disable-pinned-memory"      # added: this ComfyUI has the flag

    monkeypatch.setattr(discover, "find_comfy_installs", lambda: [])
    assert discover.comfy_autostart_plan(8189, saved) is None   # remembered for another port only
    py.unlink()
    assert discover.comfy_autostart_plan(8188, saved) is None   # that install is gone


def test_comfy_autostart_defaults_on():
    from workforce.config import DEFAULTS
    assert DEFAULTS["comfyui"]["autostart"] is True


def test_ollama_gives_every_program_the_size_workforce_uses(monkeypatch):
    size = "OLLAMA_CONTEXT_LENGTH"
    monkeypatch.delenv(size, raising=False)
    assert size not in discover.ollama_env({})
    assert discover.ollama_env({"ollama": {"num_ctx": 16384}})[size] == "16384"
    assert discover.ollama_env({"ollama": {"num_ctx": 16384, "env": {size: 8192}}})[size] == "8192"
    assert size not in discover.ollama_env({"ollama": {"num_ctx": 16384, "env": {size: ""}}})
    monkeypatch.setenv(size, "32768")
    assert discover.ollama_env({"ollama": {"num_ctx": 16384}})[size] == "32768"


def test_ollama_starts_with_the_configs_environment(monkeypatch):
    monkeypatch.setenv("HIP_VISIBLE_DEVICES", "1")
    monkeypatch.setenv("KEEP_ME", "yes")
    limit = "OLLAMA_MAX_LOADED_MODELS"
    monkeypatch.delenv(limit, raising=False)
    assert discover.ollama_env({})[limit] == "1"
    assert discover.ollama_env({"ollama": {"env": {limit: 3}}})[limit] == "3"
    monkeypatch.setenv(limit, "2")
    assert discover.ollama_env({})[limit] == "2"
    env = discover.ollama_env({"ollama": {"env": {"hip_visible_devices": "", "OLLAMA_VULKAN": 0}}})
    assert not any(k.upper() == "HIP_VISIBLE_DEVICES" for k in env)
    assert env["OLLAMA_VULKAN"] == "0" and env["KEEP_ME"] == "yes"

    started = []
    monkeypatch.setattr(discover.subprocess, "Popen", lambda argv, **kw: started.append((argv, kw["env"])))
    monkeypatch.setattr(discover, "IS_WINDOWS", True)
    discover.start_ollama({"app": "ollama app.exe", "bin": None}, env)
    discover.start_ollama({"app": "ollama app.exe", "bin": None})
    assert started == [(["ollama app.exe"], env), (["ollama app.exe"], None)]


def test_a_list_for_ollama_env_is_refused(tmp_path):
    from workforce.config import validate
    cfg = make_cfg(tmp_path)
    for ok in (None, {}, {"OLLAMA_VULKAN": "0"}):
        cfg["ollama"]["env"] = ok
        validate(cfg)
    cfg["ollama"]["env"] = ["OLLAMA_VULKAN=0"]
    with pytest.raises(ValueError, match="ollama.env"):
        validate(cfg)


def test_quit_ignores_own_launch_pair_and_project_path(monkeypatch):
    monkeypatch.setattr(discover.os, "getpid", lambda: 101)
    monkeypatch.setattr(discover.os, "getppid", lambda: 100)
    cmd = "python.exe -m workforce --app"
    rows = [(101, cmd), (100, cmd), (102, r'python.exe tool.py "C:\My PC\workforce"')]
    assert not discover._other_workforce(rows)
    assert discover._other_workforce(rows + [(103, cmd)])
    for desktop in (r'python.exe scripts\desktop.py --app', r'python.exe "C:\My PC\scripts\desktop.py" --app'):
        assert discover._other_workforce(rows + [(103, desktop)])
        assert not discover._other_workforce(rows + [(103, desktop + " --mock")])

    assert discover._other_workforce(rows + [(104, "/usr/bin/python /opt/workspace/bin/workforce --app")])


def test_ollama_multi_card_keeps_its_default(monkeypatch):
    for key in ("CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES",
                "GGML_VK_VISIBLE_DEVICES", "OLLAMA_MAX_LOADED_MODELS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(discover, "_multiple_cards", lambda: True)
    assert "OLLAMA_MAX_LOADED_MODELS" not in discover.ollama_env({})
    monkeypatch.setattr(discover, "_multiple_cards", lambda: False)
    assert discover.ollama_env({})["OLLAMA_MAX_LOADED_MODELS"] == "1"
