"""running.json: there while the real app runs, gone after a deliberate close, left by a crash."""
import json
import os
import socket
import time
from types import SimpleNamespace

import pytest
import uvicorn
from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import running
from workforce.app import free_port
from workforce.server import create_app


def _app(tmp_path, port, real=True):
    cfg = make_cfg(tmp_path)
    cfg["server"]["bound_port"] = port
    app = create_app(cfg)
    app.state.mark_running = real
    app.state.server = SimpleNamespace(started=True, should_exit=False)
    return app


def _until(cond, t=5.0):
    end = time.time() + t
    while time.time() < end and not cond():
        time.sleep(0.02)
    return cond()


@pytest.fixture
def marker(tmp_path):
    return tmp_path / "running.json"


@pytest.fixture
def first(marker):
    """Another Workforce, still running: its port answers and the marker is its own."""
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
        marker.write_text(json.dumps({"pid": -1, "port": port, "started": 1}), encoding="utf-8")
        yield SimpleNamespace(port=port, socket=s, marker=marker.read_text(encoding="utf-8"))


def test_there_while_it_runs_and_gone_after_closing(tmp_path, marker, monkeypatch):
    app = _app(tmp_path, 8765)
    stop, there = app.state.companies.stop, []

    async def slow_stop():
        there.append(marker.exists())
        await stop()
    monkeypatch.setattr(app.state.companies, "stop", slow_stop)
    with TestClient(app):
        assert _until(marker.exists)
        d = json.loads(marker.read_text(encoding="utf-8"))
        assert d["pid"] == os.getpid() and d["port"] == 8765 and abs(time.time() - d["started"]) < 30
    assert there == [False] and not marker.exists(), "removed before the businesses are stopped"


def test_gone_as_soon_as_the_server_is_told_to_stop(tmp_path, marker):
    app = _app(tmp_path, 8765)
    with TestClient(app):
        assert _until(marker.exists)
        app.state.server.should_exit = True
        assert _until(lambda: not marker.exists())


def test_demo_mode_and_tests_leave_none(tmp_path, marker):
    with TestClient(_app(tmp_path, 8765, real=False)):
        time.sleep(0.3)
        assert not marker.exists()


def test_a_second_one_that_cant_get_the_port_leaves_the_firsts(tmp_path, marker, first):
    app = _app(tmp_path, first.port)
    app.state.server = server = uvicorn.Server(uvicorn.Config(app, port=first.port, log_level="critical"))
    with pytest.raises(SystemExit):
        server.run()
    assert marker.read_text(encoding="utf-8") == first.marker


def test_a_second_one_on_another_port_leaves_the_firsts(tmp_path, marker, first):
    with TestClient(_app(tmp_path, free_port())):
        time.sleep(0.5)
        assert marker.read_text(encoding="utf-8") == first.marker
    assert marker.read_text(encoding="utf-8") == first.marker


@pytest.mark.parametrize("same_port", [True, False])
def test_one_left_by_a_crash_is_taken_over(tmp_path, marker, first, same_port):
    first.socket.close()
    with TestClient(_app(tmp_path, first.port if same_port else free_port())):
        assert _until(lambda: running._read(marker).get("pid") == os.getpid())
    assert not marker.exists()


def test_a_broken_marker_is_replaced(tmp_path, marker):
    for junk in ("", "[]", '{"port": "x"}', '{"port": 99999999}'):
        marker.write_text(junk, encoding="utf-8")
        with TestClient(_app(tmp_path, 8765)):
            assert _until(lambda: running._read(marker).get("pid") == os.getpid()), junk
        assert not marker.exists()


def test_a_marker_that_cant_be_written_or_removed_stops_nothing(tmp_path, marker, monkeypatch):
    marker.mkdir()
    with TestClient(_app(tmp_path, 8765)) as c:
        time.sleep(0.3)
        assert c.get("/api/companies").status_code == 200
    marker.rmdir()

    def refuse(*a, **k):
        raise PermissionError("in use")
    monkeypatch.setattr(type(marker), "unlink", refuse)
    with TestClient(_app(tmp_path, 8765)):
        assert _until(marker.exists)
    assert marker.exists()

def test_recovery_notice_survives_clean_restarts_until_dismissed(tmp_path):
    with TestClient(_app(tmp_path, 8765)) as c:
        assert not c.get("/api/state").json()["recovery_ms"]
    with TestClient(_app(tmp_path, 8765)) as c:
        assert not c.get("/api/state").json()["recovery_ms"]
    running.mark(tmp_path, True)  # previous process never reached shutdown
    with TestClient(_app(tmp_path, 8765)) as c:
        stamp = c.get("/api/state").json()["recovery_ms"]
        assert stamp > 0
    with TestClient(_app(tmp_path, 8765)) as c:
        assert c.get("/api/state").json()["recovery_ms"] == stamp
        assert c.post(f"/api/recovery/{stamp-1}/dismiss").json()["recovery_ms"] == stamp
        assert not c.post(f"/api/recovery/{stamp}/dismiss").json()["recovery_ms"]
        assert json.loads((tmp_path / running.RECORD).read_text())["open"] is True
    with TestClient(_app(tmp_path, 8765)) as c:
        assert not c.get("/api/state").json()["recovery_ms"]
    running.mark(tmp_path, True)
    with TestClient(_app(tmp_path, 8765)) as c:
        assert c.get("/api/state").json()["recovery_ms"] > stamp
