"""Throws away the scratch of finished tasks, by plain code and without a model.

Staff put what can be thrown away in .cache/<task id> (prompts.place_line). Once a day, a folder with exactly that name goes for
good when its task ended KEEP_DAYS ago, nothing in it changed since, and nothing that's still going mentions it or came from it.
All else in .cache stays: code can't tell whether it's still needed. So does a folder with a link in it.

A folder is first renamed, which Windows refuses while a program uses it, then looked at once more, and only then deleted: just
what that last look saw, as it was then. At anything new or different it stops, and what's left gets its name back."""
from __future__ import annotations

import asyncio
import json
import os
import re
import stat
import time
from pathlib import Path

from . import errorlog

KEEP_DAYS = 3
FIRST_S, EVERY_S = 900, 24 * 3600
TELL_GB = 0.1                 # less isn't worth a line in the feed
GOING = ".deleting"           # what a folder is called while it goes; one left like that is looked at again the next day
_ID = re.compile(r"(tk_[0-9a-f]{6,})(?:\.deleting)?", re.IGNORECASE)
_REPARSE = 0x400              # FILE_ATTRIBUTE_REPARSE_POINT: junctions too, which Python 3.11 can't name


class Keep(OSError):
    """Something in the folder means it stays."""


def _old(ts: float | None, now: float) -> bool:
    return now - (ts or 0) > KEEP_DAYS * 86400


def _kept(org, now: float) -> set[str]:
    """Tasks that are open or ended just now, and all that belong with one: above it, below it or beside it."""
    near: dict[str, set[str]] = {}
    for t in org.tasks.values():
        for other in (t.parent_task_id, t.fanout_of):
            if other:
                near.setdefault(t.id, set()).add(other)
                near.setdefault(other, set()).add(t.id)
    kept, todo = set(), [t.id for t in org.tasks.values() if t.open or not _old(t.updated_ts, now)]
    while todo:
        if (tid := todo.pop()) not in kept:
            kept.add(tid)
            todo += near.get(tid, ())
    return kept


def _ended(org, now: float) -> set[str]:
    return {tid.lower() for tid in org.tasks.keys() - _kept(org, now)}


def _in_use(org, now: float) -> str:
    """Every word of what's still going, belongs with it or ended just now, in small letters."""
    kept = _kept(org, now)
    rows = [t.to_dict() for t in org.tasks.values() if t.id in kept]
    rows += [q.to_saved() for q in org.questions.values() if q.status == "open" or not _old(q.closed_ts or q.ts, now)]
    rows += [d.to_dict() for d in org.directives.values() if d.status == "open" or not _old(d.closed_ts or d.ts, now)]
    rows += [{k: v for k, v in a.to_dict().items() if k != "task_history"} for a in org.agents.values() if a.alive]
    rows += [r.to_state() for r in org.routines.values()]
    rows += [a.get("path") for a in org.artifacts]       # only where it is: each also names the task that made it
    rows += [x.get("text") for x in [*org.lessons, *org.brain]]
    rows += [org.goals, org.goal_proposals, org.eval_sets, org.eval_proposals, org.boss_briefs, org.roadmaps, org.chats]
    return json.dumps(rows, default=str, ensure_ascii=False).lower()


def _link(s: os.stat_result) -> bool:
    return stat.S_ISLNK(s.st_mode) or bool(getattr(s, "st_file_attributes", 0) & _REPARSE)


def _mark(s: os.stat_result) -> tuple:
    """Which file or folder it is, and then what shows that it changed."""
    return s.st_dev, s.st_ino, stat.S_IFMT(s.st_mode), s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_nlink


def _folder(p, was: tuple, whole: bool = False) -> None:
    """Raises unless p is still that same folder, and no link. whole: nothing came into it or left it either."""
    s = os.lstat(p)
    if _link(s) or _mark(s)[:3] != was[:3] or (whole and s.st_mtime_ns != was[4]):
        raise Keep(f"{p} changed")


def _file(p, was: tuple) -> os.stat_result:
    """Raises unless p is still that same file, unchanged."""
    s = os.lstat(p)
    n = 5 if was[6] > 1 else 6           # deleting its other name changes the last time of a file with two
    if _link(s) or _mark(s)[:n] != was[:n]:
        raise Keep(f"{p} changed")
    return s


def _look(folder: Path) -> tuple[int, float, dict[str, dict[str, tuple]]]:
    """(bytes, when anything in it last changed, each folder with the marks of what is in it). Raises when something can't be
    read, is a link, or couldn't be deleted."""
    top = os.lstat(folder)
    if _link(top) or not stat.S_ISDIR(top.st_mode):
        raise Keep(f"{folder} is no ordinary folder")
    size, last, todo, seen = 0, top.st_mtime, [(str(folder), _mark(top))], {}
    while todo:
        at, was = todo.pop()
        _folder(at, was)
        inside = seen[at] = {}
        for name in os.listdir(at):
            p = os.path.join(at, name)
            s = os.lstat(p)
            inside[name] = _mark(s)
            last = max(last, s.st_mtime, s.st_ctime)      # a copy keeps its old "changed" time
            if _link(s):
                raise Keep(f"{p} is a link")
            if stat.S_ISDIR(s.st_mode):
                todo.append((p, inside[name]))
            elif not stat.S_ISREG(s.st_mode) or (s.st_nlink > 1 and not s.st_mode & stat.S_IWRITE):
                raise Keep(f"{p} is no ordinary file")
            else:
                size += s.st_size
        _folder(at, was, whole=True)
    return size, last, seen


def _cache(root) -> Path | None:
    """The business's own .cache folder, or None when it isn't there or leads somewhere else."""
    root = Path(root).resolve()
    cache = root / ".cache"
    try:
        s = os.lstat(cache)
    except OSError:
        return None
    return cache if stat.S_ISDIR(s.st_mode) and not _link(s) and cache.resolve() == cache else None


def _may_go(name: str, ended: set[str], in_use: str) -> bool:
    m = _ID.fullmatch(name)
    return bool(m) and m[1].lower() in ended and m[1].lower() not in in_use


def find(root: Path, ended: set[str], in_use: str, now: float) -> list[Path]:
    """The folders that can go."""
    cache, out = _cache(root), []
    for name in sorted(os.listdir(cache)) if cache else []:
        if _may_go(name, ended, in_use):
            try:
                if _old(_look(cache / name)[1], now):
                    out.append(cache / name)
            except OSError:
                continue
    return out


def _delete(folder: str, was: tuple, seen: dict[str, dict[str, tuple]]) -> None:
    """Deletes what _look saw, from the inside out, each thing only if it's still the same. Ends at anything new, changed or
    gone, and never goes through a link."""
    _folder(folder, was)
    inside = seen[folder]
    if set(os.listdir(folder)) != inside.keys():
        raise Keep(f"{folder} changed")
    for name, mark in inside.items():
        p = os.path.join(folder, name)
        if stat.S_ISDIR(mark[2]):
            _delete(p, mark, seen)
            continue
        s = _file(p, mark)
        try:
            os.unlink(p)
        except PermissionError:          # Windows doesn't delete a read-only file, such as those of git
            if s.st_nlink > 1:
                raise                    # its other name would change with it
            os.chmod(p, stat.S_IWRITE)
            os.unlink(p)
    _folder(folder, was)
    os.rmdir(folder)                     # refuses when something came into it meanwhile


def _give_back(away: Path, p: Path, was: tuple) -> None:
    """Its own name again, if it's still that folder and nothing else took the name."""
    if away == p or os.path.lexists(p):
        return
    try:
        _folder(away, was)
        os.rename(away, p)
    except OSError as e:                 # the next day it's looked at under the name it has
        errorlog.note(f"giving the scratch folder {p.name} its name back", e)


def _remove(away: Path, p: Path, was: tuple, seen: dict[str, dict[str, tuple]]) -> None:
    """Deletes what was set aside and checked. What's left when it has to stop gets its name back, in this thread: the business
    may be closing."""
    try:
        todo = [(str(away), was)]
        while todo:                      # quickly through the folders first, so that one with something new in it stays whole
            at, mark = todo.pop()
            _folder(at, mark, whole=True)
            todo += [(os.path.join(at, n), m) for n, m in seen[at].items() if stat.S_ISDIR(m[2])]
        _delete(str(away), was, seen)
    except BaseException:
        _give_back(away, p, was)
        raise


def _set_aside(org, p: Path, now: float) -> tuple[Path, tuple] | None:
    """Asks once more whether it may go, and renames it at once. Runs where the business runs, so nothing changes in between."""
    if _cache(org.root) != p.parent or not _may_go(p.name, _ended(org, now), _in_use(org, now)):
        return None
    s = os.lstat(p)
    if _link(s) or not stat.S_ISDIR(s.st_mode):
        return None
    away = p if p.name.lower().endswith(GOING) else p.with_name(p.name + GOING)
    if away != p:
        if os.path.lexists(away):
            return None
        os.rename(p, away)
    return away, _mark(s)


def _check(away: Path, was: tuple, now: float) -> tuple[int, dict[str, dict[str, tuple]]]:
    """Looks through what was set aside. Returns its size and all that is in it; raises when it isn't what it was."""
    _folder(away, was, whole=True)
    size, last, seen = _look(away)
    _folder(away, was, whole=True)
    if not _old(last, now):
        raise Keep(f"{away.name} changed")
    return size, seen


async def _clear(org, p: Path, now: float) -> int | None:
    """Deletes one folder and returns the bytes freed, or leaves it with its own name."""
    if not (aside := _set_aside(org, p, now)):
        return None
    away, was = aside
    try:
        size, seen = await asyncio.to_thread(_check, away, was, now)
        if _cache(org.root) != away.parent or not _may_go(away.name, _ended(org, now), _in_use(org, now)):
            raise Keep(f"{p.name} is needed again")       # looking through it can take a minute
    except BaseException:                                 # also when Workforce closes meanwhile
        _give_back(away, p, was)
        raise
    await asyncio.to_thread(_remove, away, p, was, seen)
    return size


async def clean(org, now: float | None = None) -> tuple[int, int]:
    """(folders deleted, bytes freed)"""
    now = now or time.time()
    n = freed = 0
    for p in await asyncio.to_thread(find, org.root, _ended(org, now), _in_use(org, now), now):
        try:
            size = await _clear(org, p, now)
            if size is not None:
                n, freed = n + 1, freed + size
        except Keep:
            continue
        except OSError as e:                # a program still uses it: another day
            errorlog.note(f"clearing the scratch folder {p.name}", e)
        await asyncio.sleep(0)
    if n:
        org.audit("system", "scratch_cleanup", "company", {"folders": n, "bytes": freed})
    if freed >= TELL_GB * 1e9:
        org._feed("system", f"Cleared {freed / 1e9:.1f} GB of scratch files from {n} finished task{'' if n == 1 else 's'}.", from_id="system")
    return n, freed


async def run_forever(org) -> None:
    await asyncio.sleep(FIRST_S)
    while True:
        try:
            if not org.cfg.get("mock_mode") and org.cfg.get("scratch_cleanup", True):
                await clean(org)
        except Exception as e:  # noqa: BLE001 - another day
            errorlog.note("clearing scratch files", e)
        await asyncio.sleep(EVERY_S)
