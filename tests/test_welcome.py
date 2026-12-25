"""The welcome screen of a new owner: who sees it, and what starting and skipping do."""
from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import welcome
from workforce.server import create_app


def _client(tmp_path, monkeypatch):
    for k in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(k, str(tmp_path / "home"))
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    return TestClient(create_app(cfg))


def test_a_new_owner_names_the_business_and_says_what_they_want(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        assert c.get("/api/welcome").json() == {"show": True, "ais": [], "ready": True}
        assert c.post("/api/welcome/start", json={"name": "Kite Shop", "brief": "  "}).status_code == 400
        assert c.post("/api/welcome/start", json={"name": " ", "brief": "Sell kites."}).status_code == 400
        assert c.get("/api/welcome").json()["show"], "a mistake doesn't lose the screen"
        assert c.post("/api/welcome/start", json={"name": "Kite Shop", "brief": "Sell kites."}).json()["name"] == "Kite Shop"
        got = c.get("/api/state").json()
        assert [x["name"] for x in got["companies"]] == ["Kite Shop"], "the business that was there, not a second one"
        said = [d["text"] for d in got["directives"]]
        # On a slow computer the Chief of Staff has already briefed the CEO: that's a second one, in other words.
        assert said.count("Sell kites.") == 1
        assert not c.get("/api/welcome").json()["show"]
        assert c.post("/api/welcome/start", json={"name": "Again", "brief": "x"}).status_code == 409


def test_skipping_is_remembered(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        assert c.post("/api/welcome/skip").json()["ok"]
    with _client(tmp_path, monkeypatch) as c:
        assert not c.get("/api/welcome").json()["show"]


def test_someone_with_work_or_a_named_business_never_sees_it(tmp_path, monkeypatch):
    with _client(tmp_path, monkeypatch) as c:
        cid = c.get("/api/companies").json()["current"]
        c.post(f"/api/companies/{cid}/rename", json={"name": "Lamp Shop"})
        assert not c.get("/api/welcome").json()["show"]


def test_what_each_ai_still_needs(monkeypatch):
    here, claude, gpt = set(), [None], [False]
    monkeypatch.setattr(welcome.installer, "installed_path", lambda cfg, key: key if key in here else None)
    monkeypatch.setattr(welcome.claude_login, "route", lambda cfg: claude[0])
    monkeypatch.setattr(welcome.codex_login, "login_status", lambda cfg, fresh=False: {"loggedIn": gpt[0]})
    monkeypatch.setattr(welcome.claude_login, "login_status", lambda cfg, fresh=False: {"loggedIn": bool(claude[0])})

    def states(hosts=()):
        return [a["state"] for a in welcome._ais({}, list(hosts))]
    assert states() == ["install"] * 3
    here.update(("claude_code", "codex", "ollama"))
    assert states() == ["sign_in", "sign_in", "start"]
    claude[0], gpt[0] = "api", True
    assert states([{"kind": "ollama", "up": True, "models": ["gemma4:12b"]}]) == ["ready"] * 3
    assert states([{"kind": "ollama", "up": True, "models": []}, {"kind": "comfyui", "up": True}])[2] == "model"


def test_two_tabs_starting_at_once_start_one_business(tmp_path, monkeypatch):
    import asyncio

    import httpx

    from conftest import run

    async def go():
        cfg = make_cfg(tmp_path)
        cfg["config_path"] = str(tmp_path / "config.yaml")
        app = create_app(cfg)
        companies = app.state.companies
        await companies.start(load=False)
        monkeypatch.setitem(cfg, "mock_mode", False)      # the server looks at the AIs, which takes a moment

        async def slow():
            await asyncio.sleep(0.05)
        monkeypatch.setattr(companies.compute, "refresh", slow)
        monkeypatch.setattr(welcome, "_ais", lambda cfg, hosts: [{"key": "ollama", "state": "ready"}])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1") as c:
            got = await asyncio.gather(*(c.post("/api/welcome/start", json={"name": n, "brief": "Sell kites."}) for n in "AB"))
        monkeypatch.setitem(cfg, "mock_mode", True)
        assert sorted(r.status_code for r in got) == [200, 409]
        assert sum(d.text == "Sell kites." for o in companies.orgs.values() for d in o.directives.values()) == 1
        await companies.stop()
    run(go())
