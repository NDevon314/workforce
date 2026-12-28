"""Exercise the Windows launcher without opening a window or starting Workforce."""
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts import desktop
from workforce.running import NotClosed


@pytest.fixture
def launcher(monkeypatch, tmp_path):
    box = Mock()
    run = Mock()
    monkeypatch.setattr(desktop.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(desktop.ctypes, "windll", SimpleNamespace(user32=SimpleNamespace(MessageBoxW=box)), raising=False)
    monkeypatch.setitem(sys.modules, "workforce.__main__", SimpleNamespace(main=run))
    monkeypatch.setattr(sys, "argv", ["desktop.py"])
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    old = sys.stderr
    monkeypatch.setattr(sys, "stderr", old)
    yield run, box
    if sys.stderr is not old:
        sys.stderr.close()


@pytest.mark.parametrize("choice", [0, 7, 6])
def test_continue_only_on_explicit_yes(launcher, choice):
    run, box = launcher
    run.side_effect = [NotClosed("Close Workforce in Windows first."), None]
    box.return_value = choice
    desktop.main()
    assert box.call_count == 1
    assert box.call_args.args[3] & 0x100  # No is the default
    assert run.call_count == (2 if choice == 6 else 1)
    assert ("--open-anyway" in sys.argv) == (choice == 6)


def test_long_path_keeps_recovery_advice(launcher):
    run, box = launcher
    run.side_effect = SystemExit("Folder " + "deep/" * 80 + " is missing. Reconnect the drive.")
    with pytest.raises(SystemExit):
        desktop.main()
    assert box.call_count == 1
    assert "Reconnect the drive." in box.call_args.args[1]
    assert run.call_count == 1


def test_shared_startup_advice_precedes_the_folder(tmp_path, monkeypatch):
    from workforce import storage_place

    cfg = dict(workspace_root=str(tmp_path / "saved" / "demo"), require_existing_place=True)
    base = storage_place.base_of(cfg)

    def check():
        why = storage_place.missing(cfg)
        assert why.endswith(str(base))
        assert why.index("start Workforce again") < why.index(str(base))

    check()
    base.mkdir()
    check()
    monkeypatch.setattr(storage_place, "_write_trouble", lambda folder: "denied")
    check()
