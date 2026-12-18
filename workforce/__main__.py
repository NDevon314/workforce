from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from .config import ROOT, load_config
from .secrets import load_secrets_into_env
from .server import create_app


def main() -> None:
    ap = argparse.ArgumentParser(prog="workforce", description="Run the Workforce AI company and its dashboard.")
    ap.add_argument("--config", help="Path to config.yaml (default: ./config.yaml if present)")
    ap.add_argument("--mock", action="store_true", help="Demo mode: scripted brains, no API keys or GPU needed")
    ap.add_argument("--cloud", action="store_true", help="Cloud mode: run everything on Claude for speed (local tiers upgraded)")
    ap.add_argument("--local", action="store_true", help="Local-only mode: run every paid Claude tier on its local fallback")
    ap.add_argument("--fresh", action="store_true", help="Ignore saved state and start a new company")
    ap.add_argument("--workspace", help="Override the company workspace folder")
    ap.add_argument("--app", action="store_true", help="Desktop mode: open Workforce in its own window (falls back to your browser)")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    args = ap.parse_args()
    load_secrets_into_env()  # e.g. the Claude API key saved from the Setup page (~/.workforce/secrets.env)
    overrides = {"workspace_root": args.workspace} if args.workspace else None
    cfg = load_config(args.config, mock=args.mock, overrides=overrides)
    cfg["fresh"] = args.fresh
    cfg["config_path"] = str(Path(args.config).resolve()) if args.config else str(ROOT / "config.yaml")
    if args.local:
        cfg["brain_mode"] = "local"
    if getattr(args, "cloud", False):
        cfg["brain_mode"] = "cloud"
    import os
    key_env = cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY")
    if not args.mock and not os.environ.get(key_env):
        print(f"Note: {key_env} is not set. Claude API tiers will run on local fallbacks (local-only mode).")
    found = {k: v for k, v in cfg.get("detected_agents", {}).items() if v}
    if found and not args.mock:
        print("Local agents detected: " + ", ".join(found))
    host = args.host or cfg["server"]["host"]
    if args.app:
        from .app import run_app
        run_app(create_app(cfg), host=host, port=args.port)
        return
    port = args.port or cfg["server"]["port"]
    print(f"Workforce {'(MOCK MODE) ' if args.mock else ''}dashboard: http://{host}:{port}   workspace: {cfg['workspace_root']}")
    uvicorn.run(create_app(cfg), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
