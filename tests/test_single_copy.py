"""Starting Workforce while it's already open on the same workspaces folder opens the running one instead."""
import http.server
import json
import os
import socket
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import __main__ as cli
from workforce import keepawake, running
from workforce.server import create_app


@pytest.fixture
def marker(tmp_path):
    return tmp_path / "running.json"


@pytest.fixture
def opened(monkeypatch):
    urls = []
    monkeypatch.setattr(running.webbrowser, "open", urls.append)
    return urls


@pytest.fixture
def held(marker):
    """Another Workforce has the folder (the system refuses a second lock even within one process)."""
    fd = running._lock(marker.with_name("running.lock"))
    assert fd >= 0
    box = [fd]
    yield lambda: running.release(box.pop())
    if box:
        running.release(box.pop())


@pytest.fixture
def web():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s.server_address[1]
    s.shutdown()
    s.server_close()


def _write(marker, port, pid=None):
    marker.write_text(json.dumps({"pid": pid or os.getpid(), "port": port, "started": 1}), encoding="utf-8")


def _start(monkeypatch, tmp_path, *flags):
    """Run `python -m workforce` up to where it would load the businesses."""
    class Loaded(Exception):
        pass

    def load(cfg):
        raise Loaded
    monkeypatch.setattr(cli, "create_app", load)
    monkeypatch.setattr(cli, "load_secrets_into_env", lambda: None)
    monkeypatch.setattr(keepawake, "start", lambda cfg: "")
    monkeypatch.setattr(sys, "argv", ["workforce", "--config", str(tmp_path / "none.yaml"),
                                      "--workspace", str(tmp_path / "ws"), *flags])
    try:
        cli.main()
    except Loaded:
        return "loaded"
    except SystemExit as e:
        return e.code


@pytest.mark.parametrize("flags", [(), ("--app",)])
def test_a_second_start_opens_the_running_one(tmp_path, marker, held, web, opened, monkeypatch, capsys, flags):
    _write(marker, web)
    assert _start(monkeypatch, tmp_path, *flags) == 0
    assert opened == [f"http://127.0.0.1:{web}"]
    assert "already open" in capsys.readouterr().out


def test_demos_and_other_folders_start_anyway(tmp_path, marker, held, web, opened, monkeypatch):
    _write(marker, web)
    assert _start(monkeypatch, tmp_path, "--mock") == "loaded"
    running.release(running.only_copy(tmp_path / "other" / "running.json"))
    assert not opened


def test_one_that_is_frozen_is_said_to_be(marker, held, opened, monkeypatch):
    real_get = running.httpx.get
    monkeypatch.setattr(running.httpx, "get", lambda url, **k: real_get(url, **{**k, "timeout": 0.2}))
    with socket.create_server(("127.0.0.1", 0)) as s:   # accepts, never replies
        _write(marker, s.getsockname()[1])
        with pytest.raises(SystemExit) as e:
            running.only_copy(marker, wait_s=30, silent_s=0.5)
    assert "still running but not responding" in e.value.code and not opened


def test_one_that_never_finishes_closing_doesnt_hang_the_check(marker, held, opened):
    with pytest.raises(SystemExit) as e:
        running.only_copy(marker, wait_s=0.6)
    assert e.value.code and not opened


def test_a_marker_left_by_a_crash_never_blocks(marker, web, opened):
    _write(marker, web, pid=os.getpid())   # even if its process id is in use and its port answers
    marker.with_name("running.lock").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    running.release(running.only_copy(marker))
    assert not opened


def test_a_crashed_ones_marker_isnt_taken_for_the_copy_now_starting(marker, held, web, opened):
    _write(marker, web, pid=-5)
    with pytest.raises(SystemExit) as e:
        running.only_copy(marker, wait_s=0.6)
    assert e.value.code and not opened


def test_a_folder_that_cant_be_locked_stops_nothing(marker):
    marker.with_name("running.lock").mkdir()
    assert running.only_copy(marker) == -1
    running.release(-1)


def test_a_quick_restart_waits_until_the_old_one_has_saved(tmp_path, marker, opened, monkeypatch):
    app = create_app(make_cfg(tmp_path))
    app.state.only_copy = running.only_copy(marker)
    stop, saved, started = app.state.companies.stop, threading.Event(), []

    def second():
        fd = running.only_copy(marker)
        started.append(saved.is_set())
        running.release(fd)
    t = threading.Thread(target=second)

    async def slow_stop():
        t.start()
        await running.asyncio.sleep(0.8)
        assert not started
        await stop()
        saved.set()
    monkeypatch.setattr(app.state.companies, "stop", slow_stop)
    with TestClient(app):
        pass
    t.join(10)
    assert started == [True] and not opened


def test_a_refused_write_is_tried_again(tmp_path, marker, monkeypatch):
    from test_running_marker import _app, _until
    real, calls = os.replace, []

    def replace(a, b):
        if str(b) == str(marker):
            calls.append(time.time())
            if len(calls) == 1:
                raise PermissionError("in use")
        return real(a, b)
    monkeypatch.setattr(running.os, "replace", replace)
    with TestClient(_app(tmp_path, 8765)):
        assert _until(marker.exists)
    assert len(calls) == 2 and calls[1] - calls[0] > 0.8
