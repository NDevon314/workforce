from __future__ import annotations

import argparse
import os
from pathlib import Path

import uvicorn

from .config import ROOT, load_config
from .secrets import load_secrets_into_env
from .server import create_app


def main() -> None:
    from .app import wait_for_previous_copy
    wait_for_previous_copy()
    ap = argparse.ArgumentParser(prog="workforce", description="Run the Workforce AI company and its dashboard.")
    ap.add_argument("--config", help="Path to config.yaml (default: ./config.yaml if present)")
    ap.add_argument("--mock", action="store_true", help="Demo mode: scripted brains, no API keys or GPU needed")
    ap.add_argument("--cloud", action="store_true", help="Cloud mode: run everything on Claude for speed (local tiers upgraded)")
    ap.add_argument("--local", action="store_true", help="Local-only mode: run every paid Claude tier on its local fallback")
    ap.add_argument("--fresh", action="store_true", help="Ignore saved state and start a new company")
    ap.add_argument("--workspace", help="Override the company workspace folder")
    ap.add_argument("--app", action="store_true", help="Desktop mode: open Workforce in its own window (falls back to your browser)")
    ap.add_argument("--remote", action="store_true",
                    help="Allow your phone and other devices to connect (sign-in required; set a password in Setup)")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--open-anyway", action="store_true",
                    help="Open even though Workforce wasn't closed on the other system or computer")
    args = ap.parse_args()
    load_secrets_into_env()  # e.g. the Claude API key saved from the Settings page (~/.workforce/secrets.env)
    overrides = {"workspace_root": args.workspace} if args.workspace else None
    from . import installer
    if not installer.IS_WINDOWS and not args.mock:
        installer.refresh_path()      # opened from Finder, PATH has only the system's folders
    cfg = load_config(args.config, mock=args.mock, overrides=overrides)
    cfg["fresh"] = args.fresh
    cfg["config_path"] = str(Path(args.config).resolve()) if args.config else str(ROOT / "config.yaml")
    from . import running, storage_place
    from .app import focus_window
    storage_place.finish(storage_place.base_of(cfg))   # a move of the files is completed before anything opens them
    from .companies import newer
    if why := storage_place.missing(cfg) or newer(cfg):
        raise SystemExit(why)     # shown the way any failure to open is (scripts/desktop.py, the Terminal window)
    marker = storage_place.base_of(cfg) / "running.json"
    only = -1 if args.mock else running.only_copy(marker, focus=focus_window if args.app else None)
    if not args.mock and not args.open_anyway and (why := running.left_open(storage_place.base_of(cfg))):
        running.release(only)
        raise running.NotClosed(why)
    from . import choices
    cfg["choices_note"] = choices.sync(cfg, storage_place.base_of(cfg))
    if args.local:
        cfg["brain_mode"] = "local"
    if getattr(args, "cloud", False):
        cfg["brain_mode"] = "cloud"
    key_env = cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY")
    if not args.mock and not os.environ.get(key_env):
        print(f"Note: {key_env} is not set. Claude API tiers will use your Claude subscription if Claude Code is signed in, "
              f"else local fallbacks (local-only mode).")
    found = {k: v for k, v in cfg.get("detected_agents", {}).items() if v}
    if found and not args.mock:
        print("Local agents detected: " + ", ".join(found))
    from .keepawake import start as keep_awake
    note = keep_awake(cfg)
    if note:
        print(note)
    from .remote import bind_plan
    plan = bind_plan(cfg, cli_remote=args.remote, cli_host=args.host, cli_port=args.port, app_mode=args.app)
    host, port = plan["host"], plan["port"]
    cfg["server"]["remote_access"] = plan["remote"]
    cfg["server"]["bound_host"] = host
    if plan["remote"]:
        from .auth import STORE
        print("Remote access is on: other devices can connect after signing in."
              + ("" if STORE.has_password() else " No password is set yet, so nobody can sign in: set one in Setup."))
    if args.app:
        from .app import free_port, port_free, run_app
        if not port:   # the same address every time (bookmarks, phone links); another free one only if it's taken
            want = int(cfg["server"]["port"])
            port = want if port_free(want) else free_port("127.0.0.1")
            if port != want:
                print(f"Port {want} is in use (is Workforce already open?), so this window uses port {port}.")
        cfg["server"]["bound_port"] = port
        app = create_app(cfg)
        app.state.close_helpers = app.state.mark_running = not args.mock
        app.state.only_copy = only
        run_app(app, host=host, port=port)
        return
    cfg["server"]["bound_port"] = port
    shown = "127.0.0.1" if host in ("0.0.0.0", "::") else host
    print(f"Workforce {'(MOCK MODE) ' if args.mock else ''}dashboard: http://{shown}:{port}   workspace: {cfg['workspace_root']}")
    app = create_app(cfg)
    app.state.close_helpers = app.state.mark_running = not args.mock
    app.state.only_copy = only
    from .app import Server
    server = Server(uvicorn.Config(app, host=host, port=port, log_level="warning",
                                           timeout_graceful_shutdown=5))   # a slow request never holds up saving and closing
    app.state.serving = lambda: server.started
    app.state.server = server
    app.state.request_exit = lambda: setattr(server, "should_exit", True)   # the dashboard's Quit button
    print("To stop Workforce: click Quit in the dashboard, or press Ctrl+C here.")
    server.run()


if __name__ == "__main__":
    main()
