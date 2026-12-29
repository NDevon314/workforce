"""First-run setup: API key, GPU machines, local agents and config editing, for the standalone app."""
from __future__ import annotations

import asyncio
import copy
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import net
from . import agent_setup, choices, discover, errorlog, gpt_plan, local_models, preferences, storage_place
from . import installer as inst
from .compute import Host
from .providers import claude_login, codex_login
from .config import DEFAULTS, ROOT, detect_agents, load_config, validate, write_approvals, write_reach
from .tools import approval as gates
from .tools import reach
from .secrets import read_secrets, secrets_path, write_secret

STATIC = ROOT / "static"


class KeyIn(BaseModel):
    key: str


class ConfigIn(BaseModel):
    text: str
    save: bool = True


class UrlIn(BaseModel):
    url: str


class ApprovalsIn(BaseModel):
    categories: list[str]


class GPTIn(BaseModel):
    backup: bool
    primary: bool | None = None


class PreferenceIn(BaseModel):
    key: str
    value: bool | int | str


class PathIn(BaseModel):
    path: str


class ReachIn(BaseModel):
    enabled: bool


class InstallIn(BaseModel):
    key: str
    window: bool = True


class ModelIn(BaseModel):
    model: str
    host: str | None = None


class ModelSwitchIn(BaseModel):
    model: str
    on: bool


class ModelRemoveIn(BaseModel):
    model: str
    host: str | None = None
    confirm: bool = False     # False: only say what uninstalling it means


class StartIn(BaseModel):
    what: str                 # ollama | comfyui
    index: int = 0            # which ComfyUI install, from /api/setup/discover


class AgentSetupIn(BaseModel):
    key: str | None = None    # openclaw | hermes; None = both
    force: bool = False       # set up again even if it looks set up
    model: str = ""           # hermes only: the installed Ollama model to use (sets it up again)


class AgentIn(BaseModel):
    name: str
    bin: str
    args: str | list[str] = ""
    prompt_via: str = "arg"
    output: str = "text"
    model: str = ""
    model_args: str | list[str] = ""
    label: str = ""
    use_for: str = ""
    install_windows: str = ""
    install_unix: str = ""
    setup: str = ""
    docs: str = ""


def same_site(request: Request) -> None:
    """Refuse changes requested by another website open in your browser (it could otherwise post to this local server)."""
    origin = request.headers.get("origin")
    if not origin:
        return
    o = urlparse(origin)
    if o.hostname in ("127.0.0.1", "localhost", "::1") or o.netloc == request.headers.get("host"):
        return
    raise HTTPException(403, "Refused: this request came from another website.")


def _config_path(org) -> Path:
    p = org.cfg.get("config_path")
    return Path(p) if p else ROOT / "config.yaml"


def card_gb(hosts: list, local: dict) -> int | None:
    """This computer's graphics memory, when it's the only machine that runs Ollama."""
    known = [m.get("card_gb") for m in local["machines"].values()]
    return known[0] if len(known) == 1 else None


def recommended_models(org, have: set, card: int | None) -> list[dict]:
    # Unknown card normally offers everything, including the largest download on Welcome.
    if not org.cfg.get("mock_mode") and local_models.cpu_only_mac():
        targets = [h for h in org.compute.hosts if h.kind == "ollama"]
        if len(targets) == 1 and discover.is_local_url(targets[0].url):
            return []  # No measured CPU budget. Manual downloads remain available.
    return local_picks(have, card)


def local_picks(have: set, card: int | None) -> list[dict]:
    """The recommended local models that fit the card (all of them when the card isn't known)."""
    from .model_updates import ROOM, fits
    return [dict(m, size=f"about {m['gb']} GB", fits=f"about {(m['gb'] * 1e9 + ROOM) / local_models.GIB:.0f} GB of graphics memory",
                 present=_has_model(have, m["model"]))
            for m in inst.RECOMMENDED_MODELS if not card or fits(m["gb"], card * local_models.GIB)]


def too_big(model: str, card: int | None) -> dict | None:
    """A model in the settings that can't run on this card, judged by the size in its name (4-bit, the usual download)."""
    from .discover import _size_b
    from .model_updates import ROOM, fits
    b = _size_b(model)
    gb = b * 0.62 if b else 0
    if not card or not gb or fits(gb, card * local_models.GIB):
        return None
    return {"model": model, "need": round((gb * 1e9 + ROOM) / local_models.GIB), "card": card}


def _codex_file(cfg: dict) -> Path:
    """The Settings page's GPT switch lives in codex.yaml next to the config, and wins over config.yaml."""
    p = cfg.get("config_path")
    return (Path(p).parent if p else ROOT) / "codex.yaml"


def load_gpt_choice(cfg: dict) -> None:
    try:
        data = yaml.safe_load(_codex_file(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return
    if isinstance(data, dict):
        for key in ("backup", "primary"):
            if isinstance(data.get(key), bool):
                cfg.setdefault("codex", {})[key] = data[key]


def _key_env(org) -> str:
    return org.cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY")


def _claude_cli(cfg: dict | None = None) -> dict:
    from .providers.claude_login import claude_path
    path = claude_path(cfg) if cfg else shutil.which("claude")
    if not path:
        return {"installed": False, "version": None}
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=5)
        return {"installed": True, "version": (out.stdout or out.stderr).strip()[:80]}
    except (OSError, subprocess.SubprocessError):
        return {"installed": True, "version": None}


async def _probe(url: str, kind: str) -> dict:
    url = url.strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    try:
        async with net.client(timeout=httpx.Timeout(4, connect=4)) as c:
            if kind == "ollama":
                r = await c.get(f"{url}/api/tags")
                r.raise_for_status()
                return {"url": url, "up": True, "models": sorted(m.get("name", "") for m in r.json().get("models", []))}
            r = await c.get(f"{url}/system_stats")
            r.raise_for_status()
            devs = r.json().get("devices", [])
            d = devs[0] if devs else {}
            return {"url": url, "up": True, "gpu": d.get("name", ""),
                    "vram_total_gb": round(d.get("vram_total", 0) / 1e9, 1) if d.get("vram_total") else None,
                    "vram_free_gb": round(d.get("vram_free", 0) / 1e9, 1) if d.get("vram_free") else None}
    except (httpx.HTTPError, ValueError) as e:
        return {"url": url, "up": False, "error": f"{type(e).__name__}: {e}"[:200]}


def _listening(host: str, port: int) -> bool:
    import socket
    try:
        with socket.create_connection((host, port), timeout=1.5):
            return True
    except OSError:
        return False


def setup_router(get_org, all_orgs=None) -> APIRouter:
    """get_org: the business the request is for. all_orgs: every running business (installs and keys affect them all)."""
    r = APIRouter()
    all_orgs = all_orgs or (lambda: [get_org()])
    load_gpt_choice(get_org().cfg)
    signing_in = {"until": 0.0}   # Sign in was just clicked for Codex: look again instead of using the cached answer

    @r.get("/setup")
    async def setup_page():
        return FileResponse(STATIC / "setup.html")

    @r.get("/api/setup/status")
    async def status():
        org = get_org()
        env = _key_env(org)
        stored = read_secrets().get(env)
        key = os.environ.get(env)
        source = "environment" if key and key != stored else ("secrets file" if stored else None)
        hosts = org.compute.status()
        cli = await asyncio.to_thread(_claude_cli, org.cfg)
        login = await asyncio.to_thread(claude_login.login_status, org.cfg) if cli["installed"] and not org.cfg.get("mock_mode") else {}
        if login.get("loggedIn"):   # signed in since the start (e.g. from this page): Claude tiers can run now
            for o in all_orgs():
                if getattr(o, "claude_key_missing", False):
                    o._check_claude_access()
        return {
            "has_config": _config_path(org).exists(),
            "config_path": str(_config_path(org)),
            "gpt_primary": bool(org.cfg.get("codex", {}).get("primary")),
            "has_api_key": bool(key),
            "key_env": env,
            "key_source": source,
            "key_hint": ("…" + key[-4:]) if key and len(key) >= 8 else None,
            "secrets_path": str(secrets_path()),
            "ollama": [h for h in hosts if h["kind"] == "ollama"],
            "comfyui": [h for h in hosts if h["kind"] == "comfyui"],
            "detected_agents": org.cfg.get("detected_agents", {}),
            "claude_code": cli,
            "claude_code_logged_in": bool(login.get("loggedIn")),
            "claude_plan": login.get("plan") or "",
            "claude_via": getattr(org, "claude_via", None),   # how executive/manager/senior/junior reach Claude
            "local_only": org.local_only,
            "mock": bool(org.cfg.get("mock_mode")),
            "workspace": str(org.root),
        }

    @r.post("/api/setup/api_key", dependencies=[Depends(same_site)])
    async def save_key(body: KeyIn):
        org = get_org()
        key = body.key.strip()
        if len(key) < 20 or any(c.isspace() for c in key):
            return {"ok": False, "error": "That doesn't look like an API key."}
        env = _key_env(org)
        path = write_secret(env, key)
        os.environ[env] = key
        try:
            from .providers import anthropic as anth
            anth.configure(org.cfg)
        except Exception as e:
            errorlog.note("applying the Claude key", e)
        for o in all_orgs():
            o.claude_via = "api"
            if getattr(o, "claude_key_missing", False):
                o._claude_found("API key added")
            o.bus.emit("settings", o.settings())
        return {"ok": True, "saved_to": str(path), "key_hint": "…" + key[-4:]}

    @r.get("/api/setup/config")
    async def get_config():
        org = get_org()
        p = _config_path(org)
        if p.exists():
            return {"path": str(p), "exists": True, "text": p.read_text(encoding="utf-8")}
        example = ROOT / "config.example.yaml"
        return {"path": str(p), "exists": False, "text": example.read_text(encoding="utf-8") if example.exists() else ""}

    @r.post("/api/setup/config", dependencies=[Depends(same_site)])
    async def put_config(body: ConfigIn):
        org = get_org()
        try:
            data = yaml.safe_load(body.text) if body.text.strip() else {}
            if data is not None and not isinstance(data, dict):
                raise ValueError("Config must be a YAML mapping (key: value).")
        except (yaml.YAMLError, ValueError) as e:
            return {"ok": False, "error": f"YAML error: {e}"}
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td) / "config.yaml"
            tmp.write_text(body.text, encoding="utf-8")
            try:
                load_config(str(tmp))
            except Exception as e:  # validation errors from load_config/validate
                return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        if not body.save:
            return {"ok": True, "saved": False, "message": "Valid."}
        p = _config_path(org)
        if p.exists():
            shutil.copy2(p, p.with_suffix(".yaml.bak"))
        p.write_text(body.text, encoding="utf-8")
        wins = preferences.over(p, data or {})
        more = f" But your choice at the top of this page wins for: {', '.join(wins)}." if wins else ""
        return {"ok": True, "saved": True, "path": str(p), "message": "Saved. Restart Workforce to apply." + more}

    def approvals_view(org) -> dict:
        def covers(k: str) -> list[str]:
            return sorted(gates.SPEND_TIER_ARG if k == "spend" else gates.CATEGORIES[k])
        return {"selected": gates.wanted(org.cfg), "always_allowed": len(org.always_allowed),
                "claude_code_no_shell": gates.shell_gated(org.cfg),
                "categories": [{"key": k, "label": gates.CATEGORY_LABELS[k], "tools": covers(k)} for k in gates.CATEGORIES]}

    @r.get("/api/setup/approvals")
    async def get_approvals():
        return approvals_view(get_org())

    @r.post("/api/setup/approvals", dependencies=[Depends(same_site)])
    async def put_approvals(body: ApprovalsIn):
        """Which actions wait for the boss's yes. Applies right away to every business, and is saved in approvals.yaml."""
        org = get_org()
        cats = [c.strip().lower() for c in body.categories if c.strip()]
        bad = [c for c in cats if c not in gates.CATEGORIES]
        if bad:
            raise HTTPException(400, f"Unknown category: {', '.join(bad)}")
        keep = [x for x in gates.wanted(org.cfg) if x not in gates.CATEGORIES]   # tool names set in config.yaml
        items = keep + [c for c in gates.CATEGORIES if c in cats]
        for o in {id(o.cfg): o for o in [org, *all_orgs()]}.values():
            o.cfg.setdefault("tools", {})["require_approval"] = list(items)
        write_approvals(org.cfg, items)
        choices.chosen(org.cfg, storage_place.base_of(org.cfg), choices.GATES)
        return approvals_view(org)

    @r.get("/api/setup/preferences")
    async def get_preferences():
        return preferences.view(get_org().cfg)

    @r.post("/api/setup/preferences", dependencies=[Depends(same_site)])
    async def put_preference(body: PreferenceIn):
        try:
            cfgs = list({id(o.cfg): o.cfg for o in [get_org(), *all_orgs()]}.values())
            if body.key in preferences.OWN:      # making a shortcut takes a second: nobody else waits for it
                await asyncio.to_thread(preferences.save, cfgs, body.key, body.value)
            else:
                preferences.save(cfgs, body.key, body.value)
            choices.chosen(cfgs[0], storage_place.base_of(cfgs[0]), body.key)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except OSError as e:
            raise HTTPException(500, f"That couldn't be saved ({type(e).__name__}). Nothing has changed.")
        return preferences.view(get_org().cfg)

    def gpt_view(cfg: dict) -> dict:
        """GPT on the ChatGPT plan: installed, signed in, at its limit? Asks Codex; never reads its sign-in file."""
        c = cfg.get("codex", {})
        out = {"installed": bool(inst.installed_path(cfg, "codex")), "enabled": bool(c.get("enabled", True)),
               "primary": bool(c.get("primary", False)), "backup": bool(c.get("backup", True)), "signed_in": False, "reason": "",
               "limited_until": codex_login.limited_until()}
        if cfg.get("mock_mode"):
            out["reason"] = "(demo) Your ChatGPT sign-in isn't checked."
        elif out["installed"] and out["enabled"]:
            st = codex_login.login_status(cfg, fresh=time.time() < signing_in["until"])
            out["signed_in"], out["reason"] = bool(st.get("loggedIn")), st.get("reason") or ""
            if out["signed_in"]:
                signing_in["until"] = 0.0
        return out

    @r.post("/api/setup/gpt", dependencies=[Depends(same_site)])
    async def put_gpt(body: GPTIn):
        cfg = get_org().cfg
        if body.primary and not cfg.get("mock_mode"):
            if not (await asyncio.to_thread(gpt_view, cfg))["signed_in"]:
                raise HTTPException(409, "Enable Codex and sign in with ChatGPT first.")
        primary = cfg.get("codex", {}).get("primary", False) if body.primary is None else body.primary
        choice = {"backup": body.backup, "primary": primary}
        path = _codex_file(cfg)
        pending = path.with_suffix(".yaml.tmp")
        pending.write_text(yaml.safe_dump(choice), encoding="utf-8")
        pending.replace(path)
        for org in [get_org(), *all_orgs()]:
            org.cfg.setdefault("codex", {}).update(choice)
        if body.primary is not None:
            return {"ok": True, **choice}
        return {"ok": True, "backup": body.backup}

    @r.post("/api/setup/restart_hint")
    async def restart_hint():
        return {"message": "Close the Workforce window (or press Ctrl+C in its terminal) and start it again: "
                           "`python -m workforce --app`, or double-click the Workforce launcher."}

    @r.post("/api/setup/test_ollama")
    async def test_ollama(body: UrlIn):
        return await _probe(body.url, "ollama")

    @r.post("/api/setup/test_comfyui")
    async def test_comfyui(body: UrlIn):
        return await _probe(body.url, "comfyui")

    # ------------------------------------------------------------------ where the businesses' files are saved
    async def storage_do(fn=None, *args):
        """Off the event loop: counting and deleting files can take long. Answers with what the pages show."""
        base = storage_place.base_of(get_org().cfg)
        try:
            if fn:
                await asyncio.to_thread(fn, base, *args)
            return await asyncio.to_thread(storage_place.view, base)
        except storage_place.StorageError as e:
            raise HTTPException(400, str(e))

    @r.get("/api/setup/storage")
    async def get_storage():
        return await storage_do()

    @r.post("/api/setup/storage/check", dependencies=[Depends(same_site)])
    async def check_storage(body: PathIn):
        cfg = get_org().cfg
        return await asyncio.to_thread(storage_place.check, storage_place.base_of(cfg), body.path, cfg.get("mock_mode"))

    @r.post("/api/setup/storage", dependencies=[Depends(same_site)])
    async def move_storage(body: PathIn):
        return await storage_do(storage_place.start, body.path, get_org().cfg.get("mock_mode"))

    @r.post("/api/setup/storage/cancel", dependencies=[Depends(same_site)])
    async def cancel_storage():
        return await storage_do(storage_place.cancel)

    @r.post("/api/setup/storage/delete_old", dependencies=[Depends(same_site)])
    async def delete_old_storage(body: PathIn):
        return await storage_do(storage_place.delete_old, body.path)

    # ------------------------------------------------------------------ installs
    jobs = inst.Jobs(refuse=lambda model: local_models.no_auto_download(get_org().cfg, model))
    guard = [Depends(same_site)]

    def reach_view(cfg: dict) -> dict:
        return {"enabled": bool(cfg.get("reach", {}).get("enabled")), "web": bool(cfg.get("web", {}).get("enabled", True)),
                "installed": bool(cfg.get("mock_mode")) or bool(reach.python())}

    @r.post("/api/setup/reach", dependencies=guard)
    async def put_reach(body: ReachIn):
        """Extra research sources for workers. Applies right away to every business; saved in reach.yaml."""
        org = get_org()
        orgs = [org, *all_orgs()]
        for o in orgs:
            o.cfg.setdefault("reach", {})["enabled"] = body.enabled
            for rt in o.runtimes.values():
                reach.offer(rt)
        write_reach(org.cfg, body.enabled)
        choices.chosen(org.cfg, storage_place.base_of(org.cfg), choices.REACH)
        return reach_view(org.cfg)

    @r.post("/api/setup/reach/install", dependencies=guard)
    async def install_reach():
        running = jobs.running("agent", "reach")
        if running:
            return {"ok": True, "job": running.to_dict()}
        job = jobs.new("agent", "reach", "Install Agent Reach")
        for argv in reach.install_commands():
            job.note("> " + subprocess.list2cmdline(argv))
        jobs.spawn(inst.simulate(job) if get_org().cfg.get("mock_mode") else reach.install(job))
        return {"ok": True, "job": job.to_dict()}

    def redetect() -> list[str]:
        """Look for newly installed agents; tell the company about any that appeared."""
        org = get_org()
        inst.refresh_path()
        before = {k for k, v in org.cfg.get("detected_agents", {}).items() if v}
        detect_agents(org.cfg)
        new = sorted(k for k, v in org.cfg["detected_agents"].items() if v and k not in before)
        cat = inst.catalog(org.cfg)
        for k in new:
            item = cat.get(k, {})
            tier = item.get("tier") or k
            then = ("Sign in to ChatGPT on the Settings page, and managers can hire GPT staff." if k == "codex"
                    else f"Managers can now hire it (tier {tier}).")
            for o in all_orgs():
                o.agents_changed(f"{item.get('name', k)} is installed. {then}")
        auto = [k for k in new if k in agent_setup.AGENTS]
        if auto and org.cfg.get("auto_setup_agents", True) and not org.cfg.get("mock_mode"):
            jobs.spawn(agent_setup.ensure(org.cfg, org.compute, jobs, notify_all, only=auto))
        return new

    def item_view(org, key: str, item: dict, ready: dict | None = None) -> dict:
        path = inst.installed_path(org.cfg, key)
        ready = ready or {}
        return {"key": key, "name": item["name"], "what": item.get("what", ""), "tier": item.get("tier"),
                "installed": bool(path), "path": path, "command": item.get(inst.OS_KEY),
                "setup": item.get("setup"), "setup_note": item.get("setup_note", ""), "docs": item.get("docs", ""),
                "custom": bool(item.get("custom")), "job": (jobs.running("agent", key) or jobs.running("setup", key) or
                                                          _last(jobs, key)),
                "ready": ready.get(key)}

    def ollama_hosts(org) -> list[dict]:
        return [h for h in org.compute.status() if h["kind"] == "ollama"]

    def all_cfgs() -> list[dict]:
        return list({id(o.cfg): o.cfg for o in [get_org(), *all_orgs()]}.values())

    async def models_changed(note) -> str:
        """Look at the machines again (tiers move to a model they can use), then tell every business note()."""
        org = get_org()
        if org.cfg.get("mock_mode"):
            discover.adapt(org.cfg, [Host("demo", "", "ollama", up=True, models=local_models.demo_names(org.cfg))])
        else:
            for pool in {id(o.compute): o.compute for o in [org, *all_orgs()]}.values():
                await pool.refresh()
        text = note()
        for o in all_orgs():
            o.agents_changed(text)
        return text

    @r.get("/api/install/catalog")
    async def install_catalog():
        org = get_org()
        hosts = ollama_hosts(org)
        local = await local_models.overview(org.cfg, org.compute.hosts)
        have = {m["model"] for m in local["installed"]}
        tier_models = [dict(t, present=_has_model(have, t["model"])) for t in inst.tier_models(org.cfg)]
        readiness = agent_setup.states(org.cfg)
        return {"os": inst.OS_KEY, "mock": bool(org.cfg.get("mock_mode")),
                "items": [item_view(org, k, v, readiness) for k, v in inst.catalog(org.cfg).items()],
                "models": {"hosts": hosts, "recommended": recommended_models(org, have, card_gb(hosts, local)),
                           "too_big": [m for t in tier_models if not t["present"]
                                       for m in [too_big(t["model"], card_gb(hosts, local))] if m],
                           "tier_models": tier_models, **local},
                "gpt": await asyncio.to_thread(gpt_view, org.cfg),
                "reach": reach_view(org.cfg),
                "jobs": jobs.list()}

    @r.get("/api/install/jobs")
    async def install_jobs():
        return {"jobs": jobs.list()}

    @r.post("/api/install/agent", dependencies=guard)
    async def install_agent(body: InstallIn):
        org = get_org()
        item = inst.catalog(org.cfg).get(body.key)
        if not item:
            raise HTTPException(404, f"Unknown agent '{body.key}'.")
        command = item.get(inst.OS_KEY)
        if not command:
            raise HTTPException(400, f"{item['name']} has no installer for this kind of computer. See {item.get('docs') or 'its website'}.")
        running = jobs.running("agent", body.key)
        if running:
            return {"ok": True, "job": running.to_dict()}
        job = jobs.new("agent", body.key, f"Install {item['name']}")
        job.note(f"> {command}")
        if org.cfg.get("mock_mode"):
            jobs.spawn(inst.simulate(job))
        elif body.window and inst.open_terminal(command, f"Installing {item['name']}"):
            job.status = "window"
            job.note("The installer opened in a new window. Follow it there; this page updates when it's done.")
            jobs.spawn(_watch(job, lambda: inst.installed_path(org.cfg, body.key), redetect))
        else:
            async def bg():
                await inst.run_background(job, command)
                redetect()
                if job.status == "done" and not inst.installed_path(org.cfg, body.key):
                    job.note("Installed, but Workforce can't find it yet. Restart Workforce to finish.")
            jobs.spawn(bg())
        return {"ok": True, "job": job.to_dict()}

    @r.post("/api/install/setup", dependencies=guard)
    async def run_setup(body: InstallIn):
        org = get_org()
        item = inst.catalog(org.cfg).get(body.key)
        if not item or not item.get("setup"):
            raise HTTPException(404, "Nothing to set up for that agent.")
        if org.cfg.get("mock_mode"):
            return {"ok": True, "opened": False, "message": "(demo) The setup window would open here.", "command": item["setup"]}
        command = item["setup"]
        path = inst.installed_path(org.cfg, body.key)
        if body.key in ("claude_code", "codex") and path and not str(path).startswith("("):
            args = command.partition(" ")[2]
            command = (f"& '{path}' {args}" if inst.IS_WINDOWS else f"'{path}' {args}").strip()   # its folder is often missing from PATH
        if body.key == "codex":
            signing_in["until"] = time.time() + 600
        opened = inst.open_terminal(command, f"Setting up {item['name']}")
        return {"ok": True, "opened": opened, "command": command,
                "message": (f"Setup opened in a new window. {item.get('setup_note', '')}" if opened else
                            "No window could be opened here. Run this in a terminal: " + command)}

    @r.post("/api/install/redetect", dependencies=guard)
    async def install_redetect():
        new = redetect()
        return {"ok": True, "new": new, "detected": get_org().cfg.get("detected_agents", {})}

    @r.post("/api/install/model", dependencies=guard)
    async def install_model(body: ModelIn):
        org = get_org()
        model = body.model.strip()
        if not inst.MODEL_NAME.match(model):
            raise HTTPException(400, "That isn't a valid model name. Example: qwen2.5-coder:7b")
        hosts = ollama_hosts(org)
        if not hosts:
            raise HTTPException(400, "Ollama is turned off in the configuration.")
        host = next((h for h in hosts if h["name"] == body.host), None) if body.host else hosts[0]
        if not host:
            raise HTTPException(404, f"No Ollama machine named '{body.host}'.")
        running = jobs.running("model", model)
        if running and running.host == host["name"]:
            return {"ok": True, "job": running.to_dict()}
        local_models.choose(all_cfgs(), model, removed=False)
        job = jobs.new("model", model, f"Download {model} on {host['name']}", host=host["name"], asked=True)
        if org.cfg.get("mock_mode"):
            jobs.spawn(inst.simulate(job))
        else:
            async def go():
                await inst.pull_model(job, host["url"], model)
                await org.compute.refresh()
                if job.status == "done":
                    for o in all_orgs():
                        o.agents_changed(f"Model {model} downloaded on {host['name']}. Local tiers that use it can run there now.")
            jobs.spawn(go())
        return {"ok": True, "job": job.to_dict()}

    @r.post("/api/install/model/switch", dependencies=guard)
    async def switch_model(body: ModelSwitchIn):
        """Turn a model on or off for staff in every business. Off: it stays on disk, and no tier runs it."""
        org = get_org()
        name = local_models.full(body.model)
        if not inst.MODEL_NAME.match(name):
            raise HTTPException(400, "That isn't a valid model name.")
        after = {"text": "", "problem": ""} if body.on else local_models.if_off(org.cfg, org.compute.hosts, name)
        if after["problem"]:
            raise HTTPException(409, f"{name} stays on. {after['problem']}")
        local_models.choose(all_cfgs(), name, off=not body.on)
        note = (f"The local model {name} is on again." if body.on else
                f"The local model {name} is turned off. {after['text']}".strip())
        return {"ok": True, "message": await models_changed(lambda: note)}

    @r.post("/api/install/model/uninstall", dependencies=guard)
    async def uninstall_model(body: ModelRemoveIn):
        """Delete a model from a machine. Without confirm: only what that means, in words, to ask the boss."""
        org = get_org()
        cfg, pool = org.cfg, org.compute
        hosts = [h for h in pool.hosts if h.kind == "ollama"]
        host = next((h for h in hosts if body.host in (None, h.name)), None)
        if not host:
            raise HTTPException(404, f"No Ollama machine named '{body.host}'.")
        seen = await local_models.look(cfg, host.url)
        if seen is None:
            raise HTTPException(409, "Ollama isn't answering. Start it, then try again.")
        model = next((m for m in seen["tags"] if local_models.full(m) == local_models.full(body.model)), None)
        if not model:
            raise HTTPException(404, f"{body.model} isn't installed there any more.")
        try:
            ask = local_models.check_uninstall(cfg, pool, host, model, seen, jobs)
            if not body.confirm:
                return {"ok": True, "ask": ask}
            await local_models.delete(cfg, pool, host, model, model in seen["loaded"])
        except local_models.Refused as e:
            raise HTTPException(409, str(e))
        gb = local_models.frees(seen, model) / 1e9
        before = local_models.tiers_on(cfg).get(local_models.full(model), [])
        elsewhere = any(h is not host and model in h.models for h in hosts)      # still off there, if it was
        kept = [] if elsewhere else local_models.copies_off(cfg, hosts, model)
        for copy_name in kept:
            local_models.choose(all_cfgs(), copy_name, off=True)
        local_models.choose(all_cfgs(), model, off=None if elsewhere else False, removed=True)

        def note() -> str:
            moved = {t: m for m, tiers in local_models.tiers_on(cfg).items() for t in tiers
                     if t in before and m != local_models.full(model)}
            return (f"Uninstalled the local model {model}{f', which freed {gb:.1f} GB' if gb else ''}. "
                    f"{', '.join(kept) + (' stays' if len(kept) == 1 else ' stay') + ' turned off. ' if kept else ''}"
                    f"{local_models.moves_text(moved, done=True)}").strip()
        return {"ok": True, "message": await models_changed(note)}

    @r.post("/api/install/custom_agent", dependencies=guard)
    async def add_agent(body: AgentIn):
        org = get_org()
        builtin = set(DEFAULTS["tiers"]) | set(DEFAULTS["cli_agents"]) | set(inst.CATALOG)
        try:
            spec = inst.normalize_agent(body.name.strip(), body.model_dump() if hasattr(body, "model_dump") else body.dict(), builtin)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        name = body.name.strip()
        trial = copy.deepcopy(org.cfg)
        inst.merge_custom_agents(trial, {**trial.get("custom_agents", {}), name: spec})
        try:
            validate(trial)
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        path = inst.custom_agents_path(org.cfg)
        agents = inst.read_custom_agents(path)
        agents[name] = spec
        inst.write_custom_agents(path, agents)
        inst.merge_custom_agents(org.cfg, {**org.cfg.get("custom_agents", {}), name: spec})
        found = bool(detect_agents(org.cfg).get(name))
        for o in all_orgs():
            o.agents_changed(f"New agent type added: {spec['label']} (tier {name})."
                             + (" Managers can hire it now." if found else " It isn't installed yet."))
        return {"ok": True, "name": name, "installed": found, "saved_to": str(path)}

    @r.delete("/api/install/custom_agent/{name}", dependencies=guard)
    async def remove_agent(name: str):
        org = get_org()
        if name not in (org.cfg.get("custom_agents") or {}):
            raise HTTPException(404, f"'{name}' isn't an agent you added.")
        staff = [a.name for o in all_orgs() for a in o.agents.values() if a.alive and a.tier == name]
        if staff:
            return {"ok": False, "error": f"{len(staff)} staff use this tier ({', '.join(staff[:5])}). "
                                          "Change their tier or fire them first."}
        path = inst.custom_agents_path(org.cfg)
        agents = inst.read_custom_agents(path)
        agents.pop(name, None)
        inst.write_custom_agents(path, agents)
        inst.remove_custom_agent(org.cfg, name)
        for o in all_orgs():
            o.agents_changed(f"Agent type removed: {name}.")
        return {"ok": True}


    # ------------------------------------------------------------------ what's already on this computer
    def notify_all(note: str) -> None:
        for o in all_orgs():
            o.agents_changed(note)

    @r.get("/api/setup/discover")
    async def discover_here():
        org = get_org()
        hosts = org.compute.status()
        if org.cfg.get("mock_mode"):
            return {"mock": True, "ollama": {"bin": "(demo) ollama", "app": None},
                    "comfy_installs": [{"kind": "portable", "label": "ComfyUI portable", "path": "(demo) C:\\ComfyUI_windows_portable",
                                        "can_start": True}],
                    "hosts": hosts, "notes": ["(demo) Tier local_lead: using qwen2.5-coder:14b (qwen2.5:32b isn't installed)"],
                    "checkpoint": org.cfg["comfyui"].get("checkpoint"), "agents": agent_setup.states(org.cfg)}
        installs = await asyncio.to_thread(discover.find_comfy_installs)
        for i in installs:
            i["can_start"] = bool(i.get("start") and all(i["start"]))
            if not any(h["kind"] == "comfyui" and h.get("up") for h in hosts):
                i["checkpoints_on_disk"] = discover.checkpoints_on_disk(i.get("comfy_dir"))[:20]
        return {"mock": False, "ollama": discover.find_ollama(), "comfy_installs": installs, "hosts": hosts,
                "notes": list(org.compute.notes), "checkpoint": org.cfg["comfyui"].get("checkpoint"),
                "wanted_checkpoint": org.cfg["comfyui"].get("wanted_checkpoint"), "agents": agent_setup.states(org.cfg)}

    @r.post("/api/setup/start", dependencies=guard)
    async def start_local(body: StartIn):
        org = get_org()
        if org.cfg.get("mock_mode"):
            return {"ok": True, "message": f"(demo) {body.what} would start here."}
        try:
            if body.what == "ollama":
                started = discover.start_ollama(env=discover.ollama_env(org.cfg))
            elif body.what == "comfyui":
                installs = await asyncio.to_thread(discover.find_comfy_installs)
                if 0 <= body.index < len(installs):
                    started = discover.start_comfy(installs[body.index])
                else:       # none in the usual places: the way it was last started here
                    here = next((h.url for h in org.compute.hosts if h.kind == "comfyui" and discover.is_local_url(h.url)), "")
                    started = await open_comfy(here) if here and not installs else None
                    if started is None:
                        raise HTTPException(404, "That ComfyUI install isn't there any more. Scan again.")
                    if not started:
                        return {"ok": True, "message": "ComfyUI is already running or opening. It can take a minute."}
            else:
                raise HTTPException(400, "Start what? (ollama or comfyui)")
        except (OSError, ValueError) as e:
            return {"ok": False, "error": str(e)}

        async def recheck():
            for wait in (5, 10, 20, 40):
                await asyncio.sleep(wait)
                await org.compute.refresh()
                if any(h.kind == body.what and h.up for h in org.compute.hosts):
                    return
        jobs.spawn(recheck())
        return {"ok": True, "message": f"Starting {started}. It shows as online here in a few seconds"
                                       + (" (ComfyUI can take a minute)." if body.what == "comfyui" else ".")}

    @r.get("/api/agents/readiness")
    async def agents_readiness():
        return agent_setup.states(get_org().cfg)

    @r.get("/api/agents/models")
    async def agents_models():
        """The installed models Hermes can be set to (the chooser on its card)."""
        org = get_org()
        return {"hermes": await agent_setup.hermes_choices(org.cfg, org.compute)}

    @r.post("/api/agents/setup", dependencies=guard)
    async def agents_setup(body: AgentSetupIn):
        org = get_org()
        if body.key and body.key not in agent_setup.AGENTS:
            raise HTTPException(400, "Workforce can set up openclaw and hermes.")
        model = body.model.strip()
        if model and (body.key != "hermes" or not inst.MODEL_NAME.match(model)):
            raise HTTPException(400, "Choose one of the installed Ollama models, for Hermes.")
        if org.cfg.get("mock_mode"):
            return {"ok": True, "message": "(demo) Both agents are set up.", "agents": agent_setup.states(org.cfg)}
        only = [body.key] if body.key else None
        jobs.spawn(agent_setup.ensure(org.cfg, org.compute, jobs, notify_all, only=only,
                                       force=body.force or bool(model), model=model))
        return {"ok": True, "message": "Checking and setting up; progress shows below.", "agents": agent_setup.states(org.cfg)}

    async def open_comfy(url: str) -> str | None:
        """discover.open_comfy, unless its port already answers."""
        u = urlparse(url)
        port = u.port or 8188
        if await asyncio.to_thread(_listening, u.hostname or "127.0.0.1", port):
            return ""
        return await asyncio.to_thread(discover.open_comfy, port, lambda: r.closing)

    async def start_again(kind: str) -> str:
        """The scheduler found a local Ollama/ComfyUI down mid-run: start it the way Workforce does at launch."""
        org = get_org()
        cfg = org.cfg
        local = [h for h in org.compute.hosts if h.kind == kind and discover.is_local_url(h.url)]
        if r.closing or cfg.get("mock_mode") or not local or any(h.up for h in local):
            return ""
        if kind == "ollama":
            u = urlparse(local[0].url)
            if await asyncio.to_thread(_listening, u.hostname or "127.0.0.1", u.port or 11434):
                return ""   # something answers on its port but is broken or hung: a second copy wouldn't help
            found = await asyncio.to_thread(discover.find_ollama)
            if not cfg["ollama"].get("autostart", True) or not (found["bin"] or found["app"]):
                return ""
            if r.closing:
                return ""
            discover.start_ollama(found, discover.ollama_env(cfg))
            return "Ollama had stopped: started it again."
        cc = cfg.get("comfyui", {})
        if not cc.get("enabled", True) or not cc.get("autostart", True):
            return ""
        started = await open_comfy(local[0].url)
        return f"ComfyUI had stopped: started {started} again." if started else ""

    async def on_start() -> None:
        """Once Workforce is up: start Ollama if it's installed but not running, then set up local agents."""
        org = get_org()
        cfg = org.cfg
        if cfg.get("mock_mode"):
            return
        storage_place.resume(storage_place.base_of(cfg))   # a copy cut short when Workforce closed
        if cfg.get("choices_note"):
            org.compute.on_alert(cfg["choices_note"])
        gpt_plan.after_step(org)     # the ChatGPT plan's meter has a reading before the first GPT step, not after it
        gpt_plan.keep_reading(get_org)      # ...and a new one every 10 minutes after that
        org.compute.autostart = start_again
        tried = org.compute._autostart_ts     # this start-up is starting them: staff waiting for one don't start it again
        tried.update(ollama=time.time(), comfyui=time.time())
        comfy_asked = False
        try:
            await org.compute.refresh()
            local = [h for h in org.compute.hosts if h.kind == "ollama" and discover.is_local_url(h.url)]
            found = discover.find_ollama()
            if (local and not any(h.up for h in local) and cfg["ollama"].get("autostart", True)
                    and (found["bin"] or found["app"]) and not r.closing):
                discover.start_ollama(found, discover.ollama_env(cfg))
                org.compute.notes.append("Started Ollama (it was installed but not running).")
                for _ in range(15):
                    await asyncio.sleep(2)
                    await org.compute.refresh()
                    if any(h.up for h in local):
                        break
                else:
                    org.compute.on_alert("Workforce started Ollama, but it isn't answering after 30 seconds. Open Setup "
                                         "to check it.")
            tried.pop("ollama", None)
            jobs.spawn(comfy_on_start())     # clears its own mark
            comfy_asked = True
            if cfg.get("auto_setup_agents", True):
                await agent_setup.ensure(cfg, org.compute, jobs, notify_all)
        except Exception as e:  # noqa: BLE001 - never stop Workforce from starting
            errorlog.note("startup check", e)
            org.compute.notes.append(f"Startup check: {type(e).__name__}: {e}")
            tried.pop("ollama", None)
            if not comfy_asked:
                tried.pop("comfyui", None)

    async def comfy_on_start() -> None:
        """ComfyUI running: remember how it was started. Not running: start it that way (or as found on disk)."""
        org = get_org()
        cc = org.cfg.get("comfyui", {})
        local = [h for h in org.compute.hosts if h.kind == "comfyui" and discover.is_local_url(h.url)]
        if not cc.get("enabled", True) or not local:
            return
        started = None
        try:
            up = [h for h in local if h.up]
            if up:
                for h in up:
                    await asyncio.to_thread(discover.remember_comfy, urlparse(h.url).port or 8188)
                return
            if not cc.get("autostart", True):
                return
            started = await open_comfy(local[0].url)
            if r.closing:
                return
            if started is None:
                org.compute.notes.append("ComfyUI isn't running and Workforce didn't find one it can start: start it "
                                         "yourself once, and Workforce will start it the same way next time.")
                return
            org.compute.notes.append(f"Started {started} (it wasn't running)." if started
                                     else "ComfyUI is already opening: waiting for it.")
            for _ in range(45):
                await asyncio.sleep(4)
                await org.compute.refresh()
                if any(h.up for h in local):
                    break
            else:
                org.compute.on_alert("ComfyUI is running or was just started, but it isn't answering after 3 minutes. "
                                     "If Workforce started it, its log is ~/.workforce/logs/comfyui.log.")
        except Exception as e:  # noqa: BLE001
            errorlog.note("starting ComfyUI", e)
            org.compute.notes.append(f"Starting ComfyUI: {type(e).__name__}: {e}")
        finally:
            if not started:         # one that was started and crashed waits its 10 minutes like any other
                org.compute._autostart_ts.pop("comfyui", None)

    r.closing = False        # Workforce is quitting: start nothing more
    r.on_start = lambda: jobs.spawn(on_start())

    return r


def _has_model(have: set[str], model: str) -> bool:
    return model in have or (":" not in model and f"{model}:latest" in have)


def _last(jobs: "inst.Jobs", key: str) -> dict | None:
    done = [j for j in jobs.items.values() if j.kind in ("agent", "setup") and j.target == key]
    return max(done, key=lambda j: j.started).to_dict() if done else None


async def _watch(job: "inst.Job", found, on_found, every: float = 3.0, limit_s: float = 1800) -> None:
    """An installer running in its own window: wait until the program appears, then finish the job."""
    waited = 0.0
    while waited < limit_s:
        await asyncio.sleep(every)
        waited += every
        inst.refresh_path()
        if found():
            on_found()
            job.end(True, "Installed.")
            return
    job.end(False, "Didn't see it installed after 30 minutes. If the installer finished, restart Workforce.")
