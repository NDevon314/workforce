"""The event log on disk: history only, and capped. The dashboard still gets everything."""
import json

from workforce import bus as bus_mod
from workforce.bus import LIVE_ONLY, LOG_NAME, EventBus


def types(path):
    return [json.loads(line)["type"] for line in path.read_text(encoding="utf-8").splitlines()]


def test_live_only_events_reach_the_dashboard_but_not_the_disk(tmp_path):
    bus = EventBus(tmp_path / LOG_NAME)
    q = bus.subscribe()
    heard = []
    bus.listeners.append(lambda type_, data: heard.append(type_))
    sent = sorted(LIVE_ONLY) + ["feed", "task"]
    for type_ in sent:
        bus.emit(type_, {"n": 1})
    assert [q.get_nowait()["type"] for _ in range(q.qsize())] == sent
    assert heard == sent
    assert {"metrics", "compute"} <= LIVE_ONLY
    assert types(tmp_path / LOG_NAME) == ["feed", "task"]


def test_the_log_is_capped_and_an_older_log_is_left_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(bus_mod, "LOG_MAX_BYTES", 500)
    old = tmp_path / "events.jsonl"
    old.write_bytes(b"x" * 2000)
    bus = EventBus(tmp_path / LOG_NAME)
    for n in range(100):
        bus.emit("feed", {"n": n})
    assert old.read_bytes() == b"x" * 2000
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["events-recent.1.jsonl", LOG_NAME, "events.jsonl"]
    assert all((tmp_path / f).stat().st_size < 700 for f in files[:2])
    last = json.loads((tmp_path / LOG_NAME).read_text(encoding="utf-8").splitlines()[-1])
    assert last["data"] == {"n": 99}


def test_a_log_that_cannot_be_rotated_keeps_growing(tmp_path, monkeypatch):
    monkeypatch.setattr(bus_mod, "LOG_MAX_BYTES", 1)

    def held_open(*_):
        raise PermissionError("in use")

    monkeypatch.setattr(bus_mod.os, "replace", held_open)
    bus = EventBus(tmp_path / LOG_NAME)
    bus.emit("feed", {})
    bus.emit("feed", {})
    assert types(tmp_path / LOG_NAME) == ["feed", "feed"]
