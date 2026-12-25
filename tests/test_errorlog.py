import asyncio
import json
import logging
import os
import sys
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for
from workforce import compute, errorlog, problem_report
from workforce.server import create_app

REAL_LOG = errorlog.log_path()      # read at import time, before the test gets its own home folder


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(sys, "excepthook", lambda *a: None)
    monkeypatch.setattr(threading, "excepthook", lambda a: None)
    errorlog.reset()
    yield
    errorlog.reset()


def read() -> str:
    p = errorlog.log_path()
    return p.read_text(encoding="utf-8") if p.exists() else ""


def boom(exc):
    try:
        raise exc
    except Exception as e:
        return e


def test_note_writes_the_error_and_tests_stay_out_of_the_real_log():
    errorlog.start({})
    assert errorlog.log_path() != REAL_LOG
    errorlog.note("a place", boom(ValueError("something odd")))
    assert "a place: Traceback" in read() and "ValueError: something odd" in read()


def test_demo_mode_writes_no_file():
    errorlog.start({"mock_mode": True})
    errorlog.note("a place", boom(ValueError("x")))
    assert not errorlog.log_path().exists() and errorlog.entries()[0]["type"] == "ValueError"


def test_repeats_are_counted_and_written_at_intervals(monkeypatch):
    errorlog.start({})
    clock = [1000.0]
    monkeypatch.setattr(errorlog.time, "time", lambda: clock[0])
    for i in range(50):
        errorlog.note("loop", boom(ValueError(f"number {i}")))
    assert read().count("Traceback") == 1 and errorlog.entries()[0]["count"] == 50
    clock[0] += errorlog.REPEAT_S
    errorlog.note("loop", boom(ValueError("again")))
    assert "happened 49 more times" in read()     # the count, then this one is counted for the next interval
    errorlog.stop()
    assert "happened 1 more times" in read() and read().count("Traceback") == 1


def test_file_rotates(monkeypatch):
    monkeypatch.setattr(errorlog, "MAX_BYTES", 2000)
    errorlog.start({})
    for i in range(40):
        errorlog.warn("place", "x" * 300, key=str(i))
    files = sorted(p.name for p in errorlog.log_path().parent.iterdir())
    assert files == ["errors.log", "errors.log.1", "errors.log.2", "errors.log.3"]


def test_keys_never_reach_the_file():
    errorlog.start({})
    key = "sk-ant-" + "a1" * 20
    errorlog.note("a place", boom(ValueError(f"refused {key}")))
    assert key not in read() and "[REDACTED]" in read()


def test_never_raises_when_the_log_cannot_be_written(capsys):
    errorlog.log_path().parent.parent.mkdir(parents=True, exist_ok=True)
    errorlog.log_path().parent.write_text("a file where the folder should be")
    errorlog.start({})

    class Unprintable(Exception):
        def __str__(self):
            raise RuntimeError("no")

    errorlog.note("a place", boom(ValueError("x")))
    errorlog.note("a place", boom(Unprintable()))
    errorlog.note("a place", None)
    errorlog.warn("a place", "text")
    errorlog.stop()
    assert "Logging error" not in capsys.readouterr().err


def test_uncaught_errors_in_threads_and_the_main_thread():
    errorlog.start({})
    t = threading.Thread(target=lambda: 1 / 0)
    t.start()
    t.join()
    e = boom(KeyError("k"))
    sys.excepthook(type(e), e, e.__traceback__)
    assert "uncaught error in a thread" in read() and "ZeroDivisionError" in read() and "uncaught error: " in read()


def test_background_task_and_server_errors(caplog, monkeypatch):
    # Other server tests configure uvicorn.error at CRITICAL. Match the desktop
    # launch level here and keep watch_server's handler local to this test.
    caplog.set_level(logging.WARNING, logger="uvicorn.error")
    server = logging.getLogger("uvicorn")
    monkeypatch.setattr(server, "handlers", server.handlers.copy())
    errorlog.start({})

    async def go():
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda loop, context: None)
        errorlog.watch_server()
        loop.call_exception_handler({"message": "task failed", "exception": boom(OSError(5, "Access is denied"))})
        log = logging.getLogger("uvicorn.error")
        log.warning("Invalid %s request received.", "HTTP")
        log.error("Exception in ASGI application", exc_info=boom(TypeError("bad")))
        seen = boom(TypeError("already noted"))
        seen._workforce_noted = True
        log.error("Exception in ASGI application", exc_info=seen)

    run(go())
    got = {(e["where"], e["type"], e["message"]) for e in errorlog.entries()}
    assert got == {("background task", "OSError", os.strerror(5)), ("web server", "TypeError", ""),
                   ("web server", "", "")}
    assert "Invalid HTTP request received." in read()


def test_route_error_is_recorded_and_the_answer_is_unchanged(tmp_path):
    def answer(watched: bool):
        app = create_app(make_cfg(tmp_path))
        if not watched:
            app.user_middleware = [m for m in app.user_middleware if m.cls is not errorlog.Middleware]

        @app.get("/api/boom/{thing}")
        async def broken(thing: str):
            raise RuntimeError("route broke")

        c = TestClient(app, raise_server_exceptions=False)
        r = c.get("/api/boom/secret-thing")
        missing = c.get("/api/agents/nobody/log")
        return (r.status_code, r.content, r.headers["content-type"]), (missing.status_code, missing.content)

    plain = answer(False)
    assert not errorlog.entries()
    assert answer(True) == plain and plain[0][0] == 500
    entry, = errorlog.entries()     # the 404 is no error
    assert entry["where"] == "web request GET /api/boom/{thing}" and entry["type"] == "RuntimeError"


def test_compute_host_is_noted_only_when_it_changes():
    pool = compute.ComputePool.__new__(compute.ComputePool)
    pool.on_change = lambda: None
    h = compute.Host(name="studio-box", url="http://127.0.0.1:1", kind="ollama")
    h.up = True
    pool._note_state(h)
    assert not errorlog.entries()
    for _ in range(3):
        pool.mark_down(h, "ConnectError: refused")
    down, = errorlog.entries()
    assert down["count"] == 1 and down["message"] == "ollama went offline (ConnectError)"
    h.up = True
    pool._note_state(h)
    assert errorlog.entries()[0]["message"] == "ollama is back online"


def test_problem_report_holds_nothing_private(tmp_path, monkeypatch):
    monkeypatch.setenv("USERNAME", "Quillan")
    key = "sk-ant-" + "b7" * 20
    private = {
        "name": "Quillan", "home": "D:\\Users\\Quillan Vex\\Documents\\plans.txt", "unix": "/home/quillan/notes/today.md",
        "email": "quillan@nowhere-mail.example", "key": key, "business": "Marmalade Lighthouse Co",
        "title": "Chief Puffin Officer", "url": "https://files.nowhere-shop.com/q?token=abc", "ip": "203.0.113.77",
        "ip6": "2001:db8::42", "host": "puffin-box:11434", "task": "Write the secret autumn menu",
        "quoted": "workspaces\\marmalade-lighthouse-co\\menu.md",
    }
    stuffed = " | ".join(private.values())
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        c.post("/api/companies", json={"name": private["business"], "skip_questions": True}).raise_for_status()
        org = [o for o in c.app.state.companies.active_orgs()][-1]
        c.portal.call(lambda: org.hire(kind="leader", tier=None, title=private["title"], specialty="", parent_id=None,
                                       by="human", name="Bramwell Osk"))
        # Messages the report never shows...
        for where, exc in (("task", RuntimeError(stuffed)), ("lookup", KeyError(private["task"])),
                           ("check", ValueError(private["task"]))):
            errorlog.note(where, boom(exc))
        try:        # Python's own words can quote what it was working on
            (lambda: None)(**{private["task"]: 1})
        except TypeError as e:
            errorlog.note("a call", e)
        logging.getLogger("uvicorn.error").warning(stuffed)      # already filled in
        # ...nor these, whatever they hold.
        shown = " | ".join([v for k, v in private.items() if k != "task"] + ["Bramwell Osk", "Bramwell"])
        errorlog.note("a type", boom(TypeError(shown)))
        for i, value in enumerate(private[k] for k in private if k != "task"):
            errorlog.note(f"attribute {i}", boom(AttributeError(f"no '{value}' here")))
        errorlog.note("disk", boom(OSError(13, "Permission denied", private["home"])))
        errorlog.warn("compute host", stuffed, safe="ollama went offline")
        r = c.get("/api/problem-report")
        assert r.status_code == 200
        body = r.json()
        assert c.get("/api/problem-report", headers={"origin": "https://elsewhere.example"}).status_code == 403
    whole = json.dumps(body).lower()
    for gone in [*private.values(), "quillan", "bramwell", "marmalade", "lighthouse", "puffin", "autumn", "nowhere",
                 "203.0.113", "db8", "documents", "plans.txt", "today.md", "menu.md", "token=abc", key[:12],
                 str(Path.home()), str(tmp_path), str(Path(errorlog.__file__).parent.parent)]:
        assert str(gone).lower() not in whole, gone
    text = body["text"]
    assert "Permission denied" in text and "PermissionError" in text and "RuntimeError" in text
    assert "Workforce 0." in text and "Staff: " in text and "Businesses running: 2." in text
    assert "at " in text and body["since_ts"] == errorlog.since and len(body["errors"]) <= problem_report.SHOWN


def test_report_shows_places_inside_workforce_only():
    here = str(errorlog.PACKAGE / "tools" / "web.py")
    assert problem_report._frame(here, 3, "f") == "workforce/tools/web.py:3 in f"
    assert problem_report._frame(str(Path.home() / "x" / "secret_plan.py"), 3, "f") == "(outside Workforce)"


def test_report_needs_sign_in_from_elsewhere(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path)), base_url="http://192.0.2.5") as c:
        assert c.get("/api/problem-report").status_code == 401


def test_server_start_logs_to_the_private_home(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["mock_mode"] = False
    with TestClient(create_app(cfg)) as c:
        async def fail():
            raise OSError(2, "gone")

        async def go():
            task = asyncio.get_running_loop().create_task(fail())
            await wait_for(task.done)
            del task

        c.portal.call(go)
        errorlog.note("a place", boom(ValueError("kept")))
    assert "ValueError: kept" in read() and errorlog.log_path() != REAL_LOG


def test_a_freeze_is_noted_with_the_place(monkeypatch):
    import time

    async def go():
        done = errorlog.watch_freezes(asyncio.get_running_loop(), every_s=0.05, limit_s=0.3)
        await asyncio.sleep(0.2)
        assert not errorlog.entries()
        time.sleep(1)                   # nobody else gets a turn
        await asyncio.sleep(0.2)
        time.sleep(0.1)                 # short: not worth a word
        await asyncio.sleep(0.2)
        done.set()

    run(go())
    (e,) = errorlog.entries()
    assert e["where"] == "freeze" and e["message"].startswith("stood still for over") and e["count"] == 1
