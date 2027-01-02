"""The drive that counts is the one the businesses are on, and the boss hears when it fills up."""
from types import SimpleNamespace

from conftest import make_cfg, run

from workforce import compute, resource_guard

_sample = resource_guard.sample      # before the suite replaces it


def test_it_measures_the_businesses_drive(tmp_path, monkeypatch):
    from workforce.companies import Companies
    asked = []
    monkeypatch.setattr(resource_guard.shutil, "disk_usage", lambda p: asked.append(p) or SimpleNamespace(free=35e9, total=200e9))
    c = Companies(make_cfg(tmp_path))
    assert _sample()["disk_free"] == 35 and asked[-1] == c.base


def test_the_boss_hears_once_when_it_runs_low(tmp_path, monkeypatch):
    monkeypatch.setattr(compute, "_reload_note", lambda: str(tmp_path / "note.json"))
    monkeypatch.setattr(resource_guard, "PLACE", "")
    assert not resource_guard.low_disk({}) and not resource_guard.low_disk({"disk_free": 41})
    cfg = make_cfg(tmp_path)
    cfg["mock_mode"] = False
    pool, notes, free = compute.ComputePool(cfg), [], [90]
    pool.hosts = []                  # cloud models only
    pool.resource_probe = lambda: {"ram_free": 20, "disk_free": free[0]}

    async def look():
        pool.sample_after = 0
        await pool.sample_memory()
    free[0] = 35
    run(look())                      # nobody listens yet: it isn't counted as told
    pool.on_alert, free[0] = notes.append, 90
    run(look())
    assert not notes
    free[0] = 35
    run(look())
    run(look())
    assert len(notes) == 1 and "35 GB" in notes[0]
    later = compute.time.time() + compute.DISK_NOTE_EVERY_S + 1
    monkeypatch.setattr(compute.time, "time", lambda: later)
    run(look())
    assert len(notes) == 2
    cfg["mock_mode"] = True
    monkeypatch.setattr(compute.time, "time", lambda: later * 2)
    run(look())
    assert len(notes) == 2, "a demo says nothing about the real drive"
