"""Make sure OpenClaw and Hermes are set up to run on this computer's Ollama, and set them up when they aren't.

Both agents keep their own settings (OpenClaw in ~/.openclaw/openclaw.json, Hermes in ~/.hermes/config.yaml).
Workforce only checks those files, and when an agent has no local model configured it runs the agent's own
unattended setup:

- OpenClaw: `openclaw onboard --non-interactive --accept-risk --skip-health --mode local --auth-choice ollama ...`
  (docs.openclaw.ai, "CLI automation" and "Ollama setup").
- Hermes: `hermes config set model.provider custom` and friends, pointing at Ollama's OpenAI-compatible /v1
  endpoint (Hermes docs, "Providers: Ollama"). Hermes needs a 64K context window, which Ollama doesn't give by
  default, so Workforce first makes a 64K copy of the model in Ollama (no extra download).

Models are downloaded through Ollama first when they're missing. An agent that is already set up is left alone.
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
from pathlib import Path

import httpx
import yaml

from . import installer as inst
from .discover import _have
from .secrets import scrubbed_env

AGENTS = ("openclaw", "hermes")
HERMES_CTX = 65536
URL_OK = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+$")


# --------------------------------------------------------------------------- is it set up?
def openclaw_config() -> Path:
    if os.environ.get("OPENCLAW_CONFIG_PATH"):
        return Path(os.environ["OPENCLAW_CONFIG_PATH"])
    state = os.environ.get("OPENCLAW_STATE_DIR")
    return (Path(state) if state else Path.home() / ".openclaw") / "openclaw.json"


def hermes_config() -> Path:
    """Hermes keeps its settings in HERMES_HOME, else ~/.hermes, or %LOCALAPPDATA%\\hermes on Windows."""
    home = os.environ.get("HERMES_HOME")
    if home:
        return Path(home) / "config.yaml"
    places = [Path.home() / ".hermes"]
    if os.environ.get("LOCALAPPDATA"):
        places.insert(0 if os.name == "nt" else 1, Path(os.environ["LOCALAPPDATA"]) / "hermes")
    for d in places:
        if (d / "config.yaml").is_file():
            return d / "config.yaml"
    return places[0] / "config.yaml"


def openclaw_state() -> dict:
    p = openclaw_config()
    try:
        text = p.read_text(encoding="utf-8") if p.is_file() else ""
    except OSError:
        text = ""
    if not text:
        return {"ready": False, "detail": "Not set up yet."}
    if "ollama" not in text.lower():
        return {"ready": False, "detail": "Set up, but not with Ollama (Workforce runs it on a local Ollama model)."}
    return {"ready": True, "detail": "Set up with Ollama."}


def hermes_state() -> dict:
    p = hermes_config()
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else None
    except (OSError, yaml.YAMLError):
        data = None
    model = (data or {}).get("model") if isinstance(data, dict) else None
    if isinstance(model, str) and model.strip():
        return {"ready": True, "detail": f"Set up (model {model.strip()})."}
    if isinstance(model, dict):
        name, prov = str(model.get("default") or ""), str(model.get("provider") or "")
        if name or prov not in ("", "auto"):
            where = f" at {model['base_url']}" if model.get("base_url") else ""
            return {"ready": True, "detail": f"Set up ({prov or 'auto'}: {name or 'default model'}{where})."}
    return {"ready": False, "detail": "No model chosen yet."}


def states(cfg: dict) -> dict:
    detected = cfg.get("detected_agents", {})
    out = {}
    for key in AGENTS:
        st = (openclaw_state if key == "openclaw" else hermes_state)()
        out[key] = {"installed": bool(detected.get(key)), **st}
        if cfg.get("mock_mode"):
            out[key].update(ready=True, detail="(demo) Set up with Ollama.")
    return out


# --------------------------------------------------------------------------- choosing the model
def agent_model(cfg: dict, installed: list[str]) -> str:
    """The Ollama model both agents use: OpenClaw's tier model, or a capable one that's already downloaded."""
    oc = str(cfg.get("tiers", {}).get("openclaw", {}).get("model") or "ollama/qwen3.5:9b")
    oc = oc.split("/", 1)[1] if oc.startswith("ollama/") else oc
    local = str(cfg.get("tiers", {}).get("local", {}).get("model") or "")
    for m in (oc, "qwen3.5:9b", "qwen3:8b", "llama3.1:8b", "qwen2.5-coder:7b", local):
        if m and _have(m, installed):
            return m
    # None of those: the closest model already downloaded (no multi-GB download), else download OpenClaw's model.
    from .discover import pick_model
    return pick_model(oc, installed) or oc


# --------------------------------------------------------------------------- doing it
async def run(argv: list[str], job: inst.Job, timeout: float = 600) -> int:
    """Run a command with no window, feeding its output into the job's log."""
    kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
    job.note("$ " + " ".join(argv[:1] + [a if " " not in a else f'"{a}"' for a in argv[1:]]))
    try:
        proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT, env=scrubbed_env(), **kw)
    except OSError as e:
        job.note(f"Couldn't start {argv[0]}: {e}")
        return 127

    async def pump():
        assert proc.stdout
        async for raw in proc.stdout:
            job.note(raw.decode("utf-8", errors="replace"))

    try:
        await asyncio.wait_for(asyncio.gather(pump(), proc.wait()), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        job.note(f"Stopped after {int(timeout)} s.")
        return 124
    return proc.returncode or 0


async def ollama_models(url: str) -> list[str] | None:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5, connect=2)) as c:
            r = await c.get(f"{url}/api/tags")
            r.raise_for_status()
            return sorted(m.get("name", "") for m in r.json().get("models", []))
    except (httpx.HTTPError, ValueError):
        return None


async def make_ctx_model(url: str, base: str, job: inst.Job, ctx: int = HERMES_CTX) -> str:
    """A copy of `base` that Ollama runs with a `ctx`-token window (shares the download; takes seconds)."""
    name, _, tag = base.partition(":")
    new = f"{name}-ctx{ctx // 1024}k:{tag or 'latest'}"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=5)) as c:
            r = await c.post(f"{url}/api/create", json={"model": new, "from": base, "parameters": {"num_ctx": ctx},
                                                        "stream": False})
            r.raise_for_status()
        job.note(f"Made {new}: {base} with a {ctx // 1024}K context window, as Hermes needs.")
        return new
    except httpx.HTTPError as e:
        job.note(f"Couldn't make a {ctx // 1024}K copy of {base} ({type(e).__name__}); Hermes will use {base} as it is. "
                 "If Hermes complains about context length, update Ollama and run the setup again.")
        return base


async def setup_openclaw(job: inst.Job, url: str, model: str) -> bool:
    argv = [inst.shutil.which("openclaw") or "openclaw", "onboard", "--non-interactive", "--accept-risk", "--skip-health",
            "--mode", "local", "--auth-choice", "ollama", "--custom-base-url", url, "--custom-model-id", model]
    rc = await run(argv, job, timeout=900)
    ok = rc == 0 and openclaw_state()["ready"]
    if rc == 0 and not ok:
        job.note("OpenClaw finished, but its settings still don't mention Ollama.")
    return ok


async def setup_hermes(job: inst.Job, url: str, model: str) -> bool:
    exe = inst.shutil.which("hermes") or "hermes"
    model = await make_ctx_model(url, model, job)
    for key, value in (("model.provider", "custom"), ("model.base_url", f"{url}/v1"), ("model.default", model),
                       ("model.context_length", str(HERMES_CTX))):
        if await run([exe, "config", "set", key, value], job, timeout=120) != 0:
            return False
    return hermes_state()["ready"]


async def ensure(cfg: dict, compute, jobs: inst.Jobs, notify, only: list[str] | None = None,
                 force: bool = False) -> dict:
    """Check OpenClaw and Hermes; set up any that are installed but not set up (or all asked for, with force)."""
    inst.refresh_path()
    from .config import detect_agents
    detect_agents(cfg)
    st = states(cfg)
    todo = [k for k in (only or AGENTS) if st[k]["installed"] and (force or not st[k]["ready"])]
    if not todo or cfg.get("mock_mode"):
        return st
    if any(jobs.running("setup", k) for k in todo):
        return st

    jobs_for = {k: jobs.new("setup", k, f"Set up {inst.CATALOG[k]['name']} on local Ollama") for k in todo}
    url = await local_ollama(compute, jobs_for)
    if not url:
        for j in jobs_for.values():
            j.end(False, "Ollama isn't running and couldn't be started. Install or start Ollama, then run this again.")
        return states(cfg)
    have = await ollama_models(url) or []
    model = agent_model(cfg, have)
    if not URL_OK.match(url) or not inst.MODEL_NAME.match(model):
        for j in jobs_for.values():
            j.end(False, f"Unexpected Ollama address or model name ({url}, {model}).")
        return states(cfg)
    if not _have(model, have):
        for j in jobs_for.values():
            j.note(f"Downloading {model} first (a few GB, once)...")
        pull = jobs.running("model", model) or jobs.new("model", model, f"Download {model} for OpenClaw and Hermes")
        if pull.status == "running" and pull.progress is None:
            await inst.pull_model(pull, url, model)
        while pull.status in ("running", "window"):
            await asyncio.sleep(2)
        if pull.status != "done":
            for j in jobs_for.values():
                j.end(False, f"Couldn't download {model}: {pull.log[-1] if pull.log else 'unknown error'}")
            return states(cfg)
        try:
            await compute.refresh()
        except Exception:  # noqa: BLE001 - only a status refresh
            pass

    for key, job in jobs_for.items():
        job.note(f"Using {model} on Ollama at {url}.")
        try:
            ok = await (setup_openclaw if key == "openclaw" else setup_hermes)(job, url, model)
        except Exception as e:  # noqa: BLE001 - report, never crash the server
            job.note(f"{type(e).__name__}: {e}")
            ok = False
        name = inst.CATALOG[key]["name"]
        job.end(ok, f"{name} is set up on {model}." if ok else f"{name} setup didn't finish: see the lines above.")
        if ok:
            notify(f"{name} is set up on the local model {model}. Managers can hire it (tier {key}).")
    return states(cfg)


async def local_ollama(compute, jobs_for: dict) -> str | None:
    """The URL of a running Ollama on this computer, starting it if it's installed but not running."""
    from . import discover
    hosts = [h for h in compute.hosts if h.kind == "ollama" and discover.is_local_url(h.url)]
    urls = discover.candidate_urls("ollama", [h.url for h in hosts])
    for u in urls:
        if await ollama_models(u) is not None:
            return u
    found = discover.find_ollama()
    if not (found["bin"] or found["app"]):
        return None
    for j in jobs_for.values():
        j.note("Starting Ollama...")
    try:
        discover.start_ollama(found, discover.ollama_env(compute.cfg))
    except OSError as e:
        for j in jobs_for.values():
            j.note(f"Couldn't start Ollama: {e}")
        return None
    for _ in range(30):
        await asyncio.sleep(1)
        for u in urls:
            if await ollama_models(u) is not None:
                return u
    return None
