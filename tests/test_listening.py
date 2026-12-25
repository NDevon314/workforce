"""The server keeps taking connections after Windows closes its listening socket (a device dropped while connecting)."""
import socket
import struct
import sys
import threading
import time

import httpx
import pytest
import uvicorn

from workforce import app as desktop

# Elsewhere Python leaves the listening socket open, and uvicorn may run uvloop, which has no way to drop it from outside.
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="only Windows closes the port")


async def hello(scope, receive, send):
    if scope["type"] == "http":
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"ok"})


@pytest.fixture
def running(monkeypatch):
    notes = []
    monkeypatch.setattr(desktop, "_note", notes.append)
    server = desktop.Server(uvicorn.Config(hello, host="127.0.0.1", port=0, log_level="critical", lifespan="off",
                                           timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    wait(lambda: server.started and server._where)
    yield server, server._where[0][1], notes
    server.should_exit = True
    thread.join(10)
    assert not thread.is_alive()


def wait(ready, seconds=10):
    end = time.time() + seconds
    while time.time() < end:
        if ready():
            return True
        time.sleep(0.05)
    return False


def answers(port):
    try:
        return httpx.get(f"http://127.0.0.1:{port}/", timeout=2).text == "ok"
    except httpx.HTTPError:
        return False


def lose_port(server):
    """What Python does after a failed accept: the socket is closed, the server isn't told."""
    loop = server.servers[0].get_loop()
    done = threading.Event()

    def close():
        for s in server.servers[0].sockets:
            loop._stop_serving(s._sock)
        done.set()
    loop.call_soon_threadsafe(close)
    assert done.wait(5)


@windows_only
def test_a_closed_port_opens_again_at_the_same_address(running):
    server, port, notes = running
    with httpx.Client() as page:                    # an open page keeps its connection to the port all along
        assert page.get(f"http://127.0.0.1:{port}/").text == "ok"
        for times in (1, 2):
            lose_port(server)
            assert wait(lambda: answers(port))
            assert len(notes) == times and str(port) in notes[-1]
            assert len(server.servers) == 1
        assert page.get(f"http://127.0.0.1:{port}/").text == "ok"


@windows_only
def test_a_taken_port_is_tried_again_until_its_free(running, monkeypatch):
    server, port, notes = running
    loop = server.servers[0].get_loop()
    real, refused = loop.create_server, []

    async def taken(*a, **k):
        refused.append(1)
        raise OSError("in use")
    monkeypatch.setattr(loop, "create_server", taken)
    lose_port(server)
    assert wait(lambda: len(refused) >= 2)
    assert len(notes) == 1                          # said once, not every second
    monkeypatch.setattr(loop, "create_server", real)
    assert wait(lambda: answers(port))
    assert len(notes) == 2


def test_stopping_doesnt_open_the_port_again(running):
    server, port, notes = running
    server.should_exit = True
    assert wait(lambda: not answers(port))
    time.sleep(1.2)
    assert not answers(port) and not notes


@windows_only
def test_devices_that_drop_while_connecting(running):
    """The real thing: connect and reset at once, while the server is busy, until Windows closes the port."""
    server, port, notes = running
    loop, end = server.servers[0].get_loop(), time.time() + 20

    def busy():
        if time.time() < end and not notes:
            time.sleep(0.02)
            loop.call_later(0.01, busy)

    def drop():
        while time.time() < end and not notes:
            with socket.socket() as c:
                c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh", 1, 0))
                c.settimeout(1)
                try:
                    c.connect(("127.0.0.1", port))
                except OSError:
                    pass
    loop.call_soon_threadsafe(busy)
    threads = [threading.Thread(target=drop) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if not notes:
        pytest.skip("Windows didn't close the port this time")
    assert wait(lambda: answers(port))
