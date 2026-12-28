"""Moving the businesses' files to another folder or drive (storage_place.py). Invented businesses, temporary folders only."""
import asyncio
import os
import shutil
import stat
import string
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import running, storage_place as sp
from workforce.companies import Companies
from workforce.server import create_app


def _put(path: Path, text: str = "hello") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _cfg(tmp_path, mock=True):
    cfg = make_cfg(tmp_path, mock=mock)
    cfg["workspace_root"] = str(tmp_path / "here" / "workspaces" / "company")
    return cfg


def _place(tmp_path) -> Path:
    """A folder of business files, without the cost of running any business."""
    base = (tmp_path / "here" / "workspaces").resolve()
    _put(base / "companies.json", '{"companies": []}')
    _put(base / "company" / "notes.txt", "tea order")
    return base


def _copy_to(base: Path, to: Path) -> dict:
    sp.start(base, str(to))
    sp._jobs[str(base)].thread.join(30)
    return sp._read(sp._beside(base, ".move.json"))


def _move(base: Path, to: Path) -> Path:
    assert _copy_to(base, to)["state"] == "ready"
    sp.finish(base)
    assert not sp._beside(base, ".move.json").exists(), sp._read(sp._beside(base, ".move.json"))
    return to.resolve()


def _untouched(base: Path) -> None:
    assert not sp._is_link(base) and (base / "company" / "notes.txt").read_text() == "tea order"
    assert not sp._beside(base, "-old").exists() and not sp._old_paths(base)


def _dir_link(to: Path, at: Path) -> None:
    sp._link(str(to), str(at))


def _can_symlink(tmp_path) -> None:
    try:
        os.symlink("nowhere", tmp_path / "probe-link")
    except OSError:
        pytest.skip("this computer doesn't allow symlinks")


def test_move_with_a_real_business_and_move_again(tmp_path):
    cfg = _cfg(tmp_path)
    old_base = sp.base_of(cfg)

    async def make():
        cos = Companies(cfg)
        await cos.create("Acorn Bakery")
        await cos.stop()
    asyncio.run(make())
    note = _put(old_base / "acorn-bakery" / "menu.txt", "rye loaf")

    first = _move(old_base, tmp_path / "there")
    assert sp._is_link(old_base) and sp.base_of(cfg) == first
    assert note.read_text() == "rye loaf"                          # the old full path still works
    cos = Companies(cfg)
    assert cos.base == first and {m["name"] for m in cos.meta.values()} >= {"Acorn Bakery"}
    assert sp.view(first)["old_copy"]["path"] == str(sp._beside(old_base, "-old"))
    assert not (tmp_path / "there.moving").exists()

    second = _move(first, tmp_path / "further")
    assert sp.base_of(cfg) == second and note.read_text() == "rye loaf"
    note.write_text("seed loaf")                                    # through both links
    assert (second / "acorn-bakery" / "menu.txt").read_text() == "seed loaf"
    assert [Path(p).name for p in sp._old_paths(second)] == ["workspaces-old", "there-old"]

    # the business made before any move is still recognised as having its own folder
    cos = Companies(cfg)
    first_id = next(c for c, m in cos.meta.items() if (cos.base / m["workspace"]).name == "company")
    (second / "company").mkdir(exist_ok=True)
    assert cos._own_folder(first_id)


def test_there_and_back_again(tmp_path):
    cfg = _cfg(tmp_path)
    home = _place(tmp_path)
    away = _move(home, tmp_path / "there")
    _put(away / "company" / "new-there.txt")
    found = sp.check(away, str(home))
    assert found["ok"] and found["path"] == str(home), found
    assert _copy_to(away, home)["state"] == "ready"
    assert sp.view(away)["move"]["to"] == str(home) and sp._is_link(home)       # still the link until the next start
    _put(away / "company" / "late.txt")
    sp.finish(away)
    assert not sp._is_link(home) and sp._is_link(away) and sp.base_of(cfg) == home
    assert (home / "company" / "late.txt").exists() and (away / "company" / "new-there.txt").exists()
    assert not sp._beside(home, "-new").exists() and not list(tmp_path.rglob("*.moving"))
    assert not sp._beside(away, ".move.json").exists() and not sp._beside(home, ".move.json").exists()
    assert sp._old_paths(home) == [str(sp._beside(home, "-old")), str(sp._beside(away, "-old"))]
    sp.delete_old(home, str(sp._beside(away, "-old")))
    assert (home / "company" / "late.txt").exists()

    assert _move(home, away) == away                 # and there again, over the link now left there
    assert not sp._is_link(away) and sp._is_link(home) and sp.base_of(cfg) == away


def test_picking_the_whole_drive_finds_the_way_back(tmp_path):
    _put(tmp_path / "other.txt")
    start = tmp_path / "Workforce" / "workspaces"
    start.mkdir(parents=True)
    base = start.resolve()
    _put(base / "company" / "notes.txt", "tea order")
    away = _move(base, tmp_path / "there")
    found = sp.check(away, str(tmp_path))            # a folder with other things in it: <it>/Workforce/workspaces
    assert found["ok"] and found["path"] == str(base), found


def test_a_folder_in_the_way_of_moving_back(tmp_path):
    home = _place(tmp_path)
    away = _move(home, tmp_path / "there")
    _put(sp._beside(home, "-new") / "theirs.txt")
    found = sp.check(away, str(home))
    assert not found["ok"] and "workspaces-new" in found["why"]
    assert (sp._beside(home, "-new") / "theirs.txt").exists()


def _step(monkeypatch, step, error):
    """Stop the move back at one step of the switch."""
    def stop(*a):
        raise error
    if step == "set aside":
        monkeypatch.setattr(sp, "_unlink_dir", stop)
    elif step == "link removed":
        real = os.rename

        def rename(a, b):
            if str(a).endswith("-new"):
                stop()
            real(a, b)
        monkeypatch.setattr(sp.os, "rename", rename)
    elif step == "copy in place":
        real_link, calls = sp._link, []

        def link(to, at):
            if not calls:
                calls.append(1)
                stop()
            real_link(to, at)
        monkeypatch.setattr(sp, "_link", link)
    else:
        monkeypatch.setattr(sp, "_tidy", stop)


@pytest.mark.parametrize("step", ["set aside", "link removed", "copy in place", "linked"])
def test_a_crash_while_moving_back_is_repaired(tmp_path, monkeypatch, step):
    cfg = _cfg(tmp_path)
    home = _place(tmp_path)
    away = _move(home, tmp_path / "there")
    assert _copy_to(away, home)["state"] == "ready"
    with monkeypatch.context() as m:
        _step(m, step, Crash())
        with pytest.raises(Crash):
            sp.finish(away)
    sp.finish(sp.base_of(cfg))                      # the next start, wherever it finds itself
    assert not sp.missing(cfg)
    assert sp.base_of(cfg) == home and not sp._is_link(home) and sp._is_link(away)
    assert (away / "company" / "notes.txt").read_text() == "tea order"
    assert not sp._beside(away, ".move.json").exists() and not sp._beside(home, ".move.json").exists()


@pytest.mark.parametrize("step", ["set aside", "link removed", "copy in place"])
def test_a_failure_while_moving_back_leaves_things_as_they_were(tmp_path, monkeypatch, step):
    cfg = _cfg(tmp_path)
    home = _place(tmp_path)
    away = _move(home, tmp_path / "there")
    assert _copy_to(away, home)["state"] == "ready"
    _step(monkeypatch, step, PermissionError(13, "in use"))
    sp.finish(away)
    assert sp.base_of(cfg) == away and not sp._is_link(away) and sp._way_back(home, away)
    assert (home / "company" / "notes.txt").read_text() == "tea order" and not sp._beside(away, "-old").exists()
    assert sp._read(sp._beside(away, ".move.json"))["state"] == "failed" and not sp._beside(home, ".move.json").exists()
    sp.cancel(away)
    assert not sp._beside(home, "-new").exists() and sp._way_back(home, away)


@pytest.mark.parametrize("gone", ["folder", "drive"])
def test_a_missing_saved_folder_stops_the_start_and_makes_nothing(tmp_path, monkeypatch, gone):
    from workforce.__main__ import main
    cfg = _cfg(tmp_path)
    assert not sp.missing(cfg)                        # the first start: nothing made yet, nothing wrong
    home = _place(tmp_path)
    away = _move(home, tmp_path / "there")
    assert not sp.missing(cfg)
    if gone == "folder":
        away.rename(tmp_path / "unplugged")
    else:   # no drive by that letter at all, as with a config that names one directly
        if os.name != "nt":
            pytest.skip("drive letters are Windows'")
        letter = next(c for c in reversed(string.ascii_uppercase) if not os.path.exists(f"{c}:\\"))
        away = Path(f"{letter}:\\Workforce\\workspaces")
        cfg["workspace_root"] = str(away / "company")
    monkeypatch.setattr(sys, "argv", ["workforce", "--mock", "--config", str(tmp_path / "none.yaml"),
                                      "--workspace", cfg["workspace_root"]])
    with pytest.raises(SystemExit) as stopped:
        main()
    said = str(stopped.value)
    assert str(away) in said and "Connect the drive" in said and len(said) <= 300 + len(str(away))
    assert not os.path.exists(away) and sp._is_link(home)          # nothing was made in its place


def test_a_drive_that_cant_hold_links_is_refused_before_copying(tmp_path, monkeypatch):
    base = _place(tmp_path)

    def cant(to, at):
        raise OSError("not supported")
    monkeypatch.setattr(sp, "_link", cant)
    found = sp.check(base, str(tmp_path / "there"))
    assert not found["ok"] and "exFAT" in found["why"]
    with pytest.raises(sp.StorageError):
        sp.start(base, str(tmp_path / "there"))
    assert not (tmp_path / "there").exists() and not list(tmp_path.glob(".tmp-*"))


def test_changes_after_the_first_copy_are_brought_over(tmp_path, monkeypatch):
    base = _place(tmp_path)
    for name in ("stays.txt", "changes.txt", "goes.txt", "gone-folder/inner.txt", "Case.txt", "becomes-folder"):
        _put(base / "company" / name, "one")
    _put(base / "running.json", "{}")
    assert _copy_to(base, tmp_path / "there")["state"] == "ready"
    assert not (tmp_path / "there" / "running.json").exists()
    c = base / "company"
    (c / "changes.txt").write_text("two")       # same size
    (c / "goes.txt").unlink()
    shutil.rmtree(c / "gone-folder")
    (c / "Case.txt").rename(c / "case.txt")
    (c / "becomes-folder").unlink()
    _put(c / "becomes-folder" / "x.txt")
    _put(c / "new" / "late.txt")
    copied, real = [], shutil.copy2
    monkeypatch.setattr(sp.shutil, "copy2", lambda s, d: (copied.append(os.path.basename(s)), real(s, d)))
    sp.finish(base)
    new = tmp_path / "there" / "company"
    assert sp._is_link(base) and (new / "changes.txt").read_text() == "two" and (new / "new" / "late.txt").exists()
    assert not (new / "goes.txt").exists() and not (new / "gone-folder").exists()
    assert sorted(os.listdir(new)) == sorted(["notes.txt", "stays.txt", "changes.txt", "case.txt", "becomes-folder", "new"])
    assert sorted(copied) == ["case.txt", "changes.txt", "late.txt", "x.txt"]     # nothing unchanged is copied again


@pytest.mark.parametrize("drive", ["keeps-full-time", "rounds-time"])
def test_a_quick_change_of_the_same_size_is_brought_over(tmp_path, monkeypatch, drive):
    base = _place(tmp_path)
    note = base / "company" / "notes.txt"
    if drive == "rounds-time":
        monkeypatch.setattr(sp, "_time_step", lambda folder: None)
    assert _copy_to(base, tmp_path / "there")["state"] == "ready"
    then = note.stat().st_mtime_ns
    note.write_text("pea order")
    later = then + (1_000_000 if drive == "keeps-full-time" else 0)     # a millisecond; or lost in the rounding
    os.utime(note, ns=(later, later))
    sp.finish(base)
    assert sp._is_link(base) and (tmp_path / "there" / "company" / "notes.txt").read_text() == "pea order"


@pytest.mark.parametrize("note_of_start", ["noted", "not-noted", "cant-tell"])
def test_a_change_with_the_old_time_put_back_is_brought_over(tmp_path, monkeypatch, note_of_start):
    base = _place(tmp_path)
    note = base / "company" / "notes.txt"
    assert _copy_to(base, tmp_path / "there")["state"] == "ready"
    then = note.stat().st_mtime_ns
    note.write_text("pea order")
    os.utime(note, ns=(then, then))
    if note_of_start != "noted":
        pending = sp._beside(base, ".move.json")
        move = sp._read(pending)
        real = sp._now
        if note_of_start == "not-noted":      # a move from before this was noted: everything is compared
            del move["began"]
            monkeypatch.setattr(sp, "_now", lambda p: (*real(p)[:2], 0))
        else:
            move["began"] = 2 ** 62
            monkeypatch.setattr(sp, "_now", lambda p: (*real(p)[:2], None))
        sp._write(pending, move)
    sp.finish(base)
    assert sp._is_link(base) and (tmp_path / "there" / "company" / "notes.txt").read_text() == "pea order"


def _spoil(copy: Path) -> None:
    """Something writes other text of the same size over a file in the copy, and puts its time back."""
    then = copy.stat().st_mtime_ns
    copy.write_text("bad order")
    os.utime(copy, ns=(then, then))


def _files_unchanged_since_the_copy_began(base: Path, **note) -> None:
    pending = sp._beside(base, ".move.json")
    move = sp._read(pending)
    sp._write(pending, {**move, "began": move["began"] + 60 * 10 ** 9, **note})


@pytest.mark.parametrize("when", ["while-copying", "once-ready", "once-ready-and-not-noted"])
def test_a_copy_written_over_is_put_right(tmp_path, monkeypatch, when):
    base = _place(tmp_path)
    copy = tmp_path / "there" / "company" / "notes.txt"
    if when == "while-copying":
        real, done = sp._mirror, []

        def then_spoil(*a, **k):
            real(*a, **k)
            if not done:                # after the first time over
                done.append(1)
                _spoil(copy)
        monkeypatch.setattr(sp, "_mirror", then_spoil)
    assert _copy_to(base, tmp_path / "there")["state"] == "ready"
    _files_unchanged_since_the_copy_began(base)
    if when != "while-copying":
        _spoil(copy)
    if when == "once-ready-and-not-noted":          # "ready" from before the check was noted
        pending = sp._beside(base, ".move.json")
        move = sp._read(pending)
        move.pop("checked", None)
        sp._write(pending, move)
        now = sp._now
        monkeypatch.setattr(sp, "_now", lambda p: (*now(p)[:2], 0))
    sp.finish(base)
    assert sp._is_link(base) and copy.read_text() == "tea order"


def test_cancel_while_the_copy_is_being_checked(tmp_path, monkeypatch):
    base = _place(tmp_path)
    go, checking, real = threading.Event(), threading.Event(), sp._same

    def slow(*a):
        checking.set()
        go.wait(20)
        return real(*a)
    monkeypatch.setattr(sp, "_same", slow)
    sp.start(base, str(tmp_path / "there"))
    assert checking.wait(10)
    move, shown = sp._read(sp._beside(base, ".move.json")), sp.view(base)["move"]
    assert move["state"] == "copying" and move["checked"] >= move["began"]
    assert shown["state"] == "copying" and shown["done_bytes"] == shown["total_bytes"] > 0
    threading.Timer(0.2, go.set).start()
    sp.cancel(base)
    assert not (tmp_path / "there").exists() and sp.view(base)["move"] is None
    _untouched(base)


def test_what_a_file_says_of_itself(tmp_path):
    f = _put(tmp_path / "a.txt", "four")
    os.utime(f, ns=(10 ** 18, 10 ** 18))
    size, written, changed = sp._now(sp._long(f))
    assert (size, written) == (4, 10 ** 18) and abs(changed - time.time_ns()) < 60 * 10 ** 9


def test_the_copying_start_is_kept_when_tried_again(tmp_path):
    base = _place(tmp_path)
    first = _copy_to(base, tmp_path / "there")["began"]
    assert first and _copy_to(base, tmp_path / "there")["began"] == first
    marker = tmp_path / "there.moving"
    sp._write(marker, {"from": str(base), "existed": False})     # a copy begun before it was noted
    assert _copy_to(base, tmp_path / "there")["began"] is None


def test_a_file_written_under_another_name_is_brought_over(tmp_path):
    """Windows' folder listings don't notice this: the file itself has to be asked."""
    base = _place(tmp_path)
    os.link(base / "company" / "notes.txt", tmp_path / "other-name")
    assert _copy_to(base, tmp_path / "there")["state"] == "ready"
    (tmp_path / "other-name").write_text("a much longer tea order")
    sp.finish(base)
    assert (tmp_path / "there" / "company" / "notes.txt").read_text() == "a much longer tea order"


def test_how_finely_a_drive_keeps_time(tmp_path, monkeypatch):
    assert sp._time_step(str(tmp_path)) in (1, 100, 1000) and not list(tmp_path.iterdir())
    real = os.utime
    monkeypatch.setattr(sp.os, "utime", lambda p, ns: real(p, ns=tuple(t - t % 10_000_000 for t in ns)))
    assert sp._time_step(str(tmp_path)) is None


@pytest.mark.parametrize("trouble", ["mismatch", "link", "no-marker", "half-link", "rename", "cant-read"])
def test_any_failure_leaves_the_old_place_in_use(tmp_path, monkeypatch, trouble):
    base = _place(tmp_path)
    assert _copy_to(base, tmp_path / "there")["state"] == "ready"

    def boom(*a, **k):
        raise PermissionError(13, "in use")
    if trouble == "mismatch":
        monkeypatch.setattr(sp, "_differs", lambda a, b: True)
    elif trouble == "link":
        monkeypatch.setattr(sp, "_link", boom)
    elif trouble == "half-link":                # a drive without links: the junction fails after its folder is made
        def half(to, at):
            os.mkdir(at)
            boom()
        monkeypatch.setattr(sp, "_link", half)
    elif trouble == "no-marker":
        (tmp_path / "there.moving").unlink()
    elif trouble == "rename":
        monkeypatch.setattr(sp.os, "rename", boom)
    else:                                       # linked, but the list can't be read through it
        real = sp._link

        def wrong(to, at):
            (Path(to) / "companies.json").write_text("{}")
            real(to, at)
        monkeypatch.setattr(sp, "_link", wrong)
    sp.finish(base)
    _untouched(base)
    move = sp._read(sp._beside(base, ".move.json"))
    assert move["state"] == "failed" and move["error"].endswith(".") and sp.view(base)["move"]["error"] == move["error"]


class Crash(BaseException):
    """Stands for the computer stopping: nothing gets to tidy up."""


def test_a_crash_between_renaming_and_linking_is_repaired(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    original = _place(tmp_path)
    base = _move(original, tmp_path / "there")           # a second move: the configured path goes through a link
    assert _copy_to(base, tmp_path / "further")["state"] == "ready"
    real = sp._link

    def stop(*a):
        raise Crash
    monkeypatch.setattr(sp, "_link", stop)
    with pytest.raises(Crash):
        sp.finish(base)
    assert not os.path.lexists(base) and sp._beside(base, "-old").is_dir()
    assert sp.base_of(cfg) == base                        # still found, though the link points at nothing
    monkeypatch.setattr(sp, "_link", real)
    sp.finish(sp.base_of(cfg))
    assert sp.base_of(cfg) == (tmp_path / "further").resolve()
    assert (original / "company" / "notes.txt").read_text() == "tea order"


def test_not_finished_while_workforce_is_open_on_the_files(tmp_path):
    base = _place(tmp_path)
    assert _copy_to(base, tmp_path / "there")["state"] == "ready"
    fd = running._lock(base / "running.lock")
    try:
        sp.finish(base)
    finally:
        running.release(fd)
    _untouched(base)
    assert sp._read(sp._beside(base, ".move.json"))["state"] == "ready"


def _held(monkeypatch):
    """Copying waits until let go."""
    go, started, real = threading.Event(), threading.Event(), shutil.copy2

    def slow(s, d):
        started.set()
        go.wait(20)
        real(s, d)
    monkeypatch.setattr(sp.shutil, "copy2", slow)
    return go, started


def test_cancel_removes_only_its_own_copy(tmp_path, monkeypatch):
    base = _place(tmp_path)
    _put(tmp_path / "other" / "keep.txt")
    go, started = _held(monkeypatch)
    sp.start(base, str(tmp_path / "other"))
    target = tmp_path / "other" / "Workforce" / "workspaces"
    assert started.wait(10)
    with pytest.raises(sp.StorageError, match="already being copied"):
        sp.start(base, str(tmp_path / "other"))
    t = threading.Thread(target=sp.cancel, args=(base,))
    t.start()
    while str(base) in sp._jobs:
        time.sleep(0.01)
    go.set()
    t.join(20)
    assert not target.exists() and (tmp_path / "other" / "keep.txt").exists() and sp.view(base)["move"] is None
    _untouched(base)


def test_cancel_after_the_marker_is_gone_deletes_nothing(tmp_path):
    base = _place(tmp_path)
    assert _copy_to(base, tmp_path / "there")["state"] == "ready"
    (tmp_path / "there.moving").unlink()
    sp.cancel(base)
    assert (tmp_path / "there" / "company" / "notes.txt").exists() and not sp._beside(base, ".move.json").exists()


def test_closed_while_copying_carries_on_at_the_next_start(tmp_path, monkeypatch):
    base = _place(tmp_path)
    go, started = _held(monkeypatch)
    sp.start(base, str(tmp_path / "there"))
    assert started.wait(10)
    sp.stop()
    go.set()
    sp._jobs.pop(str(base)).thread.join(20)
    assert sp._read(sp._beside(base, ".move.json"))["state"] == "copying"
    sp.finish(base)                                       # not ready: nothing happens
    _untouched(base)
    sp.resume(base)
    sp._jobs[str(base)].thread.join(20)
    shown = sp.view(base)["move"]
    assert shown["state"] == "ready" and shown["done_bytes"] == shown["total_bytes"] > 0


def test_refusals(tmp_path, monkeypatch):
    base = _place(tmp_path)

    def why(wanted, **k):
        r = sp.check(base, str(wanted), **k)
        assert not r["ok"] and r["why"].endswith("."), r
        return r["why"]
    assert "already there" in why(base)
    assert "outside the one" in why(base / "company")
    assert "full path" in why("some/folder")
    assert "Choose a folder" in why("  ")
    assert "demo" in why(tmp_path / "there", demo=True)
    assert "network" in why(r"\\server\share\files")
    _put(tmp_path / "file.txt")
    assert "a file" in why(tmp_path / "file.txt")
    _put(tmp_path / "full" / "Workforce" / "workspaces" / "theirs.txt")
    assert "already has files" in why(tmp_path / "full")
    for kind, said in ((2, "removable"), (4, "network"), (1, "isn't there")):
        monkeypatch.setattr(sp, "_drive_type", lambda p, k=kind: k)
        assert said in why(tmp_path / "there")
    monkeypatch.setattr(sp, "_drive_type", lambda p: 3)
    with monkeypatch.context() as m:
        m.setattr(sp.shutil, "disk_usage", lambda p: shutil._ntuple_diskusage(10, 5, 5))
        assert "free space" in why(tmp_path / "there")
    with monkeypatch.context() as m:
        m.setattr(sp, "_writable", lambda p: False)
        assert "can't write" in why(tmp_path / "there")
    with monkeypatch.context() as m:
        m.setattr(sp, "ROOT", base / "company")
        assert "can't be moved" in why(tmp_path / "there")
    with pytest.raises(sp.StorageError):
        sp.start(base, str(base))
    assert not (tmp_path / "there").exists()
    # a folder around the present one, with files in it, gets a folder of its own
    ok = sp.check(base, str(tmp_path))
    assert ok["ok"] and Path(ok["path"]) == (tmp_path / "Workforce" / "workspaces").resolve()
    assert ok["needs_bytes"] > 10 ** 9 and ok["free_bytes"] > 0


def test_read_only_and_very_long_paths(tmp_path):
    base = _place(tmp_path)
    ro = _put(base / "company" / ".git" / "objects" / "ab" / "cdef", "blob")
    os.chmod(ro, stat.S_IREAD)
    deep = os.path.join(sp._long(base), "company", *["a-rather-long-folder-name"] * 12)
    os.makedirs(deep)
    with open(os.path.join(deep, "deep.txt"), "w") as f:
        f.write("down here")
    assert _copy_to(base, tmp_path / "there")["state"] == "ready"
    os.chmod(ro, stat.S_IREAD | stat.S_IWRITE)
    ro.write_text("blob again")
    os.chmod(ro, stat.S_IREAD)                      # the read-only copy has to be written over
    sp.finish(base)
    there = (tmp_path / "there").resolve()
    assert (there / "company" / ".git" / "objects" / "ab" / "cdef").read_text() == "blob again"
    assert os.path.exists(os.path.join(sp._long(there), os.path.relpath(deep, sp._long(base)), "deep.txt"))
    sp.delete_old(there, str(sp._beside(base, "-old")))
    assert not sp._beside(base, "-old").exists() and sp.view(there)["old_copy"] is None


def test_folder_links_are_copied_as_links_and_never_followed(tmp_path):
    base = _place(tmp_path)
    outside = _put(tmp_path / "outside" / "precious.txt").parent
    _dir_link(outside, base / "company" / "shortcut")
    _dir_link(base / "company", base / "company-again")          # by full path, into the old folder
    there = _move(base, tmp_path / "there")
    assert sp._is_link(there / "company" / "shortcut") and sp._is_link(there / "company-again")
    assert (there / "company-again" / "notes.txt").read_text() == "tea order"
    sp.delete_old(there, str(sp._beside(base, "-old")))
    assert (outside / "precious.txt").exists() and (there / "company-again" / "notes.txt").exists()


def test_file_links_keep_their_targets(tmp_path):
    _can_symlink(tmp_path)
    base = _place(tmp_path)
    blob = _put(base / "company" / "cache" / "blobs" / "abc123", "weights")
    (base / "company" / "cache" / "snapshots").mkdir()
    near = os.path.join("..", "blobs", "abc123")
    os.symlink(near, base / "company" / "cache" / "snapshots" / "model.bin")
    os.symlink(str(blob), base / "company" / "by-full-path")
    os.symlink("nowhere", base / "company" / "broken")
    there = _move(base, tmp_path / "there")
    c = there / "company"
    assert os.readlink(c / "cache" / "snapshots" / "model.bin") == near
    assert sp._target(str(c / "by-full-path")) == str(blob) and os.path.islink(c / "broken")
    assert (c / "cache" / "snapshots" / "model.bin").read_text() == "weights" == (c / "by-full-path").read_text()


def test_a_link_that_cant_be_made_stops_the_move(tmp_path, monkeypatch):
    base = _place(tmp_path)
    _dir_link(tmp_path, base / "company" / "shortcut")

    def refused(*a):
        raise OSError("not on this drive")
    monkeypatch.setattr(sp, "_copy_link", refused)
    move = _copy_to(base, tmp_path / "there")
    assert move["state"] == "failed" and "link" in move["error"] and "shortcut" in move["error"]
    sp.finish(base)
    _untouched(base)


def test_delete_old_only_deletes_the_old_copy(tmp_path):
    base = _place(tmp_path)
    there = _move(base, tmp_path / "there")
    old = sp._beside(base, "-old")
    for wrong in (str(there), str(base), str(tmp_path), ""):
        with pytest.raises(sp.StorageError):
            sp.delete_old(there, wrong)
    for named in (there, base):                                  # even if the note named the files in use, or the link
        sp._keep_old(there, [str(named)])
        with pytest.raises(sp.StorageError):
            sp.delete_old(there, str(named))
    sp._keep_old(there, [str(old)])
    moved_aside = old.with_name("aside")
    old.rename(moved_aside)
    _dir_link(there, old)                                        # something put a link where the old copy was
    with pytest.raises(sp.StorageError):
        sp.delete_old(there, str(old))
    assert (there / "company" / "notes.txt").exists() and (moved_aside / "company" / "notes.txt").exists()


def test_routes(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    with TestClient(create_app(cfg)) as c:
        base = c.app.state.companies.base
        got = c.get("/api/setup/storage").json()
        assert got["path"] == str(base) and got["move"] is None and got["old_copy"] is None and got["free_bytes"] > 0
        assert all({"path", "label", "free_bytes", "total_bytes"} == set(d) for d in got["drives"])
        to = str(tmp_path / "there")
        refused = c.post("/api/setup/storage", json={"path": to})         # the demo never moves
        assert refused.status_code == 400 and "demo" in refused.json()["detail"]
        c.app.state.org.cfg["mock_mode"] = False
        assert c.post("/api/setup/storage", json={"path": to}, headers={"origin": "http://evil.example"}).status_code == 403
        assert c.post("/api/setup/storage/check", json={"path": to}).json()["ok"]
        assert c.post("/api/setup/storage", json={"path": str(base)}).status_code == 400
        assert c.post("/api/setup/storage", json={"path": to}).status_code == 200
        for _ in range(200):
            move = c.get("/api/setup/storage").json()["move"]
            if move["state"] != "copying":
                break
            time.sleep(0.05)
        assert move["state"] == "ready" and move["to"] == str(Path(to).resolve())
        for _ in range(200):
            if c.get("/api/setup/storage").json()["size_bytes"] is not None:
                break
            time.sleep(0.05)
        assert c.get("/api/setup/storage").json()["size_bytes"] > 0
        assert c.post("/api/setup/storage/delete_old", json={"path": to}).status_code == 400
        assert c.post("/api/setup/storage/cancel").json()["move"] is None
        assert not Path(to).exists()


def test_a_folder_in_use_gets_a_few_seconds_then_a_clear_answer(tmp_path, monkeypatch):
    base, old = tmp_path / "work", tmp_path / "work-old"
    base.mkdir()
    real, tries = sp.os.rename, []
    monkeypatch.setattr(sp.time, "sleep", lambda s: tries.append(s))

    def busy(times):
        def rename(a, b):
            if len(tries) < times:
                raise PermissionError(13, "in use")
            return real(a, b)
        monkeypatch.setattr(sp.os, "rename", rename)
    busy(99)
    with pytest.raises(sp.StorageError, match="File Explorer"):
        sp._rename(base, old)
    assert base.is_dir() and len(tries) == 9
    tries.clear()
    busy(3)
    sp._rename(base, old)
    assert old.is_dir() and not base.exists()
