"""Desktop handoff tests. No real dashboard, shortcut or installer is started."""
import json
import os
import subprocess
import sys

import pytest

from workforce import app, running


def test_restart_keeps_desktop_entry_and_skips_fresh(monkeypatch, tmp_path):
    entry = str(tmp_path / "a folder" / "desktop.py")
    monkeypatch.setattr(sys, "argv", [entry, "--app", "--config", "my cfg.yaml", "--fresh"])
    calls = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: calls.append((cmd, kw)))
    app.start_new_copy()
    (cmd, opts), = calls
    assert cmd == [sys.executable, entry, "--app", "--config", "my cfg.yaml"]
    assert opts["env"]["WORKFORCE_WAIT_PID"] == str(os.getpid())


def test_focus_only_live_window(monkeypatch, tmp_path):
    path = tmp_path / "running.json"
    marker = json.dumps({"pid": 123, "port": 9876})
    path.write_text(marker)
    path.with_name("running.lock").write_text(marker)
    monkeypatch.setattr(running, "_lock", lambda _: None)
    monkeypatch.setattr(running, "_responds", lambda _: True)
    monkeypatch.setattr(running.webbrowser, "open", lambda _: pytest.fail("opened a browser"))
    seen = []

    def focus(pid):
        seen.append(pid)
        return True

    with pytest.raises(SystemExit) as exit_info:
        running.only_copy(path, focus=focus)
    assert exit_info.value.code == 0 and seen == [123]
    locks = iter([None, 45])
    monkeypatch.setattr(running, "_lock", lambda _: next(locks))
    monkeypatch.setattr(running, "_responds", lambda _: path.unlink() is None)
    assert running.only_copy(path, focus=focus) == 45
    assert seen == [123]


@pytest.mark.skipif(os.name != "nt", reason="Windows handle wait")
def test_wait_for_windows_exit(monkeypatch):
    with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(.2)"],
                          creationflags=subprocess.CREATE_NO_WINDOW) as child:
        monkeypatch.setenv("WORKFORCE_WAIT_PID", str(child.pid))
        app.wait_for_previous_copy()
        assert child.poll() == 0
        assert "WORKFORCE_WAIT_PID" not in os.environ
    assert not app.focus_window(0)


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell and console inheritance")
def test_no_python_is_asked_about_and_no_installs_nothing(tmp_path):
    from pathlib import Path

    source, scripts = Path(__file__).resolve().parents[1] / "scripts", tmp_path / "scripts"
    scripts.mkdir()
    text = (source / "launch.ps1").read_text(encoding="utf-8").replace("$form.Show()", "$form.CreateControl()")
    ask = '[Windows.Forms.MessageBox]::Show($form, $ask, "Workforce", "YesNo", "Question")'
    assert text.count(ask) == 1 and text.count('"winget.exe" "install') == 1
    text = text.replace(ask, '$(Write-Output $ask | Out-Host; "No")').replace('"winget.exe" "install', '"nothing.exe" "install')
    (scripts / "launch.ps1").write_text(text, encoding="utf-8")
    (scripts / "find_python.ps1").write_text("function Find-Python {}")
    (scripts / "install.ps1").write_text("New-Item ran.txt")
    r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                        str(scripts / "launch.ps1")], cwd=tmp_path, env=dict(os.environ, USERPROFILE=str(tmp_path / "profile")),
                       capture_output=True, text=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW)
    assert r.returncode == 0 and "Workforce needs Python" in r.stdout and not (tmp_path / "ran.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell and console inheritance")
def test_hidden_launcher_with_fake_app(tmp_path):
    """Run the launch chain in isolation. No real installer, app, windows or shortcuts."""
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "scripts"
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    launcher = (source / "launch.ps1").read_text(encoding="utf-8")
    launcher = launcher.replace("$form.Show()", "$form.CreateControl()")
    launcher = launcher.replace('(New-Object -ComObject WScript.Shell).Popup($message, 0, "Workforce", 16) | Out-Null',
                                "Write-Output $message")
    script = scripts / "launch.ps1"
    script.write_text(launcher, encoding="utf-8")
    (scripts / "install.ps1").write_text("Write-Output 'test only'; exit 1")
    (scripts / "find_python.ps1").write_text("function Find-Python { 'python' }")
    env = dict(os.environ, USERPROFILE=str(tmp_path / "profile"), PYTHONUTF8="0")
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
           str(script), "--config", "a b.yaml"]

    def launch():
        return subprocess.run(cmd, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30,
                              creationflags=subprocess.CREATE_NO_WINDOW)

    failed = launch()
    assert failed.returncode == 1 and "Installation did not finish" in failed.stdout and "launcher.log" in failed.stdout
    env["TEST_PYTHON"] = sys.executable
    script.write_text(launcher.replace(r'Join-Path $root ".venv\Scripts\python.exe"', '$env:TEST_PYTHON'),
                      encoding="utf-8")
    (scripts / "desktop.py").write_bytes((source / "desktop.py").read_bytes())
    package = tmp_path / "workforce"
    package.mkdir()
    (package / "__init__.py").touch()
    (package / "__main__.py").write_text("""
import subprocess, sys
def main():
    print(sys.argv)
    probe = ("import ctypes as c, sys; k = c.windll.kernel32; k.GetConsoleWindow.restype = c.c_void_p; "
             "h = k.GetConsoleWindow(); print(sys.flags.utf8_mode, int(bool(h and c.windll.user32.IsWindowVisible(c.c_void_p(h)))))")
    child = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    print("UTF8 and child visible", child.stdout.strip())
    raise SystemExit(0)
""")
    result = launch()
    assert result.returncode == 0, result.stdout
    log = tmp_path / "profile/.workforce/logs/desktop.log"
    for _ in range(100):
        if log.exists() and "child visible" in log.read_text(encoding="utf-8"):
            break
        import time
        time.sleep(.1)
    assert "'--app', '--config', 'a b.yaml'" in log.read_text(encoding="utf-8")
    assert "UTF8 and child visible 1 0" in log.read_text(encoding="utf-8")
