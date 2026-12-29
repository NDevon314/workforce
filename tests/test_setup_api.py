"""The standalone app's setup API: status, API key storage, config validation, machine probes."""
import os
import stat

from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce.server import create_app


def _client(tmp_path, monkeypatch, mock=True):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path, mock=mock)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    return TestClient(create_app(cfg))


def test_status_and_setup_page(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        s = c.get("/api/setup/status").json()
        assert s["has_api_key"] is False and s["has_config"] is False and s["mock"] is True
        assert {"ollama", "comfyui", "detected_agents", "claude_code", "config_path"} <= set(s)
        page = c.get("/setup")
        assert page.status_code == 200 and "<h1>Settings</h1>" in page.text


def test_api_key_saved_privately_and_never_echoed(tmp_path, monkeypatch):
    key = "sk-ant-" + "test-0123456789abcdefWXYZ"   # fake, built at runtime so scanners don't trip
    with _client(tmp_path, monkeypatch, mock=False) as c:
        org = c.app.state.org
        assert org.local_only, "no key at startup => local-only"
        bad = c.post("/api/setup/api_key", json={"key": "nope"}).json()
        assert bad["ok"] is False
        r = c.post("/api/setup/api_key", json={"key": key})
        assert r.json()["ok"] and key not in r.text
        path = tmp_path / "home" / ".workforce" / "secrets.env"
        assert path.exists() and f"ANTHROPIC_API_KEY={key}" in path.read_text()
        if os.name != "nt":   # Windows has no Unix permission bits
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert os.environ["ANTHROPIC_API_KEY"] == key
        assert not org.local_only, "adding the key turns local-only off"
        s = c.get("/api/setup/status")
        assert key not in s.text and s.json()["has_api_key"] and s.json()["key_hint"] == "…WXYZ"
    os.environ.pop("ANTHROPIC_API_KEY", None)


def test_config_validation_and_save(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        got = c.get("/api/setup/config").json()
        assert got["exists"] is False and "tiers" in got["text"]   # starts from config.example.yaml
        bad = c.post("/api/setup/config", json={"text": "hiring:\n  worker_tiers: [nope]\n"}).json()
        assert bad["ok"] is False and "nope" in bad["error"]
        broken = c.post("/api/setup/config", json={"text": "tiers: [unclosed\n"}).json()
        assert broken["ok"] is False and "YAML" in broken["error"]
        ok = c.post("/api/setup/config", json={"text": "limits:\n  stuck_after_s: 240\n", "save": False}).json()
        assert ok["ok"] and not ok["saved"] and not (tmp_path / "config.yaml").exists()
        saved = c.post("/api/setup/config", json={"text": got["text"]}).json()
        assert saved["ok"] and saved["saved"] and (tmp_path / "config.yaml").read_text() == got["text"]


def test_machine_probes_report_unreachable(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        r = c.post("/api/setup/test_ollama", json={"url": "127.0.0.1:9"}).json()
        assert r["up"] is False and r["url"] == "http://127.0.0.1:9" and r["error"]
        r = c.post("/api/setup/test_comfyui", json={"url": "http://127.0.0.1:9"}).json()
        assert r["up"] is False


def test_secrets_load_without_overriding(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    from workforce.secrets import load_secrets_into_env, write_secret
    write_secret("WF_TEST_A", "from-file")
    write_secret("WF_TEST_B", "from-file")
    monkeypatch.setenv("WF_TEST_B", "from-env")
    monkeypatch.delenv("WF_TEST_A", raising=False)
    assert load_secrets_into_env() == ["WF_TEST_A"]
    assert os.environ["WF_TEST_A"] == "from-file" and os.environ["WF_TEST_B"] == "from-env"
    monkeypatch.delenv("WF_TEST_A")


def test_gpt_backup_switch_applies_and_survives_a_restart(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        assert c.get("/api/install/catalog").json()["gpt"]["backup"] is True
        assert c.post("/api/setup/gpt", json={"backup": False}, headers={"Origin": "https://evil.example"}).status_code == 403
        assert c.post("/api/setup/gpt", json={"backup": False}).json() == {"ok": True, "backup": False}
        assert c.app.state.org.cfg["codex"]["backup"] is False
    with _client(tmp_path, monkeypatch) as c:
        assert c.app.state.org.cfg["codex"]["backup"] is False
        assert c.get("/api/install/catalog").json()["gpt"]["backup"] is False
    (tmp_path / "codex.yaml").write_text("backup: [broken")
    with _client(tmp_path, monkeypatch) as c:
        assert c.app.state.org.cfg["codex"]["backup"] is True


def test_primary_survives_legacy_backup_update_and_restart(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        choice = {"primary": True, "backup": False}
        assert c.post("/api/setup/gpt", json=choice).json() == {"ok": True, **choice}
        assert c.post("/api/setup/gpt", json={"backup": True}).is_success
    with _client(tmp_path, monkeypatch) as c:
        assert c.get("/api/install/catalog").json()["gpt"]["primary"] is True
        assert c.post("/api/setup/gpt", json={"primary": False, "backup": True}).is_success
        assert not c.app.state.org.cfg["codex"]["primary"]
