import asyncio
import os
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from workforce import gpt_plan  # noqa: E402
from workforce.config import load_config  # noqa: E402
from workforce.org import Org  # noqa: E402
from workforce.providers import claude_login, codex_login  # noqa: E402

REAL_CLAUDE_STATUS = claude_login.status_for
REAL_CODEX_STATUS, REAL_WHICH = codex_login.status_for, codex_login.which


@pytest.fixture(autouse=True)
def _private_home(tmp_path_factory, monkeypatch):
    """Every test gets its own home folder, so nothing is written to the real ~/.workforce.
    On Windows Python finds home from USERPROFILE, not HOME, so set both."""
    home = tmp_path_factory.mktemp("home")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HERMES_HOME", str(home / "hermes"))     # on Windows Hermes lives in LOCALAPPDATA, not home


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

    monkeypatch.setattr(resource_guard, "sample", lambda: {"ram_free": 8, "disk_free": 20})
    real = httpx.AsyncHTTPTransport.handle_async_request

    async def isolated(self, request):
        url = request.url
        if url.host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"} and url.port in {11434, 8188}:
            if request.method == "GET" and url.path == "/api/ps":
                return httpx.Response(200, json={"models": []}, request=request)
            raise httpx.ConnectError("Desktop services are offline in tests", request=request)
        return await real(self, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", isolated)
