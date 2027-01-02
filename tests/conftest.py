import asyncio
import http.server
import os
import re
import shutil
import socketserver
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workforce import config, gpt_plan  # noqa: E402
from workforce.config import load_config  # noqa: E402
from workforce.org import Org  # noqa: E402
from workforce.providers import claude_login, codex_login  # noqa: E402



def _bind_without_a_name(self):
    """The tests' small web servers. Python's own looks up this computer's name, which takes half a minute on a Mac."""
    socketserver.TCPServer.server_bind(self)
    self.server_name, self.server_port = "localhost", self.server_address[1]


http.server.HTTPServer.server_bind = _bind_without_a_name

REAL_CLAUDE_STATUS = claude_login.status_for
REAL_CODEX_STATUS, REAL_WHICH = codex_login.status_for, codex_login.which


# --------------------------------------------------------------------------- never the computer's real programs
# Installed once, when the tests are loaded, and never taken off: work a test leaves running in the background must
# not reach the real programs either. A test that fakes Popen or run itself never gets here.
REAL_PROGRAMS = {"ollama", "ollama app", "comfyui", "stabilitymatrix", "openclaw", "hermes"}
refused_starts: list[str] = []
_started_here: set[int] = set()
_real_popen_init = subprocess.Popen.__init__


def _in_temp(path) -> bool:
    """Stand-in programs and folders that tests make are all under the temp folder."""
    try:
        return Path(path).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
    except (OSError, ValueError):
        return False


def _program(word: str) -> str:
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".app"):
        name = name.removesuffix(ext)
    return name


def forbidden(args, env=None, cwd=None, shell=False) -> bool:
    """Would this command start or stop a real Ollama, ComfyUI or local agent on this computer?"""
    if isinstance(args, (str, bytes, os.PathLike)):
        text = os.fsdecode(args)
        argv = [w.strip('"') for w in re.findall(r'"[^"]*"|\S+', text)] if shell or " /" in text else [text]
    else:
        argv = [os.fsdecode(a) for a in args]
    if not argv:
        return False
    first = _program(argv[0])
    if first == "cmd" and len(argv) > 2 and argv[1].lower() == "/c":
        argv = argv[2:]
        first = _program(argv[0])
        if argv[0].lower().endswith(".bat") and first.startswith("run_"):      # ComfyUI portable
            return not _in_temp(argv[0])
    rest = [a.lower() for a in argv[1:]]
    if first == "taskkill":
        if "/pid" in rest:                  # only what the tests started themselves
            pid = (rest[rest.index("/pid") + 1:] or [""])[0]
            return not (pid.isdigit() and int(pid) in _started_here)
        return any("ollama" in a or "comfy" in a for a in rest)
    if first in ("pkill", "killall", "osascript", "open"):
        return any("ollama" in a or "comfy" in a for a in rest)
    if "main.py" in [_program(a) for a in argv[1:]] and cwd and (Path(cwd) / "comfy").is_dir():
        return not _in_temp(cwd)
    if first not in REAL_PROGRAMS or rest == ["--version"]:     # asking the version starts nothing
        return False
    found = argv[0] if os.path.dirname(argv[0]) else shutil.which(argv[0], path=(env or os.environ).get("PATH"))
    return not (found and _in_temp(found))


def _guarded_popen_init(self, args, *a, **kw):
    # Popen(args, bufsize, executable, stdin, stdout, stderr, preexec_fn, close_fds, shell, cwd, env, ...)
    arg = lambda name, i: kw.get(name, a[i] if len(a) > i else None)   # noqa: E731
    if forbidden(args, env=arg("env", 9), cwd=arg("cwd", 8), shell=arg("shell", 7)):
        refused_starts.append(str(args))
        raise FileNotFoundError("Tests never start or stop the real program (see tests/conftest.py).")
    _real_popen_init(self, args, *a, **kw)
    _started_here.add(self.pid)


subprocess.Popen.__init__ = _guarded_popen_init


@pytest.fixture(autouse=True)
def _real_programs_left_alone():
    """Fails the test that tried (or the next one, for work left running in the background)."""
    yield
    tried, refused_starts[:] = list(refused_starts), []
    if tried:
        pytest.fail(f"Tried to start or stop a real program: {tried}", pytrace=False)


@pytest.fixture(autouse=True)
def _private_home(tmp_path_factory, monkeypatch):
    """Every test gets its own home folder, so nothing is written to the real ~/.workforce.
    On Windows Python finds home from USERPROFILE, not HOME, so set both."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HERMES_HOME", str(home / "hermes"))     # on Windows Hermes lives in LOCALAPPDATA, not home


@pytest.fixture(autouse=True)
def _no_history(monkeypatch):
    """No git history of test workspaces: starting a business would run git each time. test_history.py turns it on."""
    monkeypatch.setitem(config.DEFAULTS["history"], "enabled", False)


@pytest.fixture(autouse=True)
def _no_claude_login(monkeypatch):
    """Tests never ask a real `claude` whether it is signed in: by default Claude Code counts as signed out.
    Tests of the subscription brains use the `claude_login_on` fixture with a fake `claude` program."""
    claude_login._status_cache.clear()
    monkeypatch.setattr(claude_login, "status_for", lambda *a, **k: {})


@pytest.fixture(autouse=True)
def _no_codex_login(monkeypatch):
    """Tests never find a real `codex`, its sign-in folder or an OpenAI key, and by default Codex counts as signed out.
    Tests of the GPT brains use the `codex_login_on` fixture with a fake `codex` program."""
    for k in ("CODEX_HOME", *codex_login.KEY_ENVS):
        monkeypatch.delenv(k, raising=False)
    codex_login._status_cache.clear()
    codex_login._searches.clear()
    codex_login._refused_models.clear()
    monkeypatch.setattr(codex_login, "_limited_until", 0.0)
    monkeypatch.setattr(codex_login, "which", lambda name: REAL_WHICH(name) if os.path.dirname(name) else None)
    monkeypatch.setattr(codex_login, "status_for", lambda *a, **k: False)


@pytest.fixture(autouse=True)
def _no_gpt_plan_reading(monkeypatch):
    """Tests never ask a `codex`, real or fake, for the ChatGPT plan's limits after a GPT step.
    Tests of the plan meter (test_gpt_plan.py) put `gpt_plan.start` back, with a fake `codex` program."""
    monkeypatch.setattr(gpt_plan, "_last", 0.0)
    monkeypatch.setattr(gpt_plan, "_ticker", None)
    monkeypatch.setattr(gpt_plan, "start", lambda org: None)


@pytest.fixture
def codex_login_on(monkeypatch):
    codex_login._status_cache.clear()
    monkeypatch.setattr(codex_login, "status_for", REAL_CODEX_STATUS)


@pytest.fixture
def claude_login_on(monkeypatch):
    claude_login._status_cache.clear()
    monkeypatch.setattr(claude_login, "status_for", REAL_CLAUDE_STATUS)


def fake_program(path: Path, source: str) -> str:
    """A stand-in for a CLI program, written in Python. Returns the command to run.
    POSIX: an executable script with a shebang. Windows: a .cmd launcher, like npm's shims (claude.cmd)."""
    if os.name != "nt":
        path.write_text(source)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        return str(path)
    script = path.with_suffix(".py")
    script.write_text(source)
    shim = path.with_suffix(".cmd")
    shim.write_text(f'@"{sys.executable}" "{script}" %*\r\n')
    return str(shim)


def make_cfg(tmp_path, mock=True, **mock_over):
    m = {"think_min_s": 0.005, "think_max_s": 0.02, "hang_chance": 0, "hang_first_n": 0, "stuck_after_s": 1.0}
    m.update(mock_over)
    cfg = load_config(path=str(tmp_path / "none.yaml"), mock=mock,
                      overrides={"workspace_root": str(tmp_path / "ws"), "mock": m})
    cfg["limits"]["stuck_after_s"] = m["stuck_after_s"]
    cfg["limits"]["leader_gather_s"] = 0      # leaders read each report at once
    cfg["auto_setup_agents"] = False          # tests never start Ollama or set up real agents
    cfg["ollama"]["autostart"] = False
    cfg["comfyui"]["autostart"] = False
    cfg["gpu"]["watch_s"] = 0                 # never poll a real ComfyUI queue or Ollama from tests
    cfg["gpu"]["host_check_s"] = 0            # ...or read this computer's GPU memory counters
    cfg["limits"]["local_outage_wait_s"] = 0  # a down Ollama/ComfyUI fails at once (no waiting or starting)
    return cfg


async def wait_for(cond, timeout=20.0, step=0.05):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        await asyncio.sleep(step)
    return False


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _isolate_local_compute(monkeypatch):
    """Protect normal desktop ports. MockTransport and fake servers on test ports still work."""
    import httpx
    from workforce import resource_guard

    monkeypatch.setattr(resource_guard, "sample", lambda: {"ram_free": 32, "disk_free": 200})
    real = httpx.AsyncHTTPTransport.handle_async_request

    async def isolated(self, request):
        url = request.url
        if url.host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} and url.port in {11434, 8188}:
            if request.method == "GET" and url.path == "/api/ps":
                return httpx.Response(200, json={"models": []}, request=request)
            raise httpx.ConnectError("Desktop services are offline in tests", request=request)
        return await real(self, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", isolated)
