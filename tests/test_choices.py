"""The owner's choices follow the businesses between two systems, and never overwrite each other unasked."""
import json

import pytest
from conftest import make_cfg
from fastapi.testclient import TestClient

from workforce import choices, preferences
from workforce.config import load_config
from workforce.server import create_app


@pytest.fixture
def systems(tmp_path, monkeypatch):
    """start("windows") is one system's own configuration and home folder; the businesses' folder is shared."""
    base = tmp_path / "businesses"
    base.mkdir()

    def start(name, typed=""):
        home = tmp_path / name
        home.mkdir(exist_ok=True)
        monkeypatch.setattr(choices.os.path, "expanduser", lambda p: str(home) if p == "~" else p)
        config = home / "config.yaml"
        if not config.exists():
            config.write_text(typed or "server: {port: 1}\n", encoding="utf-8")
        cfg = load_config(str(config))
        cfg["config_path"] = str(config)
        said = choices.sync(cfg, base)
        return cfg, said
    start.base = base
    return start


def pick(cfg, base, key, value):
    preferences.save([cfg], key, value)
    choices.chosen(cfg, base, key)


EVERY = "limits.check_in_every"


def test_a_choice_made_on_one_system_counts_on_the_other_and_back(systems):
    win, said = systems("windows", "limits: {check_in_every: 6}\ntools: {require_approval: [shell, fire]}\nweb: {enabled: true}\n")
    assert said == ""
    lin, said = systems("linux")
    assert said == "" and preferences.get(lin, EVERY) == 6 and set(lin["tools"]["require_approval"]) == {"shell", "fire"}
    pick(lin, systems.base, EVERY, 30)
    pick(lin, systems.base, "web.enabled", False)
    win, said = systems("windows")
    assert said == "" and preferences.get(win, EVERY) == 30 and win["web"]["enabled"] is False
    assert preferences.get(systems("linux")[0], EVERY) == 30


def test_changed_on_both_nothing_is_overwritten_until_the_owner_chooses(systems):
    systems("windows", "limits: {check_in_every: 6}\n")
    systems("linux")
    (systems.base.parent / "windows" / "config.yaml").write_text("limits: {check_in_every: 12}\ntools: {require_approval: [fire]}\n")
    lin, _ = systems("linux")
    pick(lin, systems.base, EVERY, 30)
    lin["tools"]["require_approval"] = ["spend"]
    choices.write_approvals(lin, ["spend"])
    choices.chosen(lin, systems.base, choices.GATES)
    for _ in range(2):
        win, said = systems("windows")
        assert "How often staff bring you choices" in said and "What waits for your yes" in said
        assert preferences.get(win, EVERY) == 12 and set(win["tools"]["require_approval"]) == {"fire", "spend"}
        assert json.loads((systems.base / choices.FILE).read_text())["choices"][EVERY] == 30
    pick(win, systems.base, EVERY, 6)
    assert preferences.get(systems("linux")[0], EVERY) == 6
    assert "How often" not in systems("windows")[1]


def test_what_is_about_one_computer_and_what_is_secret_stays(systems):
    systems("windows", "ollama: {stop_on_quit: false}\nserver: {port: 4321}\ntools: {require_approval: [run_command, fire]}\n")
    text = (systems.base / choices.FILE).read_text()
    assert not any(x in text for x in ("stop_on_quit", "keep_awake", "autostart", "4321", "server", "folder", "run_command"))
    lin, _ = systems("linux")
    assert lin["ollama"]["stop_on_quit"] is True and lin["tools"]["require_approval"] == ["fire"]


@pytest.mark.parametrize("text", ["{", "[]", '{"format": 99, "choices": {}}', '{"format": 1, "choices": []}'])
def test_a_damaged_or_newer_file_is_left_alone(systems, text):
    (systems.base / choices.FILE).write_text(text)
    cfg, said = systems("windows", "limits: {check_in_every: 6}\n")
    choices.chosen(cfg, systems.base, EVERY)
    assert said == "" and preferences.get(cfg, EVERY) == 6 and (systems.base / choices.FILE).read_text() == text


def test_a_value_that_isnt_offered_is_ignored(systems):
    (systems.base / choices.FILE).write_text(json.dumps({"format": 1, "choices": {
        EVERY: 999, "tools.allow_shell": True, choices.GATES: ["nonsense"], "limits.roadmap_approval": False}}))
    cfg, _ = systems("windows")
    assert preferences.get(cfg, EVERY) != 999 and cfg["limits"]["roadmap_approval"] is False
    assert not cfg["tools"]["require_approval"]


def test_the_demo_shares_nothing(tmp_path):
    cfg = make_cfg(tmp_path)
    with TestClient(create_app(cfg)) as c:
        assert c.post("/api/setup/preferences", json={"key": EVERY, "value": 30}).status_code == 200
    assert choices.sync(cfg, tmp_path) == "" and not list(tmp_path.rglob(choices.FILE))


def test_a_choice_made_while_the_file_is_damaged_isnt_lost(systems):
    cfg, _ = systems("windows")
    file = systems.base / choices.FILE
    before = file.read_text()
    file.write_text("{")
    cfg["tools"]["require_approval"] = ["shell"]
    choices.write_approvals(cfg, ["shell"])
    choices.chosen(cfg, systems.base, choices.GATES)
    file.write_text(before)
    cfg, said = systems("windows")
    assert said == "" and cfg["tools"]["require_approval"] == ["shell"]
    assert systems("linux")[0]["tools"]["require_approval"] == ["shell"]
