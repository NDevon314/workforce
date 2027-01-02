"""The daily cleanup of finished tasks' scratch (scratch.py): what goes, and above all what stays."""
import os
import subprocess
import sys
import time

import pytest
from conftest import make_cfg, run

from workforce import scratch
from workforce.models import Agent, Directive, Question, Task
from workforce.org import Org

DAY = 86400


def _org(tmp_path):
    return Org(make_cfg(tmp_path))


def _task(org, tid, status="done", days=5, **kw):
    org.tasks[tid] = Task(tid, kw.pop("title", "Ring the bells"), kw.pop("instructions", ""), "human", status=status,
                          updated_ts=time.time() - days * DAY, **kw)


def _folder(org, name):
    d = org.root / ".cache" / name / "deep"
    d.mkdir(parents=True)
    (d / "take.wav").write_bytes(b"x" * 1000)
    return d.parent


def _later(org):
    """Six days on: the folders were made just now, so the clock moves instead."""
    return run(scratch.clean(org, time.time() + 6 * DAY))


def test_scratch_of_ended_tasks_goes_and_the_rest_stays(tmp_path):
    org = _org(tmp_path)
    for tid, status in (("tk_aaaaaa", "done"), ("tk_bbbbbb", "failed"), ("tk_cccccc", "in_progress"), ("tk_dddddd", "blocked")):
        _task(org, tid, status)
    gone = [_folder(org, "tk_aaaaaa"), _folder(org, "TK_BBBBBB")]
    stay = [_folder(org, n) for n in ("tk_cccccc", "tk_dddddd", "tk_eeeeee", "voices", "tk_aaaaaa99", "tk_aaaaaa-take2", "tk_aaaaaa.old")]
    other = org.root / "tk_aaaaaa"
    other.mkdir()
    (gone[0] / "locked.bin").write_bytes(b"1")
    os.chmod(gone[0] / "locked.bin", 0o444)
    assert _later(org) == (2, 2001)
    assert not any(p.exists() for p in gone) and all(p.exists() for p in [*stay, other])


SAYS = "Use .cache/TK_aaaaaa/deep/take.wav"


@pytest.mark.parametrize("field", ["instructions", "result", "handoff_notes", "recovery", "check_results", "attempts", "fanout"])
@pytest.mark.parametrize("status,days", [("queued", 5), ("done", -5)])
def test_what_a_task_mentions_stays(tmp_path, field, status, days):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p = _folder(org, "tk_aaaaaa")
    value = {"recovery": [{"why": SAYS}], "check_results": [{"path": SAYS}], "attempts": [SAYS], "fanout": {"path": SAYS}}.get(field, SAYS)
    _task(org, "tk_bbbbbb", status, days=days, **{field: value})
    assert _later(org) == (0, 0) and p.exists()


@pytest.mark.parametrize("who", ["pictures", "thread", "directive", "plan", "notes", "gallery", "chat", "lesson"])
def test_what_anything_else_mentions_stays(tmp_path, who):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p = _folder(org, "tk_aaaaaa")
    if who == "pictures":
        org.questions["q_1"] = Question("q_1", "a", "human", "Which take?", images=[SAYS])
    elif who == "thread":
        org.questions["q_1"] = Question("q_1", "a", "human", "Which take?", thread=[{"by": "a", "text": SAYS, "ts": 1}])
    elif who == "directive":
        org.directives["dr_1"] = Directive("dr_1", SAYS, "a")
    elif who == "plan":
        org.directives["dr_1"] = Directive("dr_1", "Ring", "a", plan={"steps": [SAYS]})
    elif who == "notes":
        org.agents["a"] = Agent("a", "Ada", "worker", "Ringer", "", "", "", notes=[SAYS])
    elif who == "gallery":
        org.artifacts.append({"path": ".cache/tk_aaaaaa/deep/take.wav", "task_id": "tk_aaaaaa"})
    elif who == "chat":
        org.chats["a"] = {"messages": [{"text": SAYS}]}
    else:
        org.lessons.append({"text": SAYS})
    assert _later(org) == (0, 0) and p.exists()


def test_the_list_of_who_made_what_keeps_nothing(tmp_path):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    _folder(org, "tk_aaaaaa")
    org.artifacts.append({"path": "bells.wav", "task_id": "tk_aaaaaa"})
    org.agents["a"] = Agent("a", "Ada", "worker", "Ringer", "", "", "", task_history=["tk_aaaaaa"])
    assert _later(org)[0] == 1


def test_part_of_a_bigger_task_stays_until_that_ends(tmp_path):
    org = _org(tmp_path)
    _task(org, "tk_cccccc", "in_progress")
    _task(org, "tk_bbbbbb", parent_task_id="tk_cccccc")
    _task(org, "tk_aaaaaa", parent_task_id="tk_bbbbbb")
    p = _folder(org, "tk_aaaaaa")
    assert _later(org) == (0, 0) and p.exists()
    _task(org, "tk_cccccc")
    assert _later(org)[0] == 1


@pytest.mark.parametrize("link", ["parent_task_id", "fanout_of"])
def test_the_whole_family_of_an_open_task_stays(tmp_path, link):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    _task(org, "tk_bbbbbb", **{link: "tk_aaaaaa"})
    _task(org, "tk_cccccc", "queued", **{link: "tk_bbbbbb"})
    _task(org, "tk_dddddd", **{link: "tk_aaaaaa"})
    kept = [_folder(org, n) for n in ("tk_aaaaaa", "tk_bbbbbb", "tk_dddddd")]
    assert _later(org) == (0, 0) and all(p.exists() for p in kept)


def test_what_a_member_of_that_family_mentions_stays(tmp_path):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    _task(org, "tk_cccccc", "in_progress")
    _task(org, "tk_bbbbbb", parent_task_id="tk_cccccc", handoff_notes=SAYS)
    p = _folder(org, "tk_aaaaaa")
    assert _later(org) == (0, 0) and p.exists()


def test_a_mention_during_the_last_look_gives_the_folder_back(tmp_path, monkeypatch):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p, check = _folder(org, "tk_aaaaaa"), scratch._check

    def checked(*a):
        size = check(*a)
        assert not p.exists()
        _task(org, "tk_bbbbbb", "queued", instructions=SAYS)
        return size
    monkeypatch.setattr(scratch, "_check", checked)
    monkeypatch.setattr(scratch, "_remove", lambda *_: pytest.fail("it was deleted"))
    assert _later(org) == (0, 0)
    assert (p / "deep" / "take.wav").exists() and [x.name for x in p.parent.iterdir()] == ["tk_aaaaaa"]


@pytest.mark.parametrize("what", ["a new file", "a new mention", "another folder"])
def test_what_changes_after_the_first_look_stays(tmp_path, monkeypatch, what):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p, find, aside = _folder(org, "tk_aaaaaa"), scratch.find, scratch._set_aside
    later = time.time() + 6 * DAY

    def found(*a):
        rows = find(*a)
        assert rows == [p]
        if what == "a new file":
            (p / "deep" / "new.wav").write_bytes(b"1")
            os.utime(p / "deep" / "new.wav", (later, later))
        elif what == "a new mention":
            _task(org, "tk_bbbbbb", "queued", handoff_notes=SAYS)
        return rows

    def swapped(*a):
        away, was = aside(*a)
        return away, (was[0], was[1] + 1, *was[2:])
    monkeypatch.setattr(scratch, "find", found)
    if what == "another folder":
        monkeypatch.setattr(scratch, "_set_aside", swapped)
    assert run(scratch.clean(org, later)) == (0, 0)
    now = p.with_name("tk_aaaaaa.deleting") if what == "another folder" else p       # a stranger isn't renamed either
    assert (now / "deep" / "take.wav").exists() and [x.name for x in p.parent.iterdir()] == [now.name]


def _when(monkeypatch, name, do, after=False):
    """Calls do(folder) right before or after scratch's function of that name runs for the first time."""
    real, done = getattr(scratch, name), []

    def patched(folder, *a):
        if not after and not done:
            done.append(do(folder))
        out = real(folder, *a)
        if after and not done:
            done.append(do(folder))
        return out
    monkeypatch.setattr(scratch, name, patched)


def _names(org):
    return [x.name for x in (org.root / ".cache").iterdir()]


@pytest.mark.parametrize("name,after", [("_check", True), ("_remove", False), ("_delete", False)])
@pytest.mark.parametrize("what", ["new file", "new folder", "changed file", "file replaced", "file gone"])
def test_what_comes_or_changes_after_the_last_look_is_never_deleted(tmp_path, monkeypatch, name, after, what):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p = _folder(org, "tk_aaaaaa")
    (p / "deep" / "b.wav").write_bytes(b"b")

    def late(away):
        deep = scratch.Path(away) / "deep"
        if what == "new file":
            (deep / "late.wav").write_bytes(b"new")
            os.utime(deep / "late.wav", (1, 1))           # its own time doesn't give it away
        elif what == "new folder":
            (deep / "late.wav").mkdir()
        elif what == "changed file":
            (deep / "b.wav").write_bytes(b"new")
        elif what == "file replaced":
            (deep / "other").write_bytes(b"c")
            os.replace(deep / "other", deep / "b.wav")
        else:
            (deep / "b.wav").unlink()
    _when(monkeypatch, name, late, after)
    assert _later(org) == (0, 0) and _names(org) == ["tk_aaaaaa"]
    if what.startswith("new"):
        assert (p / "deep" / "late.wav").exists() and (p / "deep" / "take.wav").exists()
    elif what != "file gone":
        assert (p / "deep" / "b.wav").read_bytes() == (b"new" if what == "changed file" else b"c")


def test_a_file_that_comes_during_the_deleting_stays_under_its_own_path(tmp_path, monkeypatch):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p, unlink = _folder(org, "tk_aaaaaa"), os.unlink

    def late(f, *a, **kw):
        unlink(f, *a, **kw)
        if str(f).endswith("take.wav"):
            (scratch.Path(f).parent / "late.wav").write_bytes(b"new")
    monkeypatch.setattr(scratch.os, "unlink", late)
    assert _later(org) == (0, 0)
    assert (p / "deep" / "late.wav").read_bytes() == b"new" and _names(org) == ["tk_aaaaaa"]


@pytest.mark.parametrize("level", ["root", "deep"])
@pytest.mark.parametrize("by", ["folder", "link"])
@pytest.mark.parametrize("name", ["_remove", "_delete"])
def test_a_folder_swapped_after_the_last_look_is_not_touched(tmp_path, monkeypatch, level, by, name):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    _folder(org, "tk_aaaaaa")
    moved, outside, listed, listdir = tmp_path / "moved", tmp_path / "originals", [], os.listdir
    (outside / "deep").mkdir(parents=True)
    for f in (outside / "take.wav", outside / "deep" / "take.wav"):
        f.write_bytes(b"x" * 1000)

    def swap(away):
        at = scratch.Path(away) if level == "root" else scratch.Path(away) / "deep"
        os.rename(at, moved)
        if by == "folder":
            os.rename(outside, at)
        elif sys.platform == "win32":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(at), str(outside)], check=True, capture_output=True)
        else:
            at.symlink_to(outside, target_is_directory=True)
        swapped.append(at)
        monkeypatch.setattr(scratch.os, "listdir", lambda d: listed.append(str(d)) or listdir(d))
    swapped = []
    _when(monkeypatch, name, swap)
    assert _later(org) == (0, 0)
    monkeypatch.undo()
    at = swapped[0]
    assert str(at) not in listed
    here = at if at.exists() else org.root / ".cache" / "tk_aaaaaa" / "deep"      # its parent got its name back
    assert (here / "take.wav").exists() and (here / "deep" / "take.wav").exists()
    assert (moved / "deep" / "take.wav" if level == "root" else moved / "take.wav").exists()


def test_a_name_taken_meanwhile_is_left_alone(tmp_path, monkeypatch):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p = _folder(org, "tk_aaaaaa")

    def late(away):
        p.mkdir()
        (p / "mine.txt").write_text("keep")
        (away / "late.wav").write_bytes(b"new")
    _when(monkeypatch, "_remove", late)
    assert _later(org) == (0, 0)
    assert (p / "mine.txt").exists() and (p.with_name("tk_aaaaaa.deleting") / "late.wav").exists()


def test_two_names_of_one_file_inside_it_go_together(tmp_path):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p = _folder(org, "tk_aaaaaa")
    os.link(p / "deep" / "take.wav", p / "deep" / "same.wav")
    assert _later(org)[0] == 1 and not p.exists()


def test_one_left_half_deleted_goes_the_next_time(tmp_path):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p = _folder(org, "tk_aaaaaa.deleting")
    assert _later(org)[0] == 1 and not p.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows holds a folder a program uses")
def test_a_folder_a_program_uses_stays_whole(tmp_path):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p = _folder(org, "tk_aaaaaa")
    (p / "a.txt").write_text("first")
    with open(p / "deep" / "take.wav", "rb"):
        assert _later(org) == (0, 0)
        assert (p / "a.txt").exists() and (p / "deep" / "take.wav").exists()
    assert _later(org)[0] == 1


def test_a_read_only_file_with_a_second_name_is_left_as_it_is(tmp_path):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p, original = _folder(org, "tk_aaaaaa"), tmp_path / "original.bin"
    original.write_text("keep")
    os.link(original, p / "same.bin")
    os.chmod(original, 0o444)
    assert _later(org) == (0, 0) and p.exists() and not os.access(original, os.W_OK)
    os.chmod(original, 0o644)


def test_a_folder_that_changed_lately_or_a_task_that_just_ended_stays(tmp_path):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p = _folder(org, "tk_aaaaaa")
    os.utime(p / "deep" / "take.wav", (1, 1))                 # says it's old, but it was put there just now
    assert run(scratch.clean(org)) == (0, 0) and p.exists()
    _task(org, "tk_aaaaaa", days=-5)
    assert _later(org) == (0, 0) and p.exists()


def test_a_new_folder_deep_inside_counts_as_a_change(tmp_path):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    p, later = _folder(org, "tk_aaaaaa"), time.time() + 6 * DAY
    (p / "deep" / "new").mkdir()
    os.utime(p / "deep" / "new", (later, later))
    assert _later(org) == (0, 0) and p.exists()


def test_it_never_follows_a_link_out_of_the_folder(tmp_path):
    org = _org(tmp_path)
    _task(org, "tk_aaaaaa")
    _task(org, "tk_bbbbbb")
    outside = tmp_path / "originals"
    outside.mkdir()
    (outside / "tape.mov").write_text("keep")
    inside = _folder(org, "tk_aaaaaa")
    for link in (inside / "link", org.root / ".cache" / "tk_bbbbbb"):
        if sys.platform == "win32":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
        else:
            link.symlink_to(outside, target_is_directory=True)
    _later(org)
    assert inside.exists() and (outside / "tape.mov").read_text() == "keep" and (org.root / ".cache" / "tk_bbbbbb").exists()
