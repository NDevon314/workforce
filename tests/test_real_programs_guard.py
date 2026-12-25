"""The guard in conftest.py: no test starts or stops the computer's real Ollama or ComfyUI."""
import subprocess

import pytest

from conftest import fake_program, forbidden, refused_starts
from workforce import discover


def test_starting_the_real_program_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(discover, "IS_WINDOWS", True)      # elsewhere an app path is never run, so nothing to refuse
    nowhere = str(tmp_path.anchor) + "no-such-folder"      # nothing runs even without the guard
    for start in (lambda: discover.start_ollama({"app": f"{nowhere}/ollama app.exe", "bin": None}),
                  lambda: discover.start_ollama({"app": None, "bin": f"{nowhere}/ollama"}),
                  lambda: subprocess.run([f"{nowhere}/openclaw.cmd", "onboard"])):
        with pytest.raises(FileNotFoundError, match="Tests never"):
            start()
    assert len(refused_starts) == 3
    refused_starts.clear()


def test_which_commands_count(tmp_path):
    assert forbidden(["taskkill", "/F", "/T", "/IM", "ollama app.exe"])
    assert forbidden(["taskkill", "/F", "/T", "/PID", "4"])              # not one of the tests' own
    assert forbidden(["pkill", "-x", "ollama"]) and forbidden(["open", "-a", "ComfyUI"])
    assert forbidden(["ollama", "serve"], env={"PATH": ""})
    (tmp_path / "comfy").mkdir()
    assert not forbidden(["python", "main.py"], cwd=str(tmp_path))       # a test's own stand-in
    assert not forbidden([fake_program(tmp_path / "ollama", "pass")])
    assert not forbidden(["/opt/ollama", "--version"]) and not forbidden(["git", "status"])
