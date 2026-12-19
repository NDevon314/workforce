"""Several businesses in one Workforce: separate staff and files, shared GPUs and Claude budget, archive/restore."""
import time

from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce.server import create_app


def _app(tmp_path, monkeypatch, **kw):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path, **kw)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    return cfg, TestClient(create_app(cfg))


def _wait(cond, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_first_business_is_the_existing_workspace(tmp_path, monkeypatch):
    cfg, client = _app(tmp_path, monkeypatch)
    with client as c:
        r = c.get("/api/companies").json()
        assert len(r["companies"]) == 1 and r["current"] == r["companies"][0]["id"]
        first = r["companies"][0]
        assert first["workspace_path"] == str((tmp_path / "ws").resolve())
        snap = c.get("/api/state").json()
        assert snap["company"]["id"] == first["id"] and snap["companies"][0]["staff"] >= 1


def test_businesses_are_separate(tmp_path, monkeypatch):
    cfg, client = _app(tmp_path, monkeypatch)
    with client as c:
        first = c.get("/api/companies").json()["current"]
        bike = c.post("/api/companies", json={"name": "Bike Shop", "brief": "Plan a landing page"}).json()
        assert bike["id"] == "bike-shop" and bike["staff"] >= 2   # its own CEO and Chief of Staff
        assert c.post("/api/companies", json={"name": "bike shop"}).status_code == 400, "names are unique"
        h = {"X-Company": "bike-shop"}
        companies = c.app.state.companies
        o1, o2 = companies.orgs[first], companies.orgs["bike-shop"]
        assert o1.root != o2.root and o2.root.name == "demo-bike-shop"
        assert o1.compute is o2.compute and o1.ledger is o2.ledger, "GPUs and the Claude budget are shared"
        assert set(o1.agents).isdisjoint(o2.agents)
        assert o2.company_name == "Bike Shop"
        # The first directive went to the new business only.
        assert any(d.text == "Plan a landing page" for d in o2.directives.values())
        assert not any(d.text == "Plan a landing page" for d in o1.directives.values())
        # Each request goes to the business it names.
        c.post("/api/directives", json={"text": "Only for the bike shop"}, headers=h)
        assert any(d.text == "Only for the bike shop" for d in o2.directives.values())
        assert not any(d.text == "Only for the bike shop" for d in o1.directives.values())
        # Files too, including links that carry ?company=.
        c.post("/api/files/upload?dir=.&name=bike.txt", content=b"bikes", headers=h)
        assert (o2.root / "bike.txt").exists() and not (o1.root / "bike.txt").exists()
        assert c.get("/api/file/download?path=bike.txt&company=bike-shop").content == b"bikes"
        assert c.get("/api/file/download?path=bike.txt").status_code == 404
        # The WebSocket snapshot is for the business asked for.
        with c.websocket_connect("/ws?company=bike-shop") as ws:
            msg = ws.receive_json()
            assert msg["type"] == "snapshot" and msg["data"]["company"]["name"] == "Bike Shop"
            ids = {a["id"] for a in msg["data"]["agents"]}   # the demo CEO may hire more right after the snapshot
            assert ids and ids <= set(o2.agents) and ids.isdisjoint(o1.agents)
        # The CEO's prompt names its business.
        from workforce.prompts import leader_system
        ceo = next(a for a in o2.agents.values() if a.title == "CEO")
        assert '"Bike Shop"' in leader_system(o2, ceo)


def test_claude_budget_covers_every_business(tmp_path, monkeypatch):
    cfg, client = _app(tmp_path, monkeypatch)
    with client as c:
        c.post("/api/companies", json={"name": "Second"})
        companies = c.app.state.companies
        o1, o2 = companies.active_orgs()
        c.post("/api/settings", json={"claude_daily_token_budget": 1000})
        a = next(iter(o2.agents.values()))
        o2.add_usage(a, 600, 500, paid=True)   # spent in the second business
        assert o1.claude_usage["tokens"] == 1100
        assert o1.local_only and o2.local_only, "reaching the budget switches every business to local"


def test_archive_restore_and_restart(tmp_path, monkeypatch):
    cfg, client = _app(tmp_path, monkeypatch)
    with client as c:
        first = c.get("/api/companies").json()["current"]
        assert c.post(f"/api/companies/{first}/archive").status_code == 400, "can't archive the only one"
        c.post("/api/companies", json={"name": "Side Project"})
        companies = c.app.state.companies
        side = companies.orgs["side-project"]
        side_root = side.root
        assert c.post("/api/companies/side-project/rename", json={"name": "Side Hustle"}).json()["name"] == "Side Hustle"
        r = c.post("/api/companies/side-project/archive").json()
        assert r["archived"] and "side-project" not in companies.orgs
        assert side not in companies.ledger.orgs
        assert side.runtimes and all(rt.stopped for rt in side.runtimes.values()), "its staff stop working"
        assert side_root.exists() and (side_root / ".workforce" / "state.json").exists(), "files and state are kept"
        # A page still pointing at the archived business gets a clear answer, not another company's data.
        stale = c.get("/api/state", headers={"X-Company": "side-project"})
        assert stale.status_code == 409 and stale.json()["code"] == "unknown_company"
        assert c.get("/api/companies", headers={"X-Company": "side-project"}).status_code == 200
        restored = c.post("/api/companies/side-project/restore").json()
        assert not restored["archived"] and restored["name"] == "Side Hustle"
        assert set(companies.orgs["side-project"].agents) == set(side.agents), "staff come back from saved state"
    # After a restart, both businesses come back.
    with TestClient(create_app(cfg)) as c2:
        names = {x["name"] for x in c2.get("/api/companies").json()["companies"]}
        assert names == {"Demo company", "Side Hustle"}


def test_fresh_start_only_resets_the_first_business(tmp_path, monkeypatch):
    cfg, client = _app(tmp_path, monkeypatch)
    with client as c:
        c.post("/api/companies", json={"name": "Keep Me", "brief": "Remember this directive"})
    cfg["fresh"] = True
    with TestClient(create_app(cfg)) as c2:
        keep = c2.app.state.companies.orgs["keep-me"]
        assert any(d.text == "Remember this directive" for d in keep.directives.values())


def test_quit_saves_and_stops(tmp_path):
    from fastapi.testclient import TestClient
    from conftest import make_cfg
    from workforce.server import create_app
    import time
    app = create_app(make_cfg(tmp_path))
    with TestClient(app) as c:
        assert c.post("/api/quit").json()["ok"] is False          # no way to stop: says so, does nothing
        stopped = []
        app.state.request_exit = lambda: stopped.append(1)
        assert c.post("/api/quit", headers={"Origin": "https://evil.example"}).status_code == 403
        assert c.post("/api/quit").json()["ok"]
        time.sleep(0.8)
        assert stopped == [1]
        assert (tmp_path / "ws" / ".workforce" / "state.json").exists() or any((tmp_path / "ws").rglob("state.json"))


def test_unknown_business_socket_says_so(tmp_path, monkeypatch):
    """A page remembering a business that's gone gets close code 4404 (after accept, so browsers see it) and falls back."""
    import pytest
    from starlette.websockets import WebSocketDisconnect
    cfg, client = _app(tmp_path, monkeypatch)
    with client as c:
        with pytest.raises(WebSocketDisconnect) as e:
            with c.websocket_connect("/ws?company=gone-for-good") as ws:
                ws.receive_json()
        assert e.value.code == 4404


def test_dashboard_files_are_revalidated_so_updates_show(tmp_path, monkeypatch):
    _, c = _app(tmp_path, monkeypatch)
    with c:
        for path in ("/", "/static/app.js", "/static/style.css"):
            r = c.get(path)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-cache", path


def test_workforce_reopens_on_the_business_open_last(tmp_path, monkeypatch):
    cfg, client = _app(tmp_path, monkeypatch)
    with client as c:
        r = c.get("/api/companies").json()
        assert r["last_open"] == ""
        first = r["current"]
        second = c.post("/api/companies", json={"name": "Second shop"}).json()["id"]
        assert c.post(f"/api/companies/{second}/opened").status_code == 200
        assert c.post("/api/companies/nope/opened").status_code == 400
        assert c.get("/api/companies").json()["current"] == first, "a request that names no business still means the first one"

    with TestClient(create_app(cfg)) as c:          # closed and opened again
        assert c.get("/api/companies").json()["last_open"] == second
        c.post(f"/api/companies/{second}/archive")
        assert c.get("/api/companies").json()["last_open"] == "", "an archived business isn't opened"
