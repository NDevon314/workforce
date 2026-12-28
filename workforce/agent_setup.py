"""Make sure OpenClaw and Hermes are set up to run on this computer's Ollama, and set them up when they aren't.

Both agents keep their own settings (OpenClaw in ~/.openclaw/openclaw.json, Hermes in ~/.hermes/config.yaml).
Workforce only checks those files, and when an agent has no local model configured it runs the agent's own
unattended setup:

- OpenClaw: `openclaw onboard --non-interactive --accept-risk --skip-health --mode local --auth-choice ollama ...`
  (docs.openclaw.ai, "CLI automation" and "Ollama setup").
- Hermes: `hermes config set model.provider custom` and friends, pointing at Ollama's OpenAI-compatible /v1
  endpoint (Hermes docs, "Providers: Ollama"). Hermes needs a 64K context window, which Ollama doesn't give by
  default, so Workforce first makes a 64K copy of the model in Ollama (no extra download). It also saves Ollama as a
  named provider (Hermes docs, "Named Custom Providers"), which is what makes `hermes model` list every installed model.

The boss can pick any installed model that isn't turned off for Hermes on the Settings page. The choice lives in Hermes'
own settings, so it survives a restart, and setting up again keeps it.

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

from . import net
from . import errorlog, installer as inst
from . import local_models
from .discover import _have
from .secrets import scrubbed_env

AGENTS = ("openclaw", "hermes")
HERMES_CTX = 65536
HERMES_PROVIDER = "workforce-ollama"     # our entry under Hermes' `providers:`
CTX_COPY = re.compile(r"-ctx\d+k(?=:|$)")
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


def hermes_settings() -> dict:
    p = hermes_config()
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) if p.is_file() else None
    except (OSError, ValueError, yaml.YAMLError):
        data = None
    return data if isinstance(data, dict) else {}


def hermes_state() -> dict:
    model = hermes_settings().get("model")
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
    """The Ollama model both agents use: OpenClaw's tier model, or a capable one that's already downloaded. Never one
    that is turned off, while there is another."""
    installed = local_models.usable(cfg.get("ollama") or {}, installed)
    oc = str(cfg.get("tiers", {}).get("openclaw", {}).get("model") or "ollama/qwen3.5:9b")
    oc = oc.split("/", 1)[1] if oc.startswith("ollama/") else oc
    local = str(cfg.get("tiers", {}).get("local", {}).get("model") or "")
    for m in (oc, "qwen3.5:9b", "qwen3:8b", "llama3.1:8b", "qwen2.5-coder:7b", local):
        if m and _have(m, installed):
            return m
    # None of those: the closest model already downloaded (no multi-GB download), else download OpenClaw's model.
    from .discover import pick_model
    return pick_model(oc, installed) or oc


def ctx_name(base: str, ctx: int = HERMES_CTX) -> str:
    """What the long-memory copy of a model is called: someone/demo:7b -> someone/demo-ctx64k:7b."""
    if CTX_COPY.search(base):
        return base                      # already a copy
    folder, slash, last = base.rpartition("/")
    name, _, tag = last.partition(":")
    end = f"-ctx{ctx // 1024}k"
    return f"{folder}{slash}{name[:80 - len(end)]}{end}:{tag or 'latest'}"      # Ollama allows 80 characters there


def hermes_saved(cfg: dict) -> str:
    """The model name in Hermes' own settings (the demo's, in demo mode), or ""."""
    if cfg.get("mock_mode"):
        return local_models.DEMO_HERMES
    model = hermes_settings().get("model")
    return str((model.get("default") if isinstance(model, dict) else model) or "").strip()


def hermes_model(cfg: dict, installed: list[str]) -> str:
    """The installed model Hermes is set to use now (the original, when it runs on our 64K copy), or ""."""
    name = hermes_saved(cfg)
    names = (name, f"{name}:latest")
    original = next((m for m in installed if m not in names and ctx_name(m) in names), "")
    return original or next((m for m in names if m in installed), "")


def model_note(cfg: dict, tag: dict, show: dict, card: int | None) -> str:
    """What to know before giving Hermes this model, in plain words ("" = nothing). Never a reason to refuse it."""
    out, info = [], show.get("info") or {}
    most = (tag.get("details") or {}).get("context_length")
    most = most if isinstance(most, int) and most > 0 else local_models.window(info)
    ctx = min(HERMES_CTX, most or HERMES_CTX)
    need = local_models.estimate(cfg, int(tag.get("size") or 0), info, ctx)
    fit = local_models.fit(need, card)
    if fit in ("tight", "big"):
        memory = "the 64K memory Hermes uses" if ctx == HERMES_CTX else f"a {ctx // 1024}K memory"
        much, then = ("more than", "will") if fit == "big" else ("nearly all of what", "may")
        out.append(f"It needs about {need / 2**30:.0f} GB with {memory}, {much} your {card / 2**30:.0f} GB graphics card has. "
                   f"Part of it {then} then run from normal computer memory, which is slow. You can still use it.")
    elif need is None and local_models.never_fits(size := int(tag.get("size") or 0), card):
        out.append(f"It needs at least {(size + local_models.RUN_EXTRA) / 2**30:.0f} GB, more than your {card / 2**30:.0f} GB "
                   "graphics card has. Part of it will then run from normal computer memory, which is slow. You can still use it.")
    if 0 < most < 64000:
        out.append(f"It can only remember {most // 1024}K of text and Hermes wants 64K, so long tasks may go wrong.")
    if tag.get("capabilities") and "tools" not in tag["capabilities"]:
        out.append("It can't use tools, so Hermes can talk with it but probably can't do work with it.")
    return " ".join(out)


def copy_problem(cfg: dict, seen: dict, current: str) -> str:
    """Hermes is set to an installed model but doesn't run on its 64K copy: what to do about it, or ""."""
    saved = local_models.full(hermes_saved(cfg))
    if not current or CTX_COPY.search(current):
        return ""
    if saved not in seen["tags"]:
        return "Its 64K copy isn't installed any more, so Hermes can't run. Click Use this model to make it again."
    if saved == local_models.full(ctx_name(current)) or (seen["show"].get(saved) or {}).get("ctx", 0) >= HERMES_CTX:
        return ""
    return ("Hermes runs on this model without its 64K copy, so Ollama may give it a much shorter memory. Click Use this "
            "model to fix that.")


def model_choices(cfg: dict, seen: dict, card: int | None = None) -> dict:
    """From local_models.look: the installed chat models for Hermes (on: False = turned off, can't be chosen), the one it
    uses now, and what is wrong with that (fix). Our 64K copies are not listed apart."""
    names = sorted(seen["tags"])
    copies = {ctx_name(n) for n in names if not CTX_COPY.search(n)}
    rows = []
    for name in names:
        tag = seen["tags"][name]
        caps = tag.get("capabilities")
        if name in copies or "embed" in name.lower() or (caps and "completion" not in caps):
            continue
        on = not local_models.is_off(cfg.get("ollama") or {}, name)
        note = model_note(cfg, tag, seen["show"].get(name) or {}, card)
        rows.append({"model": name, "size_gb": round((tag.get("size") or 0) / 1e9, 1), "on": on, "note": note if on else
                     "It's turned off. Turn it on under Installed on this computer, or choose another model."})
    current = hermes_model(cfg, names)
    usable = any(r["on"] for r in rows if r["model"] == current)
    return {"current": current, "fix": copy_problem(cfg, seen, current) if usable else "", "models": rows}


async def hermes_choices(cfg: dict, compute) -> dict:
    """For the Settings page: the models to choose from. Only looks; never starts Ollama."""
    from .discover import is_local_url
    if cfg.get("mock_mode"):
        return model_choices(cfg, local_models.demo(cfg), local_models.DEMO_CARD)
    for h in compute.hosts:
        if h.kind == "ollama" and h.up is not False and is_local_url(h.url):
            seen = await local_models.look(cfg, h.url)
            if seen is not None:
                return model_choices(cfg, seen, await asyncio.to_thread(local_models.card_memory))
    return {"current": "", "fix": "", "models": []}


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
        async with net.client(timeout=httpx.Timeout(5, connect=2)) as c:
            r = await c.get(f"{url}/api/tags")
            r.raise_for_status()
            return sorted(m.get("name", "") for m in r.json().get("models") or [])
    except (httpx.HTTPError, ValueError):
        return None


async def make_ctx_model(url: str, base: str, job: inst.Job, ctx: int = HERMES_CTX) -> str:
    """A copy of `base` that Ollama runs with a `ctx`-token window (shares the download; takes seconds)."""
    new = ctx_name(base, ctx)
    if new == base:
        return base
    try:
        async with net.client(timeout=httpx.Timeout(120, connect=5)) as c:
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


def _same_url(a, b: str) -> bool:
    def plain(u) -> str:
        return str(u or "").strip().lower().rstrip("/").removesuffix("/v1").replace("//localhost", "//127.0.0.1")
    return plain(a) == plain(b)


async def name_ollama_in_hermes(exe: str, url: str, job: inst.Job) -> bool:
    """Save Ollama as a named provider in Hermes, unless one is there. Hermes asks a named provider for its models, so
    its own picker lists all of them; without one, `hermes model` only offers to type an address."""
    data = hermes_settings()
    named, old = data.get("providers"), data.get("custom_providers")
    entries = (list(named.values()) if isinstance(named, dict) else []) + (old if isinstance(old, list) else [])
    if any(isinstance(e, dict) and _same_url(e.get("base_url") or e.get("api") or e.get("url"), url) for e in entries):
        return True
    for key, value in (("name", "Ollama (this computer)"), ("base_url", f"{url}/v1"),
                       ("context_length", str(HERMES_CTX))):
        if await run([exe, "config", "set", f"providers.{HERMES_PROVIDER}.{key}", value], job, timeout=120) != 0:
            return False
    return True


async def setup_hermes(job: inst.Job, url: str, model: str) -> bool:
    exe = inst.shutil.which("hermes") or "hermes"
    model = await make_ctx_model(url, model, job)
    if not await name_ollama_in_hermes(exe, url, job):
        job.note("Hermes' own `hermes model` list may not show your Ollama models. Updating Hermes can help.")
    for key, value in (("model.provider", "custom"), ("model.base_url", f"{url}/v1"), ("model.default", model),
                       ("model.context_length", str(HERMES_CTX))):
        if await run([exe, "config", "set", key, value], job, timeout=120) != 0:
            return False
    return hermes_state()["ready"]


async def ensure(cfg: dict, compute, jobs: inst.Jobs, notify, only: list[str] | None = None,
                 force: bool = False, model: str = "") -> dict:
    """Check OpenClaw and Hermes; set up any that are installed but not set up (or all asked for, with force).
    `model` is the boss's pick for Hermes; without one, Hermes keeps the installed model it already uses, unless that one
    is turned off."""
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
    have, oc = await ollama_models(url), cfg.get("ollama") or {}
    if have is None:
        for j in jobs_for.values():
            j.end(False, "Ollama stopped answering. Start it, then run this again.")
        return states(cfg)
    models = {k: agent_model(cfg, have) for k in jobs_for}
    if "hermes" in models:
        now = hermes_model(cfg, have)
        models["hermes"] = model or (now if not local_models.is_off(oc, now) else "") or models["hermes"]
    for key, job in list(jobs_for.items()):
        want = models[key]
        if not URL_OK.match(url) or not inst.MODEL_NAME.match(want):
            job.end(False, f"Unexpected Ollama address or model name ({url}, {want}).")
        elif model and key == "hermes" and not _have(want, have):
            job.end(False, f"{want} isn't installed in Ollama any more. Choose another model.")
        elif local_models.is_off(oc, want):
            job.end(False, f"{want} is turned off. Turn it on under Installed on this computer, or choose another model.")
        else:
            continue
        del jobs_for[key]
    for want in {m for k, m in models.items() if k in jobs_for and not _have(m, have)}:
        waiting = [k for k in jobs_for if models[k] == want]
        for k in waiting:
            jobs_for[k].note(f"Downloading {want} first (a few GB, once)...")
        pull = jobs.running("model", want) or jobs.new("model", want, f"Download {want} for OpenClaw and Hermes")
        if pull.status == "running" and pull.progress is None:
            await inst.pull_model(pull, url, want)
        while pull.status in ("running", "window"):
            await asyncio.sleep(2)
        if pull.status != "done":
            for k in waiting:
                jobs_for.pop(k).end(False, f"Couldn't download {want}: {pull.log[-1] if pull.log else 'unknown error'}")
            continue
        try:
            await compute.refresh()
        except Exception as e:  # noqa: BLE001 - only a status refresh
            errorlog.note("status refresh after a model download", e)

    for key, job in jobs_for.items():
        use = models[key]
        job.note(f"Using {use} on Ollama at {url}.")
        try:
            ok = await (setup_openclaw if key == "openclaw" else setup_hermes)(job, url, use)
        except Exception as e:  # noqa: BLE001 - report, never crash the server
            errorlog.note("local agent setup", e)
            job.note(f"{type(e).__name__}: {e}")
            ok = False
        name = inst.CATALOG[key]["name"]
        job.end(ok, f"{name} is set up on {use}." if ok else f"{name} setup didn't finish: see the lines above.")
        if ok:
            # Installed and in use again: forget that it, or the copy just made of it, was once uninstalled or turned off.
            for m in {use, ctx_name(use)} if key == "hermes" else {use}:
                if any(local_models.full(m) in (oc.get(k) or []) for k in ("models_off", "models_removed")):
                    local_models.choose([cfg], m, off=False, removed=False)
            notify(f"{name} is set up on the local model {use}. Managers can hire it (tier {key}).")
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
