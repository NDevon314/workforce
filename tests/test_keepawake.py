from workforce import keepawake


def test_keep_awake_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(keepawake, "_started", False)
    assert keepawake.start({"keep_awake": False}) == ""
    assert keepawake.start({"keep_awake": True, "mock_mode": True}) == ""
    assert keepawake._started is False


def test_keep_awake_starts_once(monkeypatch):
    monkeypatch.setattr(keepawake, "_started", False)
    calls = []
    monkeypatch.setattr(keepawake.threading, "Thread", lambda **kw: type("T", (), {"start": lambda self: calls.append(kw)})())
    monkeypatch.setattr(keepawake.os, "name", "nt")
    assert "awake" in keepawake.start({})
    assert keepawake.start({}) == ""
    assert len(calls) == 1
