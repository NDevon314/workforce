"""Installing agents, downloading models and adding agent types from the Settings page."""
import json
import os
import stat
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import installer as inst
from workforce.server import create_app


def _client(tmp_path, monkeypatch, mock=True, overrides=None):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    if overrides:
        from workforce.config import load_config
        cfg = load_config(str(tmp_path / "none.yaml"), mock=mock,
                          overrides={"workspace_root": str(tmp_path / "ws"), **overrides})
    else:
        cfg = make_cfg(tmp_path, mock=mock)
    cfg["auto_setup_agents"] = False          # as in make_cfg: nothing starts Ollama or sets up real agents,
    cfg["ollama"]["autostart"] = False        # ...which a config straight from load_config would
    cfg["comfyui"]["autostart"] = False
    cfg["gpu"]["watch_s"] = 0     # never poll a real ComfyUI queue or Ollama from tests
    cfg["gpu"]["host_check_s"] = 0
    cfg["config_path"] = str(tmp_path / "config.yaml")
    return TestClient(create_app(cfg))


def _wait_job(c, job_id, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        j = next(j for j in c.get("/api/install/jobs").json()["jobs"] if j["id"] == job_id)
        if j["status"] in ("done", "failed"):
            return j
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} didn't finish: {j}")


def test_catalog_lists_official_installers(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        cat = c.get("/api/install/catalog").json()
        keys = {i["key"] for i in cat["items"]}
        assert {"ollama", "claude_code", "codex", "openclaw", "hermes"} <= keys
        for i in cat["items"]:
            assert i["command"] and ("https://" in i["command"])
        assert any(m["model"] == "gemma4:12b" for m in cat["models"]["recommended"])
        assert {t["model"] for t in cat["models"]["tier_models"]} >= {"qwen2.5-coder:14b"}


def test_demo_install_and_model_download_simulate(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        j = c.post("/api/install/agent", json={"key": "openclaw"}).json()["job"]
        assert _wait_job(c, j["id"])["status"] == "done"
        m = c.post("/api/install/model", json={"model": "qwen2.5-coder:7b"}).json()["job"]
        done = _wait_job(c, m["id"])
        assert done["status"] == "done" and done["progress"] == 100
        assert c.post("/api/install/model", json={"model": "bad name; rm -rf"}).status_code == 400
        assert c.post("/api/install/agent", json={"key": "nope"}).status_code == 404


def test_other_websites_cannot_trigger_installs(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        r = c.post("/api/install/agent", json={"key": "openclaw"}, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403
        r = c.post("/api/setup/api_key", json={"key": "x" * 30}, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403
        ok = c.post("/api/install/redetect", headers={"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"})
        assert ok.status_code == 200


class _FakeOllama(BaseHTTPRequestHandler):
    models: list = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"models": [{"name": m} for m in self.models]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        lines = [{"status": "pulling manifest"}]
        lines += [{"status": "pulling abc", "total": 100, "completed": n} for n in (10, 60, 100)]
        lines += [{"status": "verifying sha256 digest"}, {"status": "success"}]
        for ln in lines:
            self.wfile.write((json.dumps(ln) + "\n").encode())
            self.wfile.flush()
        _FakeOllama.models.append(req["model"])


def test_model_download_through_ollama_api(tmp_path, monkeypatch):
    from workforce import local_models
    monkeypatch.setattr(local_models, "card_memory", lambda: 16 * local_models.GIB)   # a small Mac is offered no 12b
    monkeypatch.setattr(local_models, "cpu_only_mac", lambda: False)                          # and one with an Intel chip none at all
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOllama)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    _FakeOllama.models = []
    try:
        over = {"ollama": {"enabled": True, "url": url, "hosts": [{"name": "main", "url": url, "max_concurrent": 1}]},
                "comfyui": {"enabled": False}}
        with _client(tmp_path, monkeypatch, mock=False, overrides=over) as c:
            job = c.post("/api/install/model", json={"model": "gemma4:12b"}).json()["job"]
            done = _wait_job(c, job["id"])
            assert done["status"] == "done", done
            assert done["progress"] == 100 and "success" in done["log"]
            assert "gemma4:12b" in _FakeOllama.models
            org = c.app.state.org
            # The message is posted after the job finishes and the machines are re-checked, so give it a moment.
            for _ in range(100):
                if any("downloaded" in f.text for f in org.feed):
                    break
                time.sleep(0.05)
            assert any("downloaded" in f.text for f in org.feed), [f.text[:120] for f in org.feed]
            cat = c.get("/api/install/catalog").json()
            assert next(r for r in cat["models"]["recommended"] if r["model"] == "gemma4:12b")["present"]
    finally:
        srv.shutdown()


def _fake_program(folder, name):
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / name
    p.write_text("#!/bin/sh\necho ok\n")
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return p


@pytest.mark.skipif(os.name == "nt", reason="uses a shell script as the fake program")
def test_newly_installed_agent_becomes_hireable(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch, mock=False) as c:
        org = c.app.state.org
        org.cfg["detected_agents"]["openclaw"] = None
        if "openclaw" in org.cfg["hiring"]["worker_tiers"]:
            org.cfg["hiring"]["worker_tiers"].remove("openclaw")
        bindir = tmp_path / "bin"
        _fake_program(bindir, "openclaw")
        monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
        r = c.post("/api/install/redetect").json()
        assert "openclaw" in r["new"]
        assert "openclaw" in org.cfg["hiring"]["worker_tiers"]
        assert any("OpenClaw is installed" in f.text for f in org.feed)


@pytest.mark.skipif(os.name == "nt", reason="uses a shell script as the fake program")
def test_add_and_remove_custom_agent(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    _fake_program(bindir, "myagent")
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ["PATH"])
    with _client(tmp_path, monkeypatch, mock=False) as c:
        org = c.app.state.org
        bad = c.post("/api/install/custom_agent", json={"name": "hermes", "bin": "x", "args": "{prompt}"}).json()
        assert not bad["ok"] and "built-in" in bad["error"]
        bad = c.post("/api/install/custom_agent", json={"name": "myagent", "bin": "myagent", "args": "--go"}).json()
        assert not bad["ok"] and "{prompt}" in bad["error"]
        r = c.post("/api/install/custom_agent", json={
            "name": "myagent", "label": "My agent", "bin": "myagent", "args": "--task {prompt} --dir {workspace}",
            "use_for": "Testing", "install_unix": "echo installing myagent"}).json()
        assert r["ok"] and r["installed"], r
        assert org.cfg["tiers"]["myagent"]["provider"] == "cli_agent"
        assert org.cfg["cli_agents"]["myagent"]["args"] == ["--task", "{prompt}", "--dir", "{workspace}"]
        assert "myagent" in org.cfg["hiring"]["worker_tiers"]
        saved = (tmp_path / "custom_agents.yaml").read_text()
        assert "myagent" in saved and "install_unix" in saved
        cat = c.get("/api/install/catalog").json()
        item = next(i for i in cat["items"] if i["key"] == "myagent")
        assert item["custom"] and item["installed"]
        # It runs its own install command in the background when no window is wanted.
        job = c.post("/api/install/agent", json={"key": "myagent", "window": False}).json()["job"]
        done = _wait_job(c, job["id"])
        assert done["status"] == "done" and "installing myagent" in done["log"]
        # A worker can be hired on it.
        ceo = next(a for a in org.agents.values() if a.kind == "leader")
        hired = c.post("/api/hire", json={"kind": "worker", "tier": "myagent", "title": "Agent tester",
                                          "specialty": "testing", "parent_id": ceo.id})
        assert hired.status_code == 200, hired.text
        blocked = c.delete("/api/install/custom_agent/myagent").json()
        assert not blocked["ok"] and "staff use this tier" in blocked["error"]
        w = next(a for a in org.agents.values() if a.alive and a.tier == "myagent")
        assert c.post(f"/api/agents/{w.id}/fire", json={"reason": "test over"}).status_code == 200
        assert c.delete("/api/install/custom_agent/myagent").json()["ok"]
        assert "myagent" not in org.cfg["tiers"] and "myagent" not in (tmp_path / "custom_agents.yaml").read_text()


def test_custom_agents_load_with_the_config(tmp_path):
    from workforce.config import load_config
    inst.write_custom_agents(tmp_path / "custom_agents.yaml", {
        "helper": inst.normalize_agent("helper", {"bin": sys.executable, "args": "-c print(1) {prompt}"}, set())})
    (tmp_path / "config.yaml").write_text("{}\n")
    cfg = load_config(str(tmp_path / "config.yaml"))
    assert cfg["tiers"]["helper"]["agent"] == "helper" and cfg["detected_agents"]["helper"]
    demo = load_config(str(tmp_path / "config.yaml"), mock=True)
    assert demo["tiers"]["helper"]["provider"] == "mock" and demo["tiers"]["helper"]["real_provider"] == "cli_agent"


NO_GPU = {"ollama": {"enabled": False}, "comfyui": {"enabled": False}}


def _codex(monkeypatch, status, limited=0.0):
    """Pretend Codex is installed and answers `status`; returns the `fresh` flag of each sign-in check."""
    from workforce.providers import codex_login
    asked = []
    monkeypatch.setattr(codex_login, "codex_path", lambda cfg: "/opt/my tools/codex")
    monkeypatch.setattr(codex_login, "login_status", lambda cfg, fresh=False: asked.append(fresh) or dict(status))
    monkeypatch.setattr(codex_login, "limited_until", lambda: limited)
    return asked


def test_codex_card_shows_sign_in_and_limit(tmp_path, monkeypatch):
    status = {"loggedIn": False, "reason": "Codex is not signed in"}
    asked = _codex(monkeypatch, status, limited=1234.0)
    opened = []
    monkeypatch.setattr(inst, "open_terminal", lambda command, title: opened.append(command) or True)
    with _client(tmp_path, monkeypatch, mock=False, overrides=NO_GPU) as c:
        cat = c.get("/api/install/catalog").json()
        item = next(i for i in cat["items"] if i["key"] == "codex")
        assert item["installed"] and item["setup"] == "codex login" and "https://chatgpt.com/codex/install" in item["command"]
        assert cat["gpt"] == {"installed": True, "enabled": True, "primary": False, "backup": True, "signed_in": False,
                              "reason": "Codex is not signed in", "limited_until": 1234.0}
        # Sign in runs Codex's own login, and the page then looks again instead of using the cached answer.
        assert c.post("/api/install/setup", json={"key": "codex"}).json()["opened"]
        assert opened == [("& " if os.name == "nt" else "") + "'/opt/my tools/codex' login"]
        status.update(loggedIn=True, reason="")
        assert c.get("/api/install/catalog").json()["gpt"]["signed_in"]
        c.get("/api/install/catalog")
        # (the limits meter may ask too, in the background: only the one fresh look counts)
        assert asked[0] is False and asked.count(True) == 1 and asked[-1] is False


def test_codex_not_installed_is_never_asked(tmp_path, monkeypatch):
    asked = _codex(monkeypatch, {"loggedIn": True})
    from workforce.providers import codex_login
    monkeypatch.setattr(codex_login, "codex_path", lambda cfg: None)
    with _client(tmp_path, monkeypatch, mock=False, overrides=NO_GPU) as c:
        gpt = c.get("/api/install/catalog").json()["gpt"]
        assert not gpt["installed"] and not gpt["signed_in"] and not asked


@pytest.mark.skipif(os.name != "nt", reason="Windows only")
def test_install_window_runs_the_command_in_its_own_powershell(monkeypatch):
    """A window that stays open loads PSReadLine, which breaks Codex's installer ("OSArchitecture cannot be found")."""
    import base64
    started = []
    monkeypatch.setattr(inst.subprocess, "Popen", lambda argv, **kw: started.append(argv))
    assert inst.open_terminal("irm https://example.com/i.ps1 | iex", "Installing X")
    script = started[0][-1]
    assert "example.com" not in script and "-NoExit" in started[0]
    inner = script.split("powershell ", 1)[1].split(";")[0]
    assert "-NoExit" not in inner
    assert base64.b64decode(inner.split("-EncodedCommand ")[1]).decode("utf-16-le") == "irm https://example.com/i.ps1 | iex"
