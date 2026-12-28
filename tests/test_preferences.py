"""The everyday choices on the Settings page: saved next to config.yaml, and used without editing it."""
import os
import plistlib
import subprocess
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import autostart, backup, preferences
from workforce.config import DEFAULTS, load_config
from workforce.server import create_app

SITE = "/api/setup/preferences"


@pytest.fixture(autouse=True)
def _no_real_startup_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)


def _client(tmp_path, monkeypatch, mock=False):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    cfg = make_cfg(tmp_path, mock=mock)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    return TestClient(create_app(cfg))


def _rows(answer):
    return {i["key"]: i for g in answer.json()["groups"] for i in g["items"]}


def test_every_choice_is_a_real_setting_and_its_default_is_offered():
    for key in preferences.ITEMS.keys() - preferences.OWN.keys():
        assert preferences.allowed(key, preferences.get(DEFAULTS, key)), key
    assert not preferences.allowed("limits.check_in_every", False) and not preferences.allowed("web.enabled", 1)
    assert not preferences.allowed("server.host", "0.0.0.0")


def test_a_choice_counts_at_once_and_after_a_restart(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("limits:\n  check_in_every: 7\n  plan_approval: off\n", encoding="utf-8")
    cfg = load_config(str(tmp_path / "config.yaml"))
    rows = {i["key"]: i for g in preferences.view(cfg)["groups"] for i in g["items"]}
    assert rows["limits.check_in_every"]["options"][-1] == {"value": 7, "label": "Set in config.yaml (7)"}
    assert rows["limits.plan_approval"]["value"] == "off" and rows["web.enabled"]["kind"] == "switch"
    with _client(tmp_path, monkeypatch) as c:
        rows = _rows(c.post(SITE, json={"key": "limits.check_in_every", "value": 30}))
        assert rows["limits.check_in_every"]["value"] == 30 and c.app.state.org.cfg["limits"]["check_in_every"] == 30
        c.post(SITE, json={"key": "limits.plan_approval", "value": "always"})
    again = load_config(str(tmp_path / "config.yaml"))
    assert again["limits"]["check_in_every"] == 30 and again["limits"]["plan_approval"] == "always"
    assert "7" in (tmp_path / "config.yaml").read_text(), "the owner's own file is left alone"


def test_one_that_needs_a_restart_says_so(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        row = _rows(c.post(SITE, json={"key": "web.enabled", "value": False}))["web.enabled"]
        assert row["value"] is False and row["waiting"] and row["restart"]
        assert c.app.state.org.cfg["web"]["enabled"], "staff who are here keep what they started with"
        assert load_config(str(tmp_path / "config.yaml"))["web"]["enabled"] is False
        row = _rows(c.post(SITE, json={"key": "web.enabled", "value": True}))["web.enabled"]
        assert row["value"] is True and not row["waiting"]


def test_what_is_refused(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        for body in ({"key": "server.host", "value": "0.0.0.0"}, {"key": "limits.check_in_every", "value": 5},
                     {"key": "web.enabled", "value": "yes"}):
            assert c.post(SITE, json=body).status_code == 400, body
        assert c.post(SITE, json={"key": "keep_awake", "value": False}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert not (tmp_path / "preferences.yaml").exists()


@pytest.mark.parametrize("text", ["[broken", "- a list", "server.host: 0.0.0.0\nweb.enabled: maybe\n"])
def test_a_damaged_file_changes_nothing(tmp_path, text):
    (tmp_path / "config.yaml").write_text("{}")
    (tmp_path / "preferences.yaml").write_text(text)
    cfg = load_config(str(tmp_path / "config.yaml"))
    assert cfg["web"]["enabled"] is True and cfg["server"]["host"] == "127.0.0.1"


def test_the_demo_saves_nothing(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, mock=True) as c:
        assert _rows(c.post(SITE, json={"key": "hiring.personal_names", "value": True}))["hiring.personal_names"]["value"] is True
    assert not (tmp_path / "preferences.yaml").exists()
    preferences.save([{"config_path": str(tmp_path / "config.yaml"), "codex": {}}], "codex.resume_agents", True)
    assert yaml.safe_load((tmp_path / "preferences.yaml").read_text()) == {"codex.resume_agents": True}


def _start_with_computer(monkeypatch, platform):
    """Pretend to be that system. On Windows the shortcut script is stood in for."""
    monkeypatch.setattr(autostart, "PLATFORM", platform)

    def script(command, **kw):
        assert command[0] == "powershell.exe" and command[-2] == "-Folder" and command[-3].endswith("make_shortcut.ps1")
        (autostart.Path(command[-1]) / "Workforce.lnk").write_bytes(b"shortcut")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(autostart.subprocess, "run", script)


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_start_with_the_computer(tmp_path, monkeypatch, platform):
    _start_with_computer(monkeypatch, platform)
    with _client(tmp_path, monkeypatch) as c:
        assert _rows(c.get(SITE))["autostart"] == {"key": "autostart", "label": "Start Workforce when this computer starts",
                                                   "help": "It opens when you sign in.", "kind": "switch", "value": False,
                                                   "restart": False, "waiting": False}
        assert not autostart._file().exists()
        assert _rows(c.post(SITE, json={"key": "autostart", "value": True}))["autostart"]["value"] is True
        made = autostart._file()
        assert made.is_relative_to(tmp_path)
        if platform == "darwin":
            plist = plistlib.loads(made.read_bytes())
            assert plist["RunAtLoad"] is True and plist["Label"] == "com.workforce.autostart"
            assert plist["ProgramArguments"] == ["/bin/bash", str(autostart.ROOT / "Start Workforce.command")]
            assert made.parent.name == "LaunchAgents"
        elif platform == "linux":
            text = made.read_text(encoding="utf-8")
            assert "[Desktop Entry]" in text and "Exec=/bin/bash " in text and "Start Workforce.command" in text
            assert made.parent.parts[-2:] == (".config", "autostart")
        else:
            assert made.parts[-2:] == ("Startup", "Workforce.lnk")
        other = made.with_name("someone-elses")
        other.write_text("keep")
        assert _rows(c.post(SITE, json={"key": "autostart", "value": False}))["autostart"]["value"] is False
        assert not made.exists() and other.read_text() == "keep"
        assert c.post(SITE, json={"key": "autostart", "value": False}).status_code == 200, "already off"
    assert not (tmp_path / "preferences.yaml").exists(), "the computer is the only record"


def test_a_desktop_file_escapes_an_awkward_folder():
    quoted = autostart._quoted('/opt/a b/$x/100%/"q"')
    assert quoted.startswith('"') and quoted.endswith('"')
    assert r"\\$x" in quoted and "100%%" in quoted and r'\\"q' in quoted


def test_a_shortcut_that_cannot_be_made_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(autostart, "PLATFORM", "win32")
    monkeypatch.setattr(autostart.subprocess, "run", lambda command, **kw: subprocess.CompletedProcess(command, 1))
    with _client(tmp_path, monkeypatch) as c:
        assert c.post(SITE, json={"key": "autostart", "value": True}).status_code == 500
        assert _rows(c.get(SITE))["autostart"]["value"] is False


@pytest.mark.skipif(os.name != "nt", reason="a real Windows shortcut")
def test_the_real_shortcut_script_writes_only_where_told(tmp_path):
    autostart.turn({}, True)
    made = autostart._file()
    assert made.is_relative_to(tmp_path) and "launch.ps1".encode("utf-16-le") in made.read_bytes()
    assert "Hidden".encode("utf-16-le") in made.read_bytes()


@pytest.mark.parametrize("why", ["demo", "no launcher"])
def test_left_out_where_it_cannot_work(tmp_path, monkeypatch, why):
    if why == "no launcher":
        monkeypatch.setattr(autostart, "ROOT", tmp_path / "nothing here")
    with _client(tmp_path, monkeypatch, mock=why == "demo") as c:
        assert "autostart" not in _rows(c.get(SITE))
        assert c.post(SITE, json={"key": "autostart", "value": True}).status_code == 400
    assert not autostart._file().exists()


def test_quiet_hours_are_saved_and_odd_times_refused(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text("push:\n  contact: mailto:a@example.com\n  quiet_from: 22:30\n  quiet_to: soon\n",
                                          encoding="utf-8")
    cfg = load_config(str(tmp_path / "config.yaml"))
    rows = {i["key"]: i for g in preferences.view(cfg)["groups"] for i in g["items"]}
    assert rows["push.quiet"]["value"] is False and rows["push.quiet_from"]["kind"] == "time"
    assert rows["push.quiet_from"]["value"] == "22:30", "YAML reads that as a number"
    assert rows["push.quiet_to"]["value"] == "08:00", "nobody can read that one"
    with _client(tmp_path, monkeypatch) as c:
        for bad in ("25:00", "soon", "8:00", "12:60", 1320, True, ""):
            assert c.post(SITE, json={"key": "push.quiet_from", "value": bad}).status_code == 400, bad
        c.post(SITE, json={"key": "push.quiet", "value": True})
        assert _rows(c.post(SITE, json={"key": "push.quiet_from", "value": "23:15"}))["push.quiet_from"]["value"] == "23:15"
        assert c.app.state.push.cfg["push"]["quiet_from"] == "23:15", "it counts at once"
    again = load_config(str(tmp_path / "config.yaml"))["push"]
    assert again["quiet"] is True and again["quiet_from"] == "23:15" and again["contact"] == "mailto:a@example.com"


def test_backup_choices_live_in_the_backup_file(tmp_path, monkeypatch):
    drive = tmp_path / "drive"
    (tmp_path / "backup.yaml").write_text(yaml.safe_dump({"on": True, "folder": str(drive), "keep": 10}))
    with _client(tmp_path, monkeypatch) as c:
        rows = _rows(c.get(SITE))
        assert rows["backup.every"]["value"] == "day" and rows["backup.keep"]["value"] == 10
        assert rows["backup.keep"]["options"][-1] == {"value": 10, "label": "Now (10)"}
        c.post(SITE, json={"key": "backup.every", "value": "week"})
        assert _rows(c.post(SITE, json={"key": "backup.keep", "value": 3}))["backup.keep"]["value"] == 3
        for body in ({"key": "backup.every", "value": "off"}, {"key": "backup.keep", "value": 0}):
            assert c.post(SITE, json=body).status_code == 400, body
        # The Backups section's own switch keeps what was chosen here.
        assert c.post("/api/backups", json={"on": False}).json()["keep"] == 3
    saved = yaml.safe_load((tmp_path / "backup.yaml").read_text())
    assert saved == {"on": False, "folder": str(drive), "every": "week", "keep": 3}
    assert not (tmp_path / "preferences.yaml").exists()


def test_the_demo_leaves_the_backup_settings_alone(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, mock=True) as c:
        assert not {"backup.every", "backup.keep"} & _rows(c.get(SITE)).keys()
        assert c.post(SITE, json={"key": "backup.keep", "value": 3}).status_code == 400
    assert not (tmp_path / "backup.yaml").exists()


def test_the_file_editor_hears_which_choices_win(tmp_path):
    (tmp_path / "preferences.yaml").write_text("limits.check_in_every: 30\nweb.enabled: true\n", encoding="utf-8")
    typed = {"limits": {"check_in_every": 6}, "web": {"enabled": True}}
    assert preferences.over(tmp_path / "config.yaml", typed) == ["How often staff bring you choices"]
    assert preferences.over(tmp_path / "config.yaml", {}) == []
