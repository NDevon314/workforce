"""Mac paths without launching applications, probing the host or requiring Cocoa."""
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from workforce import app, discover, resource_guard

_sample = resource_guard.sample  # before the suite replaces it with fake counters


def test_mac_ollama_inherits_settings(monkeypatch, tmp_path):
    launch = Mock()
    monkeypatch.setattr(discover, "IS_WINDOWS", False)
    monkeypatch.setattr(discover, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(discover.subprocess, "Popen", launch)
    monkeypatch.setattr(discover, "_log_file", lambda _: tmp_path / "fake.log")
    monkeypatch.setattr(discover, "_multiple_cards", lambda: False)
    monkeypatch.delenv("OLLAMA_CONTEXT_LENGTH", raising=False)
    env = discover.ollama_env({"ollama": {"num_ctx": 32768}})
    bundle = "/Applications/Ollama.app"
    binary = bundle + "/Contents/Resources/ollama"
    assert discover.start_ollama({"app": bundle, "bin": binary}, env) == "ollama serve"
    args, kwargs = launch.call_args
    assert args == ([binary, "serve"],)
    assert kwargs["env"]["OLLAMA_CONTEXT_LENGTH"] == "32768"
    assert kwargs["start_new_session"]
    assert kwargs["stdout"].closed
    discover.start_ollama({"app": bundle}, env)
    launch.assert_called_with(["open", "-a", bundle])


@pytest.mark.parametrize("size", [4096, 16384])
def test_mac_memory_goes_by_what_macos_says(monkeypatch, size):
    monkeypatch.setattr(resource_guard, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(resource_guard.shutil, "disk_usage", lambda _: SimpleNamespace(free=10**10, total=10**11))
    said = {"vm_stat": f"Mach Virtual Memory Statistics: (page size of {size} bytes)\n"
                       "Pages free: 20000.\nPages inactive: 40000.\nPages speculative: 10000.\n", "sysctl": "1\n"}

    def probe(cmd, **_):
        out = said[cmd[0].rsplit("/", 1)[1]]
        if isinstance(out, Exception):
            raise out
        return out
    monkeypatch.setattr(resource_guard.subprocess, "check_output", probe)
    guard = resource_guard.RamPressure()

    def short(level):
        said["sysctl"] = level
        guard.observe(_sample())
        return guard.short
    assert _sample()["ram_free"] == round(70000 * size / 1e9, 1)
    assert not short("1") and not short("2") and not short("2"), "little free memory is normal on a small Mac"
    assert not short("4") and short("4") and not short("2") and not short("4")
    assert not short(subprocess.TimeoutExpired("sysctl", 2)) and _sample()["pressure"] is None
    said["vm_stat"] = "Pages free: 0."
    assert "ram_free" not in _sample()


@pytest.mark.skipif(sys.platform != "darwin", reason="asks the real macOS")
def test_a_real_mac_answers():
    got = _sample()
    assert got["ram_free"] >= 0 and got["pressure"] in (1, 2, 4), got


def test_mac_focus_verified_pid_or_fall_back(monkeypatch):
    target = Mock()
    target.activationPolicy.return_value = 0
    lookup = Mock(return_value=target)
    kit = SimpleNamespace(NSRunningApplication=SimpleNamespace(runningApplicationWithProcessIdentifier_=lookup),
                          NSApplicationActivationPolicyRegular=0, NSApplicationActivateAllWindows=1,
                          NSApplicationActivateIgnoringOtherApps=2)
    monkeypatch.setitem(sys.modules, "AppKit", kit)
    monkeypatch.setattr(app, "sys", SimpleNamespace(platform="darwin"))
    assert not app.focus_window(0)
    assert app.focus_window(123)
    lookup.assert_called_once_with(123)
    target.activateWithOptions_.assert_called_once_with(3)
    target.activateWithOptions_.return_value = False
    assert not app.focus_window(123)
    target.activationPolicy.return_value = 2
    assert not app.focus_window(123)
    lookup.return_value = None
    assert not app.focus_window(123)
    monkeypatch.setitem(sys.modules, "AppKit", None)
    assert not app.focus_window(123)
