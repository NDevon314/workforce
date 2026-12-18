"""Phone and remote access: this PC needs no sign-in, every other device does."""
import json
import os
import stat

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from conftest import make_cfg

from workforce import auth
from workforce.remote import bind_plan, phone_urls
from workforce.server import create_app

PHONE = ("192.168.1.20", 50000)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    auth.STORE.__init__()          # forget anything cached from other tests
    return tmp_path / "home"


def _app(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    return create_app(cfg)


def test_this_pc_needs_no_sign_in(tmp_path, home):
    with TestClient(_app(tmp_path)) as pc:
        assert pc.get("/api/state").status_code == 200
        assert pc.get("/").status_code == 200
        with pc.websocket_connect("/ws") as ws:
            assert json.loads(ws.receive_text())["type"] == "snapshot"
        s = pc.get("/api/auth/status").json()
        assert s["local"] and s["allowed"] and not s["has_password"]


def test_other_devices_must_sign_in(tmp_path, home):
    app = _app(tmp_path)
    with TestClient(app) as pc:
        phone = TestClient(app, client=PHONE)
        r = phone.get("/api/state")
        assert r.status_code == 401 and "password" in r.json()["detail"].lower()   # no password set yet
        page = phone.get("/", follow_redirects=False)
        assert page.status_code == 303 and page.headers["location"].startswith("/login")
        assert phone.get("/setup", follow_redirects=False).status_code == 303
        assert phone.get("/api/setup/status").status_code == 401
        assert phone.post("/api/files/mkdir", json={"dir": ".", "name": "x"}).status_code == 401
        with pytest.raises(WebSocketDisconnect):
            with phone.websocket_connect("/ws") as ws:
                ws.receive_text()
        assert phone.get("/login").status_code == 200
        assert phone.get("/static/style.css").status_code == 200
        assert phone.get("/manifest.webmanifest").status_code == 200
        # A request reaching this PC through a proxy (like `tailscale serve`) counts as remote.
        proxied = pc.get("/api/state", headers={"X-Forwarded-For": "100.101.102.103"})
        assert proxied.status_code == 401
        # So does a request whose Host isn't this computer (e.g. DNS rebinding from a web page).
        assert pc.get("/api/state", headers={"Host": "evil.example"}).status_code == 401


def test_sign_in_flow_and_rate_limit(tmp_path, home):
    app = _app(tmp_path)
    with TestClient(app) as pc:
        assert pc.post("/api/auth/password", json={"password": "short"}).status_code == 400
        assert pc.post("/api/auth/password", json={"password": "correct horse"}).json()["ok"]
        f = home / ".workforce" / "auth.json"
        raw = f.read_text(encoding="utf-8")
        assert "correct horse" not in raw and json.loads(raw)["password"]["iterations"] >= 200_000
        if os.name != "nt":
            assert stat.S_IMODE(f.stat().st_mode) == 0o600

        phone = TestClient(app, client=PHONE)
        for _ in range(auth.FAIL_LIMIT):
            assert phone.post("/api/auth/login", json={"password": "wrong"}).status_code == 401
        assert phone.post("/api/auth/login", json={"password": "correct horse"}).status_code == 429
        auth.STORE.fails.clear()

        r = phone.post("/api/auth/login", json={"password": "correct horse"})
        assert r.status_code == 200
        cookie = r.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=lax" in cookie and "max-age" in cookie
        assert phone.get("/api/state").status_code == 200
        assert phone.get("/").status_code == 200
        with phone.websocket_connect("/ws") as ws:
            assert json.loads(ws.receive_text())["type"] == "snapshot"
        token = phone.cookies.get(auth.COOKIE)
        assert token and token not in f.read_text(encoding="utf-8"), "only a hash of the session is stored"

        # Changing the password from the phone needs the current one, and keeps the phone signed in.
        assert phone.post("/api/auth/password", json={"password": "new password 1", "current": "nope"}).status_code == 401
        assert phone.post("/api/auth/password", json={"password": "new password 1", "current": "correct horse"}).json()["ok"]
        assert phone.get("/api/state").status_code == 200

        # Sign out everywhere.
        assert pc.post("/api/auth/revoke_all").json()["signed_out"] >= 1
        assert phone.get("/api/state").status_code == 401

        # Sign out just this device.
        phone2 = TestClient(app, client=("192.168.1.21", 50001))
        phone2.post("/api/auth/login", json={"password": "new password 1"})
        assert phone2.get("/api/state").status_code == 200
        phone2.post("/api/auth/logout")
        assert phone2.get("/api/state").status_code == 401


def test_other_websites_cannot_sign_in(tmp_path, home):
    with TestClient(_app(tmp_path)) as pc:
        r = pc.post("/api/auth/password", json={"password": "correct horse"}, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403


def test_remote_switch_saved_and_loaded(tmp_path, home):
    from workforce.config import load_config
    with TestClient(_app(tmp_path)) as pc:
        off = pc.post("/api/remote/access", json={"on": True}).json()
        assert not off["ok"] and "password" in off["error"].lower()
        pc.post("/api/auth/password", json={"password": "correct horse"})
        on = pc.post("/api/remote/access", json={"on": True}).json()
        assert on["ok"] and on["restart_needed"]
        st = pc.get("/api/remote/status").json()
        assert st["configured"] and not st["listening"] and st["restart_needed"] and st["has_password"]
    cfg = load_config(str(tmp_path / "none.yaml"))
    assert cfg["server"]["remote_access"] is True
    auth.STORE.set_remote(False)
    assert load_config(str(tmp_path / "none.yaml"))["server"]["remote_access"] is False


def test_bind_plan():
    cfg = {"server": {"host": "127.0.0.1", "port": 8765, "remote_access": False}}
    assert bind_plan(cfg) == {"remote": False, "host": "127.0.0.1", "port": 8765}
    assert bind_plan(cfg, app_mode=True)["port"] is None              # the desktop window picks a free port
    assert bind_plan(cfg, cli_remote=True, app_mode=True) == {"remote": True, "host": "0.0.0.0", "port": 8765}
    cfg["server"]["remote_access"] = True
    assert bind_plan(cfg, app_mode=True)["host"] == "0.0.0.0"
    assert bind_plan(cfg, cli_host="127.0.0.1", cli_port=9000)["port"] == 9000


def test_phone_urls():
    urls = phone_urls(8765, ["192.168.1.50", "100.80.1.2"], {"running": True, "dns_name": "my-pc.tail1234.ts.net", "ip": "100.80.1.2"})
    got = [u["url"] for u in urls]
    assert got == ["http://192.168.1.50:8765", "http://my-pc.tail1234.ts.net:8765", "http://100.80.1.2:8765"]
    assert [u["url"] for u in phone_urls(8765, ["192.168.1.50"], {"installed": False})] == ["http://192.168.1.50:8765"]


def test_local_detection():
    base = {"type": "http", "headers": [(b"host", b"127.0.0.1:8765")]}
    assert auth.is_local({**base, "client": ("127.0.0.1", 1)})
    assert auth.is_local({**base, "client": ("::1", 1), "headers": [(b"host", b"[::1]:8765")]})
    assert not auth.is_local({**base, "client": ("192.168.1.5", 1)})
    assert not auth.is_local({**base, "client": ("127.0.0.1", 1), "headers": [(b"host", b"127.0.0.1"), (b"x-forwarded-for", b"1.2.3.4")]})
    assert auth.client_ip({**base, "client": ("192.168.1.5", 1), "headers": [(b"x-forwarded-for", b"9.9.9.9")]}) == "192.168.1.5"
    assert auth.safe_next("//evil.example") == "/" and auth.safe_next("/setup") == "/setup"


def test_phone_can_run_several_businesses(tmp_path, home):
    """Sign-in comes first, then the business switcher works from a phone just like on the PC."""
    app = _app(tmp_path)
    with TestClient(app) as pc:
        assert pc.post("/api/auth/password", json={"password": "correct horse"}).json()["ok"]
        phone = TestClient(app, client=PHONE)
        # Not signed in: even naming a business gets the sign-in answer, never business data.
        assert phone.get("/api/state?company=nope").status_code == 401
        assert phone.get("/api/companies").status_code == 401
        assert phone.post("/api/auth/login", json={"password": "correct horse"}).status_code == 200

        made = phone.post("/api/companies", json={"name": "Phone Shop"})
        assert made.status_code == 200, made.text
        cid = made.json()["id"]
        state = phone.get("/api/state", headers={"X-Company": cid}).json()
        assert state["company"]["id"] == cid
        with phone.websocket_connect(f"/ws?company={cid}") as ws:
            snap = json.loads(ws.receive_text())
            assert snap["type"] == "snapshot" and snap["data"]["company"]["id"] == cid
        assert phone.get("/api/state", headers={"X-Company": "gone"}).status_code == 409
