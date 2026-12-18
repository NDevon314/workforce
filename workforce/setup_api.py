"""First-run setup: API key, GPU machines, local agents and config editing, for the standalone app."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import httpx
import yaml
from fastapi import APIRouter
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .config import ROOT, load_config
from .secrets import read_secrets, secrets_path, write_secret

STATIC = ROOT / "static"


class KeyIn(BaseModel):
    key: str


class ConfigIn(BaseModel):
    text: str
    save: bool = True


class UrlIn(BaseModel):
    url: str


def _config_path(org) -> Path:
    p = org.cfg.get("config_path")
    return Path(p) if p else ROOT / "config.yaml"


def _key_env(org) -> str:
    return org.cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY")


def _claude_cli() -> dict:
    path = shutil.which("claude")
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
        async with httpx.AsyncClient(timeout=httpx.Timeout(4, connect=4)) as c:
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


def setup_router(get_org) -> APIRouter:
    r = APIRouter()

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
        return {
            "has_config": _config_path(org).exists(),
            "config_path": str(_config_path(org)),
            "has_api_key": bool(key),
            "key_env": env,
            "key_source": source,
            "key_hint": ("…" + key[-4:]) if key and len(key) >= 8 else None,
            "secrets_path": str(secrets_path()),
            "ollama": [h for h in hosts if h["kind"] == "ollama"],
            "comfyui": [h for h in hosts if h["kind"] == "comfyui"],
            "detected_agents": org.cfg.get("detected_agents", {}),
            "claude_code": _claude_cli(),
            "claude_code_logged_in": _claude_cli()["installed"],
            "local_only": org.local_only,
            "mock": bool(org.cfg.get("mock_mode")),
            "workspace": str(org.root),
        }

    @r.post("/api/setup/api_key")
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
        except Exception:
            pass
        if getattr(org, "claude_key_missing", False):
            org.claude_key_missing = False
            if org.local_only:
                org.set_local_only(False, "API key added")
        return {"ok": True, "saved_to": str(path), "key_hint": "…" + key[-4:]}

    @r.get("/api/setup/config")
    async def get_config():
        org = get_org()
        p = _config_path(org)
        if p.exists():
            return {"path": str(p), "exists": True, "text": p.read_text(encoding="utf-8")}
        example = ROOT / "config.example.yaml"
        return {"path": str(p), "exists": False, "text": example.read_text(encoding="utf-8") if example.exists() else ""}

    @r.post("/api/setup/config")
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
        return {"ok": True, "saved": True, "path": str(p), "message": "Saved. Restart Workforce to apply."}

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

    return r
