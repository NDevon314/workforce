"""What differs on a Mac. The platform is faked, so these run everywhere; the start scripts need a real shell."""
import os
import shutil
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from workforce import __main__ as cli
from workforce import app, discover, history, installer
from workforce.tools.base import ToolError, safe_path

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def mac(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(installer, "IS_WINDOWS", False)
    monkeypatch.setattr(discover, "IS_WINDOWS", False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return tmp_path


def test_started_from_finder_the_programs_are_still_found(mac, monkeypatch):
    (mac / ".claude" / "local").mkdir(parents=True)
    monkeypatch.setenv("PATH", os.pathsep.join(["/usr/bin", "/bin"]))
    installer.refresh_path()
    assert str(mac / ".claude" / "local") in os.environ["PATH"].split(os.pathsep)

    seen = []
    monkeypatch.setattr(installer, "refresh_path", lambda: seen.append("path"))

    def stop(*a, **kw):
        seen.append("config")
        raise SystemExit(0)

    monkeypatch.setattr(cli, "load_config", stop)
    monkeypatch.setattr(cli, "load_secrets_into_env", lambda: None)
    monkeypatch.setattr(sys, "argv", ["workforce"])
    with pytest.raises(SystemExit):
        cli.main()
    assert seen == ["path", "config"]       # before anything looks for claude or codex


def test_the_command_inside_ollama_app_is_found(mac, monkeypatch):
    monkeypatch.setattr(discover.shutil, "which", lambda _: None)
    inside = mac / "Applications" / "Ollama.app" / "Contents" / "Resources"
    inside.mkdir(parents=True)
    (inside / "ollama").write_text("")
    found = discover.find_ollama()
    assert found["app"] and found["bin"]


def test_an_apostrophe_in_a_process_line_is_not_an_error(monkeypatch):
    monkeypatch.setattr(discover, "IS_WINDOWS", False)
    assert discover._split_cmdline("python /Users/x/Sam's/main.py")[-1].endswith("main.py")


def test_the_installer_window_suits_the_macs_shell(mac, monkeypatch):
    started = []
    monkeypatch.setattr(installer.subprocess, "Popen", lambda argv, **kw: started.append(argv))
    assert installer.open_terminal('echo "hi"', "Installing X")
    assert started[0][0] == "osascript" and "read -p" not in started[0][2] and 'echo \\"hi\\"' in started[0][2]


def test_the_macs_stand_in_git_is_never_run(mac, monkeypatch):
    monkeypatch.setattr(history.shutil, "which", lambda _: "/usr/bin/git")
    monkeypatch.setattr(history, "_mac_developer_tools", lambda: False)
    assert history._git_exe() is None
    monkeypatch.setattr(history, "_mac_developer_tools", lambda: True)
    assert history._git_exe()


def test_workforces_folder_is_reserved_in_any_capitals(tmp_path):
    with pytest.raises(ToolError, match="reserved"):
        safe_path(tmp_path, ".WorkForce/state.json")


def test_cmd_q_saves_and_closes_first(mac, monkeypatch):
    """Cmd+Q ends the process inside webview.start(), so nothing after it runs."""
    class Server:
        started, should_exit, stopped = True, False, False

        def run(self):
            while not self.should_exit:
                time.sleep(.01)
            self.stopped = True

    server, closing = Server(), []

    class Closing:
        def __iadd__(self, handler):
            closing.append(handler)
            return self

    def start():
        assert [handler() for handler in closing] == [None]     # None: the window may close
        assert server.stopped
        raise SystemExit(0)

    window = types.SimpleNamespace(events=types.SimpleNamespace(closing=Closing()))
    monkeypatch.setitem(sys.modules, "webview", types.SimpleNamespace(start=start))
    monkeypatch.setattr(app, "Server", lambda config: server)
    monkeypatch.setattr(app, "wait_ready", lambda url: True)
    monkeypatch.setattr(app, "_open_window", lambda *a: window)
    with pytest.raises(SystemExit):
        app.run_app(types.SimpleNamespace(state=types.SimpleNamespace()), port=1)


def test_the_double_click_file_is_executable_and_keeps_unix_line_endings():
    if not (ROOT / ".git").exists() or not shutil.which("git"):
        pytest.skip("not a git copy")
    mode = subprocess.run(["git", "ls-files", "-s", "Start Workforce.command"], cwd=ROOT,
                          capture_output=True, text=True).stdout
    assert mode.startswith("100755")
    assert "*.command text eol=lf" in (ROOT / ".gitattributes").read_text(encoding="utf-8")


FAKE_PYTHON = """#!/bin/sh
case "$*" in
  "-m venv --clear .venv") mkdir -p .venv/bin && cp "$PYTHON" .venv/bin/python ;;
  "-m pip install -e"*) echo install >> calls; exit ${FAIL:-0} ;;
  "-m workforce"*) echo "open $*" >> calls ;;
esac
"""


@pytest.mark.skipif(os.name == "nt", reason="needs a Unix shell")
def test_first_start_installs_then_only_after_a_change(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "Start Workforce.command", tmp_path / "Start Workforce.command")
    for name in ("common.sh", "install.sh", "run.sh"):
        shutil.copy(ROOT / "scripts" / name, scripts / name)
    (tmp_path / "workforce").mkdir()
    for name in ("pyproject.toml", "config.example.yaml", "workforce/__init__.py"):
        (tmp_path / name).write_text("one\n")
    fake = tmp_path / "python"
    fake.write_bytes(FAKE_PYTHON.encode())
    fake.chmod(0o755)

    def start(**env):
        (tmp_path / "calls").write_text("")
        done = subprocess.run(["bash", str(tmp_path / "Start Workforce.command"), "--mock"], stdin=subprocess.DEVNULL,
                              env=dict(os.environ, PYTHON=str(fake), **env), capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stdout + done.stderr
        return (tmp_path / "calls").read_text().splitlines()

    opened = "open -m workforce --app --mock"
    assert start() == ["install", opened]
    assert start() == [opened]
    (tmp_path / "workforce" / "__init__.py").write_text("two\n")
    assert start() == ["install", opened]
    (tmp_path / "workforce" / "__init__.py").write_text("three\n")
    assert start(FAIL="1")[-1] == opened          # no network: what's there still opens
