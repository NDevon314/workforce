"""Find Ollama and ComfyUI that are already on this computer, and use them as they are.

- Ollama and ComfyUI are looked for on their usual local ports (ComfyUI Desktop uses 8000, the portable and
  manual installs 8188), on OLLAMA_HOST / COMFYUI_URL, and as programs or folders on disk.
- When a tier's Ollama model or the ComfyUI checkpoint isn't installed, an installed one is used instead
  (for this run only: config.yaml is never changed, and the configured one comes back once it is installed).
- Installed but not running: Workforce starts it when it starts (ComfyUI the way it last ran), or from Setup.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

IS_WINDOWS = os.name == "nt"
LOCAL_NAMES = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "[::1]"}
OLLAMA_PORTS = [11434]
COMFY_PORTS = [8188, 8000, 8189]      # 8188: portable / manual install; 8000: ComfyUI Desktop
SCAN_WORDS = ("comfy", "stabilitymatrix", "stability matrix", "pinokio")
SCAN_LIMIT = 400                       # entries looked at per folder, so a huge drive stays quick
STANDIN_MAX_B = 14                     # largest stand-in model, in billions of parameters
KREA2_WORKFLOW = "krea2_turbo.json"   # built-in workflow for ComfyUI setups with Krea 2 Turbo and no checkpoints
KREA2_UNET = "krea2_turbo_fp8_scaled.safetensors"


def is_local_url(url: str) -> bool:
    try:
        return (urlparse(url).hostname or "").lower() in LOCAL_NAMES
    except ValueError:
        return False


def _norm(url: str, default_port: int) -> str | None:
    """'0.0.0.0:11434', 'localhost', 'http://x:1/' -> a clean http URL (0.0.0.0 means "this computer")."""
    url = (url or "").strip().rstrip("/")
    if not url:
        return None
    if "://" not in url:
        url = "http://" + url
    try:
        p = urlparse(url)
        host = p.hostname or "127.0.0.1"
        port = p.port or default_port
    except ValueError:
        return None
    if host == "0.0.0.0":
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"{p.scheme or 'http'}://{host}:{port}"


def candidate_urls(kind: str, configured: list[str], env: dict | None = None) -> list[str]:
    """Local addresses to try for Ollama or ComfyUI, the configured ones first."""
    env = os.environ if env is None else env
    port = OLLAMA_PORTS[0] if kind == "ollama" else COMFY_PORTS[0]
    out = [u for u in (_norm(c, port) for c in configured if is_local_url(_norm(c, port) or "")) if u]
    extra = env.get("OLLAMA_HOST" if kind == "ollama" else "COMFYUI_URL", "")
    if extra and (u := _norm(extra, port)) and is_local_url(u):
        out.append(u)
    out += [f"http://127.0.0.1:{p}" for p in (OLLAMA_PORTS if kind == "ollama" else COMFY_PORTS)]
    seen, res = set(), []
    for u in out:
        key = u.replace("localhost", "127.0.0.1")
        if key not in seen:
            seen.add(key)
            res.append(u)
    return res


# --------------------------------------------------------------------------- programs and folders on disk
def _env_dir(name: str) -> Path | None:
    v = os.environ.get(name)
    return Path(v) if v else None


def find_ollama() -> dict:
    """Where Ollama is installed: {'bin': path or None, 'app': the tray app on Windows/macOS or None}."""
    found = shutil.which("ollama")
    app = None
    if IS_WINDOWS:
        for base in (_env_dir("LOCALAPPDATA"), _env_dir("ProgramFiles")):
            if not base:
                continue
            d = base / "Programs" / "Ollama" if base == _env_dir("LOCALAPPDATA") else base / "Ollama"
            if not found and (d / "ollama.exe").is_file():
                found = str(d / "ollama.exe")
            if not app and (d / "ollama app.exe").is_file():
                app = str(d / "ollama app.exe")
    elif sys.platform == "darwin":
        apps = (Path("/Applications/Ollama.app"), Path.home() / "Applications" / "Ollama.app")
        app = next((str(a) for a in apps if a.is_dir()), None)
        # Homebrew's command, else the one inside the app: neither is on the PATH of a program opened from Finder.
        for p in [Path("/opt/homebrew/bin/ollama"), Path("/usr/local/bin/ollama"),
                  *([Path(app) / "Contents" / "Resources" / "ollama"] if app else [])]:
            if not found and p.is_file():
                found = str(p)
    else:
        for p in ("/usr/local/bin/ollama", "/usr/bin/ollama"):
            if not found and Path(p).is_file():
                found = p
    return {"bin": found, "app": app}


def _venv_python(d: Path) -> str | None:
    for v in ("venv", ".venv"):
        for rel in (("Scripts", "python.exe"), ("bin", "python")):
            p = d.joinpath(v, *rel)
            if p.is_file():
                return str(p)
    return None


def _comfy_memory_args(c: Path) -> list[str]:
    """Extra ComfyUI flags that keep it from crowding out Ollama and Windows, when this ComfyUI version has them.

    Pinned memory locks a model's weights in RAM (17 GB for Krea 2), so they can't be paged out and push everything
    else into the page file. Without it the weights stay in Windows' file cache, which is dropped when RAM is needed
    and is still fast to reload from."""
    try:
        cli = (c / "comfy" / "cli_args.py").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    return ["--disable-pinned-memory"] if "disable-pinned-memory" in cli else []


def _comfy_folder(d: Path) -> dict | None:
    """Recognise a ComfyUI install in folder d (portable, git/manual, Stability Matrix or Pinokio)."""
    try:
        if not d.is_dir():
            return None
        for bat in ("run_nvidia_gpu.bat", "run_amd_gpu.bat", "run_cpu.bat"):
            if (d / bat).is_file() and (d / "ComfyUI" / "main.py").is_file():
                return {"kind": "portable", "label": "ComfyUI portable", "path": str(d), "comfy_dir": str(d / "ComfyUI"),
                        "start": [str(d / bat)], "cwd": str(d)}
        for c in (d, d / "ComfyUI"):
            if (c / "main.py").is_file() and (c / "comfy").is_dir():
                py = _venv_python(c) or _venv_python(d)
                return {"kind": "manual", "label": "ComfyUI", "path": str(c), "comfy_dir": str(c),
                        "start": [py, "main.py", *_comfy_memory_args(c)] if py else None, "cwd": str(c),
                        "note": "" if py else "No virtual environment found next to it: start it the way you normally do."}
        for pk in ("Data/Packages", "Packages"):
            base = d / pk
            if base.is_dir():
                for sub in sorted(base.iterdir())[:50]:
                    if "comfy" in sub.name.lower() and (sub / "main.py").is_file():
                        exe = next((str(d / n) for n in ("StabilityMatrix.exe", "StabilityMatrix.AppImage") if (d / n).is_file()), None)
                        return {"kind": "stabilitymatrix", "label": "ComfyUI in Stability Matrix", "path": str(sub),
                                "comfy_dir": str(sub), "start": [exe] if exe else None, "cwd": str(d),
                                "note": "Opens Stability Matrix: launch ComfyUI from there."}
        api = d / "api"
        if api.is_dir():
            for sub in sorted(api.iterdir())[:50]:
                if "comfy" in sub.name.lower() and (sub / "app" / "main.py").is_file():
                    return {"kind": "pinokio", "label": "ComfyUI in Pinokio", "path": str(sub / "app"),
                            "comfy_dir": str(sub / "app"), "start": None, "cwd": str(sub),
                            "note": "Start it from Pinokio."}
    except OSError:
        return None
    return None


def scan_roots(home: Path | None = None) -> list[Path]:
    home = home or Path.home()
    roots = [home, home / "Desktop", home / "Downloads", home / "Documents", home / "AI",
             home / "OneDrive" / "Desktop", home / "OneDrive" / "Documents"]
    if IS_WINDOWS:
        roots += [Path(f"{letter}:\\") for letter in "CDEFG" if Path(f"{letter}:\\").exists()]
        roots += [p for p in (_env_dir("APPDATA"), _env_dir("LOCALAPPDATA")) if p]
    return roots


def find_comfy_installs(home: Path | None = None, roots: list[Path] | None = None) -> list[dict]:
    """ComfyUI Desktop and ComfyUI folders in the usual places (top level of home, Desktop, Downloads, drives...)."""
    out: list[dict] = []
    if IS_WINDOWS:
        la = _env_dir("LOCALAPPDATA")
        for sub in ("@comfyorgcomfyui-electron", "ComfyUI"):
            exe = la / "Programs" / sub / "ComfyUI.exe" if la else None
            if exe and exe.is_file():
                out.append({"kind": "desktop", "label": "ComfyUI Desktop", "path": str(exe.parent), "start": [str(exe)],
                            "cwd": str(exe.parent), "comfy_dir": _desktop_base()})
                break
    elif sys.platform == "darwin" and Path("/Applications/ComfyUI.app").is_dir():
        out.append({"kind": "desktop", "label": "ComfyUI Desktop", "path": "/Applications/ComfyUI.app",
                    "start": ["open", "-a", "ComfyUI"], "cwd": "/", "comfy_dir": _desktop_base()})
    seen = {o["path"] for o in out}
    for root in roots if roots is not None else scan_roots(home):
        try:
            entries = []
            with os.scandir(root) as it:
                for i, e in enumerate(it):
                    if i >= SCAN_LIMIT:
                        break
                    if e.is_dir(follow_symlinks=False) and any(w in e.name.lower() for w in SCAN_WORDS):
                        entries.append(Path(e.path))
        except OSError:
            continue
        for d in sorted(entries):
            hit = _comfy_folder(d)
            if hit and hit["path"] not in seen:
                seen.add(hit["path"])
                out.append(hit)
    return out


def _desktop_base() -> str | None:
    """ComfyUI Desktop keeps its models and settings in the folder chosen at install (basePath)."""
    for base in ([_env_dir("APPDATA")] if IS_WINDOWS else [Path.home() / "Library" / "Application Support"]):
        cfg = base / "ComfyUI" / "config.json" if base else None
        try:
            if cfg and cfg.is_file():
                bp = json.loads(cfg.read_text(encoding="utf-8")).get("basePath")
                return str(bp) if bp else None
        except (OSError, ValueError):
            pass
    return None


def checkpoints_on_disk(comfy_dir: str | None) -> list[str]:
    if not comfy_dir:
        return []
    d = Path(comfy_dir) / "models" / "checkpoints"
    try:
        return sorted(str(p.relative_to(d)).replace("\\", "/") for p in d.rglob("*")
                      if p.suffix.lower() in (".safetensors", ".ckpt", ".pt", ".gguf") and p.is_file())[:200]
    except OSError:
        return []


# --------------------------------------------------------------------------- picking what to use
def parse_checkpoint_list(info: dict, node: str = "CheckpointLoaderSimple", field: str = "ckpt_name") -> list[str]:
    """A file list from ComfyUI's /object_info/<node>: older builds list names directly, newer ones as a COMBO."""
    try:
        spec = info[node]["input"]["required"][field]
    except (KeyError, TypeError):
        return []
    if spec and isinstance(spec[0], list):
        return [str(x) for x in spec[0]]
    if len(spec) > 1 and isinstance(spec[1], dict):
        return [str(x) for x in spec[1].get("options", [])]
    return []


def pick_checkpoint(wanted: str, have: list[str]) -> str | None:
    """The configured checkpoint if installed, else the closest installed one (an XL for an XL, and so on)."""
    if not have or wanted in have:
        return None
    w = wanted.lower()
    for key in ("xl", "flux", "sd3", "1.5", "15"):
        if key in w:
            same = [h for h in have if key in h.lower()]
            if same:
                return sorted(same)[0]
    return sorted(have)[0]


def _size_b(name: str) -> float | None:
    m = re.search(r"[:\-_](\d+(?:\.\d+)?)b\b", name.lower())
    return float(m.group(1)) if m else None


def _have(model: str, have: list[str]) -> bool:
    w = model if ":" in model else model + ":latest"
    return model in have or w in have


def pick_model(wanted: str, have: list[str]) -> str | None:
    """An installed Ollama model to use when `wanted` isn't installed (None = keep wanted)."""
    chat = [h for h in have if "embed" not in h.lower()]
    if not wanted or not chat or _have(wanted, have):
        return None
    base = wanted.split(":")[0]
    same = [h for h in chat if h.split(":")[0] == base]
    ws = _size_b(wanted)
    if ws is None:
        return sorted(same or chat)[0]
    # A stand-in is at most STANDIN_MAX_B: bigger local models run slowly enough to stall a whole company
    # (download the configured model to use a bigger one). Same family first, then any family, largest that fits.
    cap = min(ws, STANDIN_MAX_B)
    for pool in (same, chat):
        fits = sorted(((sz, h) for h in pool if (sz := _size_b(h)) is not None and sz <= cap), reverse=True)
        if fits:
            return fits[0][1]
    sized = sorted((sz, h) for h in (same or chat) if (sz := _size_b(h)) is not None)
    return sized[0][1] if sized else sorted(same or chat)[0]


def adapt(cfg: dict, hosts: list) -> list[str]:
    """Point tiers and the image checkpoint at what is actually installed. Returns notes on what changed."""
    from .local_models import is_off, usable
    notes: list[str] = []
    oc = cfg.get("ollama") or {}
    models = usable(oc, sorted({m for h in hosts if h.kind == "ollama" and h.up for m in h.models}))
    if models:
        for name, tc in cfg.get("tiers", {}).items():
            prov = tc.get("real_provider", tc.get("provider"))
            wanted = tc.get("wanted_model") or tc.get("model", "")
            prefix = ""
            if prov == "cli_agent" and str(wanted).startswith("ollama/"):
                prefix = "ollama/"          # OpenClaw is given "ollama/<model>"
            elif prov != "ollama":
                continue
            off = is_off(oc, wanted)
            use = pick_model(wanted[len(prefix):], models)
            if off and not use:
                continue                    # nothing to stand in for it: never go back to a model that's turned off
            use = prefix + use if use else None
            now = use or wanted
            if now != tc.get("model"):
                tc["model"] = now
                why = "is turned off" if off else "isn't installed"
                notes.append(f"Tier {name}: using {now}" + (f" ({wanted} {why})" if use else " (now installed)"))
            if use:
                tc["wanted_model"] = wanted
            else:
                tc.pop("wanted_model", None)
    cc = cfg.get("comfyui", {})
    up = [h for h in hosts if h.kind == "comfyui" and h.up]
    ckpts = sorted({c for h in up for c in getattr(h, "checkpoints", [])})
    unets = {u for h in up for u in getattr(h, "unets", [])}
    if up and cc.get("default_workflow"):
        # No all-in-one checkpoints, but Krea 2 Turbo's files are there: use the built-in Krea 2 workflow instead.
        wanted_wf = cc.get("wanted_workflow") or cc.get("default_workflow", "")
        use_wf = KREA2_WORKFLOW if (not ckpts and wanted_wf == "txt2img.json" and KREA2_UNET in unets) else None
        now_wf = use_wf or wanted_wf
        if now_wf != cc.get("default_workflow"):
            cc["default_workflow"] = now_wf
            notes.append(f"Images: using the {now_wf} workflow" + (" (no checkpoints installed; Krea 2 Turbo is)" if use_wf else ""))
        if use_wf:
            cc["wanted_workflow"] = wanted_wf
        else:
            cc.pop("wanted_workflow", None)
    if ckpts and cc:
        wanted = cc.get("wanted_checkpoint") or cc.get("checkpoint", "")
        use = pick_checkpoint(wanted, ckpts)
        now = use or wanted
        if now != cc.get("checkpoint"):
            cc["checkpoint"] = now
            notes.append(f"Images: using checkpoint {now}" + (f" ({wanted} isn't installed)" if use else ""))
        if use:
            cc["wanted_checkpoint"] = wanted
        else:
            cc.pop("wanted_checkpoint", None)
    return notes


# --------------------------------------------------------------------------- starting things
def _log_file(name: str) -> Path:
    d = Path.home() / ".workforce" / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{name}.log"


def ollama_env(cfg: dict) -> dict:
    """The environment to start Ollama with: this one plus `ollama: env:` from the config (a blank value removes that
    variable). Keep one model resident by default on a single local card, and give programs that call Ollama themselves
    (staff's own scripts) the size Workforce uses: asked for in another size, the same model is loaded all over again."""
    extra = (cfg.get("ollama") or {}).get("env") or {}
    names = {str(k).upper() for k in extra}
    env = {k: v for k, v in os.environ.items() if k.upper() not in names}
    env.update({str(k): str(v) for k, v in extra.items() if v not in (None, "")})
    limit = "OLLAMA_MAX_LOADED_MODELS"
    if limit not in names and limit not in {k.upper() for k in env}:
        devices = ("CUDA_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES", "ROCR_VISIBLE_DEVICES", "GGML_VK_VISIBLE_DEVICES")
        visible = next((v for k, v in env.items() if k.upper() in devices and v), "")
        if (visible and "," not in visible) or (not visible and not _multiple_cards()):
            env[limit] = "1"
    size, ctx = "OLLAMA_CONTEXT_LENGTH", (cfg.get("ollama") or {}).get("num_ctx")
    if ctx and size not in names and size not in {k.upper() for k in env}:
        env[size] = str(int(ctx))
    return env


def _multiple_cards():
    from .local_models import _adapter_sizes
    try:
        return sum(size >= 4_000_000_000 for size in _adapter_sizes()) > 1
    except OSError:
        return False


def start_ollama(found: dict | None = None, env: dict | None = None) -> str:
    """Start Ollama in the background, with `env` (see ollama_env) if given. Returns what was started."""
    found = found or find_ollama()
    if IS_WINDOWS and found.get("app"):
        subprocess.Popen([found["app"]], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0), close_fds=True, env=env)
        return "Ollama app"
    # Launch Services may discard the configured environment. Prefer the CLI
    # (also bundled inside Ollama.app) when we need to pass settings.
    if sys.platform == "darwin" and found.get("app") and (env is None or not found.get("bin")):
        subprocess.Popen(["open", "-a", found["app"]])
        return "Ollama app"
    if not found.get("bin"):
        raise FileNotFoundError("Ollama isn't installed.")
    kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if IS_WINDOWS else {"start_new_session": True}
    with open(_log_file("ollama"), "ab") as log:
        subprocess.Popen([found["bin"], "serve"], stdout=log, stderr=log, stdin=subprocess.DEVNULL, env=env, **kw)
    return "ollama serve"


COMFY_LAST = Path.home() / ".workforce" / "comfyui_start.json"


def _split_cmdline(line: str) -> list[str]:
    if IS_WINDOWS:
        import ctypes
        from ctypes import wintypes
        f = ctypes.windll.shell32.CommandLineToArgvW
        f.argtypes, f.restype = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)], ctypes.POINTER(wintypes.LPWSTR)
        n = ctypes.c_int()
        p = f(line, ctypes.byref(n))
        try:
            return [p[i] for i in range(n.value)] if p else []
        finally:
            ctypes.windll.kernel32.LocalFree(p)
    import shlex
    try:
        return shlex.split(line)
    except ValueError:       # `ps` doesn't quote, so an apostrophe in a folder's name is just a letter
        return line.split()


def _python_procs() -> list[tuple[int, str]] | None:
    """(process id, command line) of the Python processes running now. None when they can't be listed."""
    try:
        if IS_WINDOWS:
            ps = ("Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" | "
                  "ForEach-Object { \"$($_.ProcessId) $($_.CommandLine)\" }")
            done = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True,
                                  timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            done = subprocess.run(["ps", "-ax", "-o", "pid=,command="], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    out = done.stdout
    if done.returncode or not out.strip():       # Workforce itself is a Python program: an empty list is a failed one
        return None
    rows = [ln.strip().split(None, 1) for ln in out.splitlines() if "python" in ln.lower()]
    return [(int(r[0]), r[1]) for r in rows if len(r) == 2 and r[0].isdigit()]


def _python_cmdlines() -> list[str]:
    """Command lines of the Python processes running now."""
    return [line for _, line in _python_procs() or []]


def _port_in(argv: list[str]) -> str:
    """The --port a ComfyUI command line gives (`--port 9000` or `--port=9000`), else its usual one."""
    for k, a in enumerate(argv):
        if a == "--port":
            return (argv[k + 1:] or [""])[0]
        if a.startswith("--port="):
            return a[7:]
    return "8188"


def comfy_command_from(cmdlines: list[str], port: int) -> dict | None:
    """The ComfyUI command line (python main.py ...) that serves this port, with the folder to run it in."""
    for line in cmdlines:
        argv = _split_cmdline(line)
        i = next((k for k, a in enumerate(argv) if a.replace("\\", "/").split("/")[-1] == "main.py"), None)
        if i is None or i == 0:
            continue
        if _port_in(argv) != str(port):
            continue
        main = Path(argv[i])
        if main.is_absolute():
            cwd = main.parent
        else:
            cwd = next((d for d in list(Path(argv[0]).parents)[:4] if (d / "main.py").is_file() and (d / "comfy").is_dir()),
                       None)
            if cwd is None:
                continue
        return {"argv": argv, "cwd": str(cwd)}
    return None


def remember_comfy(port: int, path: Path | None = None) -> dict | None:
    """Save how the ComfyUI running on this port was started, so Workforce can start it the same way later."""
    hit = comfy_command_from(_python_cmdlines(), port)
    if hit:
        path = path or COMFY_LAST
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**hit, "port": port}, indent=1), encoding="utf-8")
    return hit


def comfy_autostart_plan(port: int, path: Path | None = None) -> dict | None:
    """What to run to start ComfyUI: the way it was last running (same flags, model folders, outputs), else the
    first install found on disk that Workforce knows how to start."""
    try:
        last = json.loads((path or COMFY_LAST).read_text(encoding="utf-8"))
        argv = [str(a) for a in last["argv"]]
        if last.get("port", port) == port and Path(argv[0]).is_file() and Path(last["cwd"]).is_dir():
            if "--disable-pinned-memory" not in argv:
                argv += _comfy_memory_args(Path(last["cwd"]))
            return {"label": "ComfyUI (the way it last ran)", "start": argv, "cwd": last["cwd"], "kind": "remembered"}
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        pass
    return next((i for i in find_comfy_installs() if i.get("start") and all(i["start"])), None)


def start_comfy(install: dict, hidden: bool = False) -> str:
    """Start a ComfyUI install found by find_comfy_installs, in its own window on Windows (or hidden, logging to
    ~/.workforce/logs/comfyui.log, when Workforce starts it by itself)."""
    argv = install.get("start")
    if not argv or not all(argv):
        raise ValueError(install.get("note") or "Workforce doesn't know how to start this one: start it yourself.")
    if IS_WINDOWS and hidden and not argv[0].lower().endswith(".bat") and install.get("kind") != "desktop":
        log = open(_log_file("comfyui"), "ab")  # noqa: SIM115 - handed to the child process
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(argv, cwd=install.get("cwd"), stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                         creationflags=flags, close_fds=True)
    elif IS_WINDOWS:
        if argv[0].lower().endswith(".bat"):
            argv = ["cmd", "/c", argv[0]]
        subprocess.Popen(argv, cwd=install.get("cwd"), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    else:
        log = open(_log_file("comfyui"), "ab")  # noqa: SIM115
        subprocess.Popen(argv, cwd=install.get("cwd"), stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                         start_new_session=True)
    return install["label"]


# --------------------------------------------------------------------------- stopping things (quitting Workforce)
_WORKFORCE_CMD = re.compile(r"""(?:-m\s+workforce|(?:^|[\s"'/\\])scripts[\\/]desktop\.py["']?|/bin/workforce|[\\/]workforce(?:\.exe|-script\.py)[\"']?)(?=\s|$)""", re.I)


def quit_log(message: str) -> None:
    """Leave a durable breadcrumb even when the desktop app has no console."""
    try:
        with _log_file("quit").open("a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} {message}\n")
    except OSError:
        pass  # disk full or read-only: never prevent saving or closing


def comfy_running(port: int) -> bool:
    """Is a ComfyUI for this port running? One that is still opening doesn't answer on its port for a minute or more.
    Yes when that can't be told: a second one would race the first."""
    procs = _python_procs()
    return procs is None or any(_is_comfy(line, port) for _, line in procs)


_OPENING = threading.Lock()
_OPENED: dict[int, float] = {}      # port -> when it was last started here
OPENING_S = 120                     # a .bat starts Python a while after it returns: until then it isn't in the list


def open_comfy(port: int, closing=lambda: False) -> str | None:
    """Start this computer's ComfyUI, hidden. "" when one is already running or opening (a second would race it for
    the port), None when there's none to start. The start-up and a waiting job can ask at the same moment."""
    with _OPENING:
        if time.monotonic() - _OPENED.get(port, float("-inf")) < OPENING_S or comfy_running(port):
            return ""
        plan = comfy_autostart_plan(port)
        if not plan or closing():
            return None
        started = start_comfy(plan, hidden=True)
        _OPENED[port] = time.monotonic()        # only one that started: a failed one may be tried again
        return started


def _other_workforce(procs: list[tuple[int, str]]) -> bool:
    """Ignore this process and its venv launcher. Never log command lines."""
    mine = {os.getpid(), os.getppid()}
    for pid, line in procs:
        if pid not in mine and _WORKFORCE_CMD.search(line) and "--mock" not in line:
            quit_log(f"Leaving helpers open. Another Workforce matched pid={pid}, own parent={os.getppid()}.")
            return True
    return False


def _is_comfy(line: str, port: int) -> bool:
    """Is this command line the ComfyUI on that port? Many programs have a main.py, so it must be ComfyUI's own: next
    to its `comfy` folder, or started by the portable version's .bat (a relative ComfyUI\\main.py)."""
    hit = comfy_command_from([line], port)
    if hit:
        return (Path(hit["cwd"]) / "comfy").is_dir()
    argv = _split_cmdline(line)
    return _port_in(argv) == str(port) and any(re.fullmatch(r"(?:\.[\\/])?ComfyUI[\\/]main\.py", a, re.I) for a in argv)


def _end(pid: int) -> bool:
    """End a process and the ones it started."""
    if IS_WINDOWS:
        return _run_ok(["taskkill", "/F", "/T", "/PID", str(pid)])
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


def _run_ok(argv: list[str]) -> bool:
    label = argv[-1] if argv[0] == "taskkill" else argv[0]
    try:
        result = subprocess.run(argv, capture_output=True, timeout=10,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        reason = ""
        if result.returncode and b"access is denied" in (result.stderr or b"").lower():
            reason = " (access denied)"
        quit_log(f"Stop command for {label} returned {result.returncode}{reason}.")
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        quit_log(f"Stop command for {label} failed ({type(exc).__name__}).")
        return False


def _end_ollama() -> bool:
    """The tray app first (it would start the server again), then the server; the loaded models go with it."""
    if IS_WINDOWS:
        return any([_run_ok(["taskkill", "/F", "/T", "/IM", exe]) for exe in ("ollama app.exe", "ollama.exe")])
    quit_app = sys.platform == "darwin" and _run_ok(["osascript", "-e", 'quit app "Ollama"'])
    return _run_ok(["pkill", "-x", "ollama"]) or quit_app


def stop_helpers(cfg: dict, hosts) -> list[str]:
    """Quitting Workforce: close this computer's Ollama and ComfyUI, whoever started them. Other machines are left
    alone. Returns what was closed."""
    def wanted(kind: str) -> list:
        c = cfg.get(kind) or {}
        on = c.get("enabled", True) and c.get("stop_on_quit", True)
        return [h for h in hosts if h.kind == kind and is_local_url(h.url)] if on else []
    ollama, comfy = wanted("ollama"), wanted("comfyui")
    if cfg.get("mock_mode"):
        quit_log("Leaving helpers open in demo mode.")
        return []
    if not ollama:
        settings = cfg.get("ollama") or {}
        why = ("Ollama is disabled" if not settings.get("enabled", True) else
               "stop_on_quit is off" if not settings.get("stop_on_quit", True) else
               "no local Ollama host is configured")
        quit_log(f"Leaving Ollama open. {why}.")
    if not (ollama or comfy):
        return []
    quit_log(f"Checking for another Workforce before stopping helpers. Parent pid={os.getppid()}.")
    procs = _python_procs() or []
    if _other_workforce(procs):
        return []
    closed = []
    if ollama:
        quit_log("Requesting Ollama shutdown.")
        if _end_ollama():
            closed.append("Ollama")
            quit_log("At least one Ollama stop command succeeded.")
        else:
            quit_log("No Ollama stop command succeeded. It may already be closed.")
    for port in sorted({urlparse(h.url).port or 8188 for h in comfy}):
        if any([_end(pid) for pid, line in procs if _is_comfy(line, port)]):
            closed.append("ComfyUI")
    return closed
