"""Versions and "what's new": CHANGELOG.md, the version the owner has seen, and the two calls the screen uses."""
import json
from pathlib import Path

from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import __version__, whats_new
from workforce.server import create_app


def _owner(tmp_path, saved_work=False):
    """The owner's own Workforce, not the demo. It's only created, never started, so nothing real runs."""
    cfg = make_cfg(tmp_path)
    cfg["mock_mode"] = False
    if saved_work:
        state = Path(cfg["workspace_root"]) / ".workforce" / "state.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text("{}", encoding="utf-8")
    return cfg


def _get(app):
    return TestClient(app).get("/api/whats-new").json()


def test_the_newest_changelog_entry_is_this_version():
    newest = whats_new.entries()[0]
    assert newest["version"] == __version__ and newest["date"] and newest["items"]


def test_a_missing_or_odd_file_gives_nothing(tmp_path, monkeypatch):
    bad = tmp_path / "CHANGELOG.md"
    for content in (None, b"\xff\xfe\x00odd", b"just words\n- a stray line\n## soon\n- not a version\n"):
        if content is not None:
            bad.write_bytes(content)
        assert whats_new.entries(bad) == []
    monkeypatch.setattr(whats_new, "CHANGELOG", tmp_path / "none.md")
    got = _get(create_app(make_cfg(tmp_path)))
    assert got == {"version": __version__, "unseen": False, "entries": []}


def test_entries_are_read_in_order(tmp_path):
    p = tmp_path / "CHANGELOG.md"
    p.write_bytes(b"# News\r\n\r\n## 1.2.0 - 2027-01-02\r\n\r\n- One.\r\n- Two.\r\n\r\n## 1.0.0\r\n- First.\r\n")
    assert whats_new.entries(p) == [{"version": "1.2.0", "date": "2027-01-02", "items": ["One.", "Two."]},
                                    {"version": "1.0.0", "date": "", "items": ["First."]}]


def test_a_new_install_has_nothing_unseen(tmp_path):
    assert _get(create_app(_owner(tmp_path)))["unseen"] is False
    assert _get(create_app(_owner(tmp_path, saved_work=True)))["unseen"] is False      # still so once there is saved work


def test_the_demo_does_not_count_as_a_new_install(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["mock_mode"] = True
    create_app(cfg)
    assert whats_new.seen_version() == ""


def test_after_an_update_it_is_unseen_until_marked(tmp_path):
    cfg = _owner(tmp_path, saved_work=True)                  # as an earlier version left it
    saved = Path.home() / ".workforce" / "whats_new.json"    # conftest gives every test its own home
    app = create_app(cfg)
    assert _get(app)["unseen"] is True
    c = TestClient(app)
    assert c.post("/api/whats-new/seen", headers={"Origin": "https://evil.example"}).status_code == 403
    assert _get(app)["unseen"] is True
    assert c.post("/api/whats-new/seen").json() == {"ok": True}
    assert json.loads(saved.read_text(encoding="utf-8")) == {"seen": __version__}
    assert _get(create_app(cfg))["unseen"] is False
    saved.write_text('{"seen": "0.1.0"}', encoding="utf-8")
    assert _get(create_app(cfg))["unseen"] is True
