"""Moving all the businesses' files to another folder or drive, chosen by the owner.

Every business lives in one folder (Companies.base). A move copies it while the staff keep working; the next start copies
what changed since, checks the two match, keeps the old folder as <name>-old and leaves a link where it was, so old full
paths (Python environments, notes, shortcuts) still work. No setting changes. Any failure leaves the old place in use.
Moving back to where such a link is copies to <name>-new beside it, which takes the link's place at the switch.

Kept beside the folders, never inside them: <base>.move.json (a move under way), <new>.moving (marks our own copy, the only
thing a move ever deletes from) and <base>.old.json (the old copies the owner may delete)."""
from __future__ import annotations

import errno
import functools
import json
import os
import shutil
import stat
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import running
from .config import ROOT

SKIP = {"running.json", "running.lock", "running.tmp"}   # about the copy of Workforce that is open, not the businesses
MARKER = ".workforce-place"     # says these are the businesses, not an empty folder where a drive should be
READ_ONLY = ("The drive with your businesses can only be read. If you came from Windows, shut Windows down fully "
             "first.")
SLACK = 10 ** 9          # free space wanted beyond the files and a tenth more
WORKERS = 4
_guard = threading.Lock()
_jobs: dict[str, "_Job"] = {}
_sizes: dict[str, tuple[float, int]] = {}
_counting: set[str] = set()


class StorageError(Exception):
    pass


def base_of(cfg: dict) -> Path:
    """The same folder Companies uses, wherever links lead today."""
    return Path(cfg["workspace_root"]).resolve().parent


# ---------------------------------------------------------------------- files, without ever following a link
def _long(path) -> str:
    """Windows refuses paths over 260 characters unless they're written this way."""
    p = os.path.abspath(path)
    return "\\\\?\\" + p if os.name == "nt" and not p.startswith("\\\\") else p


def _is_link(path, st=None) -> bool:
    """A symlink or a Windows junction."""
    try:
        st = st or os.lstat(path)
    except OSError:
        return False
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", 0) == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", -1)


def _target(link: str) -> str:
    return os.readlink(link).removeprefix("\\\\?\\")


def _link(to: str, at: str) -> None:
    """A link to a folder that needs no special rights: a junction on Windows."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(to.removeprefix("\\\\?\\"), at)
    else:
        os.symlink(to, at, target_is_directory=True)


def _copy_link(src: str, dst: str, st: os.stat_result) -> None:
    """The same kind of link to the same target. One that points into the old folder still works, through the link left there."""
    if os.name == "nt" and st.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
        _link(os.readlink(src), dst)
    else:
        folder = bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_DIRECTORY) or os.path.isdir(src)
        os.symlink(os.readlink(src), dst, target_is_directory=folder)


def _unlink_dir(path: Path) -> None:
    """Remove a link to a folder, never what it points to (or the empty folder a link that failed leaves)."""
    os.unlink(path) if os.path.islink(path) else os.rmdir(path)


def _way_back(path: Path, base: Path) -> bool:
    """Is this a link to where the files are now, such as the one a move left where they were?"""
    try:
        return _is_link(path) and os.path.samefile(path, base)
    except OSError:
        return False


def _write_trouble(folder: Path) -> str:
    """"" when a file can be made here, "read-only" for a drive mounted that way, else "no"."""
    probe = folder / f".tmp-{uuid.uuid4().hex}"
    try:
        with open(probe, "xb"):
            pass
        probe.unlink()
    except OSError as e:
        return "read-only" if e.errno == errno.EROFS or getattr(e, "winerror", None) == 19 else "no"
    return ""


def missing(cfg: dict) -> str:
    """Why Workforce mustn't open, when the saved folder isn't there: it would start empty, as if everything were gone."""
    base = base_of(cfg)
    required = bool(cfg.get("require_existing_place")) and not cfg.get("mock_mode")
    if os.path.isdir(base):
        trouble = _write_trouble(base)
        if trouble == "read-only":
            return READ_ONLY
        if required and trouble:
            return ("Workforce can't write to the saved folder. Check the drive and folder permissions, then "
                    f"start Workforce again. Nothing was changed.\n\nFolder: {base}")
        if required and not (base / MARKER).is_file():
            return ("Check the drive and folder, then start Workforce again. Workforce looked for your businesses "
                    "but they aren't there. Nothing was changed. (To start new in this folder, set "
                    f"require_existing_place: false in config.yaml.)\n\nFolder: {base}")
        return ""
    move = _read(_beside(base, ".move.json"))
    if move.get("old") or move.get("from"):
        return "A move of your files was cut short. Close other programs that use them, then start Workforce again."
    there = Path(os.path.abspath(cfg["workspace_root"])).parent
    if not required and os.path.exists(base.anchor) and not any(_is_link(p) and not os.path.exists(p) for p in (there, *there.parents)):
        return ""     # not made yet: the first start
    return ("The saved folder is missing. Connect the drive or put the folder back, then start Workforce again. "
            f"Nothing was changed.\n\nFolder: {base}")


def _walk(top: str):
    """(relative path, "d", "f" or "l", stat) of everything inside, folders before what is in them. The stat comes with the
    folder's listing, which on Windows is many times quicker than asking about each file."""
    todo = [""]
    while todo:
        here = todo.pop()
        try:
            with os.scandir(os.path.join(top, here) if here else top) as it:
                entries = list(it)
        except FileNotFoundError:
            if not here:
                raise
            continue
        for entry in entries:
            if not here and entry.name in SKIP:
                continue
            rel = os.path.join(here, entry.name)
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if _is_link(None, st):
                yield rel, "l", st
            elif stat.S_ISDIR(st.st_mode):
                todo.append(rel)
                yield rel, "d", st
            elif stat.S_ISREG(st.st_mode):
                yield rel, "f", st


def _size(top) -> int:
    try:
        return sum(st.st_size for _, kind, st in _walk(_long(top)) if kind == "f")
    except OSError:
        return 0


def _remove(path: str) -> None:
    """Delete a file, folder or link. A link goes; what it points to stays. Read-only files (like git's) go too."""
    st = os.lstat(path)
    if stat.S_ISDIR(st.st_mode) and not _is_link(path, st):
        os.chmod(path, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
        for name in os.listdir(path):
            _remove(os.path.join(path, name))
        os.rmdir(path)
        return
    try:
        os.unlink(path)
    except PermissionError:
        if _is_link(path, st):
            raise
        os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
        os.unlink(path)


def _time_step(folder: str) -> int | None:
    """To how many nanoseconds the drive under this folder cuts a file's time: tried with a file. None when it's coarser than
    a microsecond (or can't be told), so two different versions of a file could carry the same time."""
    probe = os.path.join(folder, f".tmp-{uuid.uuid4().hex}")
    try:
        with open(probe, "wb"):
            pass
        kept = []
        for t in (1_600_000_000_123_456_789, 1_600_000_001_999_999_999):
            os.utime(probe, ns=(t, t))
            kept.append((t, os.stat(probe).st_mtime_ns))
    except OSError:
        return None
    finally:
        if os.path.exists(probe):
            os.unlink(probe)
    return next((step for step in (1, 100, 1000) if all(k == t - t % step for t, k in kept)), None)


def _step_between(src: str, dst: str) -> int | None:
    a, b = _time_step(os.path.dirname(src)), _time_step(os.path.dirname(dst))
    return max(a, b) if a and b else None


def _same(src: str, dst: str, size: int, mtime_ns: int, there: os.stat_result, step: int | None, doubt: bool = False) -> bool:
    """Is dst still a copy of src (with this size and time)? By size and the exact time, as far as both drives keep it.
    By contents too where they don't, or where there is doubt."""
    if size != there.st_size:
        return False
    if step:
        if there.st_mtime_ns != mtime_ns - mtime_ns % step:
            return False
        if not doubt:
            return True
    elif abs(mtime_ns - there.st_mtime_ns) > 2 * 10 ** 9:      # the coarsest a drive keeps
        return False
    with open(src, "rb") as a, open(dst, "rb") as b:
        while True:
            chunk = a.read(1 << 20)
            if b.read(len(chunk) or 1) != chunk:
                return False
            if not chunk:
                return True


@functools.cache
def _windows():
    """What _now needs of Windows, made once: it is called for every file."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):
        _fields_ = [(n, ctypes.c_longlong) for n in ("made", "read", "written", "changed")] + [("attributes", wintypes.DWORD)]

    class Standard(ctypes.Structure):
        _fields_ = [("allocated", ctypes.c_longlong), ("size", ctypes.c_longlong), ("links", wintypes.DWORD),
                    ("deleting", wintypes.BOOLEAN), ("folder", wintypes.BOOLEAN)]
    kernel = ctypes.WinDLL("kernel32")
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                   wintypes.DWORD, wintypes.HANDLE]
    kernel.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel, Basic, Standard, wintypes.HANDLE(-1).value, ctypes.byref, ctypes.sizeof


def _now(path: str) -> tuple[int, int, int | None]:
    """A file's size, time written and time changed, asked of the file itself (a folder's listing can lag behind). Programs
    can put back the time written, but not the time changed. None where that can't be told."""
    if os.name != "nt":
        st = os.lstat(path)
        return st.st_size, st.st_mtime_ns, st.st_ctime_ns
    kernel, Basic, Standard, none, byref, sizeof = _windows()     # Windows' st_ctime is when the file was made
    # to read attributes only, shared with everyone, an existing file, the link itself if it is one
    handle = kernel.CreateFileW(path, 0x80, 7, None, 3, 0x00200000, None)
    if handle != none:
        try:
            basic, standard = Basic(), Standard()
            if (kernel.GetFileInformationByHandleEx(handle, 0, byref(basic), sizeof(basic))
                    and kernel.GetFileInformationByHandleEx(handle, 1, byref(standard), sizeof(standard))):
                def ns(t: int) -> int:
                    return (t - 116_444_736_000_000_000) * 100      # Windows counts from 1601, in 100 ns
                return standard.size, ns(basic.written), ns(basic.changed) if basic.changed else None
        finally:
            kernel.CloseHandle(handle)
    st = os.lstat(path)
    return st.st_size, st.st_mtime_ns, None


def _since(changed: int | None, moment: int | None) -> bool:
    """May a file with this change time have changed since that moment? Yes too when either can't be told."""
    return changed is None or moment is None or changed >= moment - 2 * 10 ** 9


def _mirror(src: Path, dst: Path, strict: bool = False, job: "_Job | None" = None, recheck: bool = False,
            began: int | None = None, checked: int | None = None) -> None:
    """Make dst hold what src holds, copying only what differs (see _same: contents are read only where times are coarse).
    recheck: every file that looks copied is compared by contents too.
    strict: the last pass. Nothing should be open now, so any trouble counts; each file and its copy are asked about
    themselves, and they are compared by contents if the file changed since the copying began, or the copy since that check of
    every file began (all of them, if those weren't noted). Otherwise staff are still working, and a file that can't be read
    now is left for the last pass. A link that can't be made always fails the move."""
    src, dst = _long(src), _long(dst)
    stop = job.stop if job else threading.Event()
    step = _step_between(src, dst)
    want = {rel: (kind, st) for rel, kind, st in _walk(src)}
    have = {}
    for rel, kind, st in list(_walk(dst)):
        if rel in want and want[rel][0] == kind:
            have[rel] = st
        elif os.path.lexists(os.path.join(dst, rel)):
            _remove(os.path.join(dst, rel))
    files = []
    for rel, (kind, st) in want.items():
        if stop.is_set():
            return
        s, d, there = os.path.join(src, rel), os.path.join(dst, rel), have.get(rel)
        if kind == "f":
            if not strict and not recheck and step and there and _same(s, d, st.st_size, st.st_mtime_ns, there, step):
                if job:
                    job.add(st.st_size)
            else:
                files.append((s, d, st, there))
            continue
        try:
            if kind == "d":
                if not there:
                    os.makedirs(d, exist_ok=True)
            elif not there or _target(d) != _target(s):
                if there:
                    _remove(d)
                _copy_link(s, d, st)
        except OSError as e:
            if not os.path.lexists(s) and not strict:
                continue          # gone since it was listed
            if kind == "l":
                raise StorageError(f"A link in your files couldn't be made there ({os.path.basename(rel)}).") from e
            if strict:
                raise

    def one(item) -> None:
        s, d, st, there = item
        if stop.is_set():
            return
        try:
            same = False
            if there and strict:
                size, mtime, changed = _now(s)
                doubt = _since(changed, began) or _since(_now(d)[2], checked)
                same = _same(s, d, size, mtime, there, step, doubt)
            elif there and (recheck or not step):
                same = _same(s, d, st.st_size, st.st_mtime_ns, there, step, recheck)
            if not same:
                if there:
                    _remove(d)
                before = os.stat(s)
                shutil.copy2(s, d)
                os.utime(d, ns=(before.st_atime_ns, before.st_mtime_ns))   # changed while copied: copied again later
        except OSError as e:
            if strict or e.errno == errno.ENOSPC or getattr(e, "winerror", 0) in (39, 112):   # the drive is full
                raise
        if job and not recheck:       # the check comes after everything has been counted as copied
            job.add(st.st_size)

    pool = ThreadPoolExecutor(WORKERS)
    try:
        for f in [pool.submit(one, item) for item in files]:
            f.result()
    finally:
        pool.shutdown(cancel_futures=True)


def _differs(src: Path, dst: Path) -> bool:
    """Do the two folders differ in names, files (see _same) or where links lead?"""
    src, dst = _long(src), _long(dst)
    step = _step_between(src, dst)
    a, b = ({rel: (kind, st) for rel, kind, st in _walk(top)} for top in (src, dst))
    if a.keys() != b.keys():
        return True
    for rel, (kind, st) in a.items():
        there_kind, there = b[rel]
        s, d = os.path.join(src, rel), os.path.join(dst, rel)
        if kind != there_kind or kind == "l" and _target(s) != _target(d):
            return True
        if kind == "f" and not _same(s, d, st.st_size, st.st_mtime_ns, there, step):
            st, there = os.lstat(s), os.lstat(d)         # a listing can lag behind: ask the files before saying so
            if not _same(s, d, st.st_size, st.st_mtime_ns, there, step):
                return True
    return False


# ---------------------------------------------------------------------- what is remembered beside the folders
def _beside(folder: Path, suffix: str) -> Path:
    return folder.with_name(folder.name + suffix)


def _read(file: Path) -> dict:
    try:
        d = json.loads(file.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(file: Path, data: dict) -> None:
    tmp = _beside(file, ".tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, file)


def _ours(target: Path, base: Path) -> bool:
    """Is this our own copy of this folder? Only then may a move write over it or delete from it."""
    return _read(_beside(target, ".moving")).get("from") == str(base) and not _is_link(target)


def _old_paths(base: Path) -> list[str]:
    return [p for p in _read(_beside(base, ".old.json")).get("paths", []) if os.path.isdir(p) and not _is_link(p)]


def _keep_old(base: Path, paths: list[str]) -> None:
    file = _beside(base, ".old.json")
    if paths:
        _write(file, {"paths": paths})
    else:
        file.unlink(missing_ok=True)


# ---------------------------------------------------------------------- may it go there?
def _drive_type(path: str) -> int:
    """Windows' kind of drive: 1 missing, 2 removable, 3 fixed, 4 network. Elsewhere there is no simple way to ask."""
    if os.name != "nt":
        return 3
    import ctypes
    return ctypes.windll.kernel32.GetDriveTypeW(os.path.splitdrive(os.path.abspath(path))[0] + "\\")


def _place_problem(path: str) -> str:
    if path.startswith(("\\\\", "//")):
        return "Choose a drive in this computer, not a network folder."
    kind = _drive_type(path)
    if kind == 3:
        return ""
    return {1: "That drive isn't there.", 4: "Choose a drive in this computer, not a network drive."}.get(
        kind, "Choose a drive that stays in this computer, not a removable one.")


def _writable(folder: Path) -> bool:
    """Try it: a file in a folder that's there, or a new folder in the nearest one that is."""
    there = folder
    while not there.exists() and there.parent != there:
        there = there.parent
    probe = there / f".tmp-{uuid.uuid4().hex}"
    try:
        if there == folder:
            probe.write_bytes(b"ok")
            probe.unlink()
        else:
            probe.mkdir()
            probe.rmdir()
        return True
    except OSError:
        return False


def _holds_links(folder: Path) -> bool:
    """Try it: drives formatted as exFAT or FAT32 can't hold the links a business's files may have."""
    there = folder
    while not there.exists() and there.parent != there:
        there = there.parent
    probe = there / f".tmp-{uuid.uuid4().hex}"
    try:
        probe.mkdir()
        _link(str(probe), str(probe / "link"))
        return True
    except OSError:
        return False
    finally:
        if probe.exists():
            _remove(str(probe))


def _within(a: Path, b: Path) -> bool:
    """Is a the folder b, or inside it?"""
    for p in (a, *a.parents):
        try:
            if p == b or os.path.samefile(p, b):
                return True
        except OSError:
            pass
    return False


def _filled(folder: Path) -> bool:
    try:
        return folder.is_dir() and any(folder.iterdir())
    except OSError:
        return True


def _relation(target: Path, base: Path) -> str:
    """Why these two folders can't be the old and the new place, if they can't."""
    if _within(target, base):
        return "Your files are already there." if _within(base, target) else "Choose a folder outside the one your files are in now."
    return "Your files are inside that folder now. Choose another one." if _within(base, target) else ""


def check(base: Path, wanted: str, demo: bool = False) -> dict:
    """Can the files move to what the owner picked? path: the folder that would really be used."""
    out = {"ok": False, "why": "", "path": "", "free_bytes": None, "needs_bytes": None}

    def no(why: str) -> dict:
        return {**out, "why": why}
    wanted = (wanted or "").strip().strip('"')
    if demo:
        return no("The demo can't move files.")
    if base.parent == base or _within(ROOT.resolve(), base) or _within(Path.home().resolve(), base):
        return no("These files share a folder with other things, so they can't be moved from here.")
    if not wanted:
        return no("Choose a folder.")
    picked = Path(os.path.expanduser(wanted))
    if wanted.startswith(("\\\\", "//")):
        return no(_place_problem(wanted))
    if not picked.is_absolute():
        return no("Give the full path of a folder.")
    try:
        real = picked.resolve()
        why = _place_problem(str(picked)) or _place_problem(str(real))
        if why:
            return no(why)
        if _way_back(picked, base):
            target = picked.parent.resolve() / picked.name
        elif _within(real, base):
            return no(_relation(real, base))
        else:   # a whole drive, or a folder with other things in it: our own folder inside it
            sub = real.parent == real or (not _ours(real, base) and (_filled(real) or not _writable(real.parent)))
            target = real / "Workforce" / "workspaces" if sub else real
            if not _way_back(target, base):
                target = target.resolve()
        back = _way_back(target, base)
        into = _beside(target, "-new") if back else target     # where the copy is made
        out["path"] = str(target)
        why = _relation(into, base)
        if why:
            return no(why)
        if any(_within(target, Path(p)) for p in _old_paths(base)):
            return no("That's inside the old copy of your files. Choose another folder.")
        if into.exists() and not into.is_dir():
            return no("That's a file, not a folder.")
        if _filled(into) and not _ours(into, base):
            return no(f"There's already a folder called {into.name} beside it. Rename that one first." if back
                      else "That folder already has files in it. Choose another one.")
        if not _writable(into) or not _writable(base.parent) or (back and not _writable(target.parent)):
            return no("Workforce can't write there.")
        if not _holds_links(into):
            return no("That drive can't hold the links your files need (exFAT and FAT32 drives can't). Choose another one.")
        there = into
        while not there.exists():
            there = there.parent
        out["free_bytes"] = shutil.disk_usage(there).free
    except OSError:
        return no("Workforce can't use that folder.")
    size = _size(base)
    out["needs_bytes"] = max(0, size + size // 10 - (_size(into) if _ours(into, base) else 0)) + SLACK
    if out["free_bytes"] < out["needs_bytes"]:
        return no("There isn't enough free space there.")
    return {**out, "ok": True}


# ---------------------------------------------------------------------- the first copy, while staff work
class _Job:
    def __init__(self):
        self.stop, self.lock = threading.Event(), threading.Lock()
        self.done = self.total = 0
        self.thread: threading.Thread | None = None

    def add(self, n: int) -> None:
        with self.lock:
            self.done += n


def _reason(e: Exception) -> str:
    """One plain sentence for the owner."""
    if isinstance(e, StorageError):
        return str(e)
    if isinstance(e, OSError):
        if e.errno == errno.ENOSPC or getattr(e, "winerror", 0) in (39, 112):
            return "The new drive is full."
        name = f" ({os.path.basename(e.filename)})" if isinstance(e.filename, str) else ""
        if isinstance(e, PermissionError) or getattr(e, "winerror", 0) == 32:
            return f"A file is open in another program or can't be reached{name}. Close other programs and try again."
        return f"A file couldn't be copied{name}."
    return "Something went wrong while moving the files."


def _copy(base: Path, job: _Job) -> None:
    pending = _beside(base, ".move.json")
    move = _read(pending)
    try:
        job.total = _size(base)
        _mirror(base, Path(move["to"]), job=job)
        if not job.stop.is_set():       # then every file once more, by contents, while the staff can still work
            job.done = job.total
            move = {**move, "checked": time.time_ns()}
            _write(pending, {**move, "total": job.total})
            _mirror(base, Path(move["to"]), job=job, recheck=True)
        if job.stop.is_set():
            return       # cancelled, or Workforce is closing and will carry on next time
        _write(pending, {**move, "state": "ready", "total": job.total, "error": ""})
    except Exception as e:  # noqa: BLE001 - the owner is told; the old place is untouched
        print(f"Copying your files: {type(e).__name__}: {e}")
        if not job.stop.is_set():
            _write(pending, {**move, "state": "failed", "total": job.total, "error": _reason(e)})


def _run(base: Path) -> None:
    job = _jobs[str(base)] = _Job()
    job.thread = threading.Thread(target=_copy, args=(base, job), daemon=True, name="moving-files")
    job.thread.start()


def _copying(base: Path) -> bool:
    job = _jobs.get(str(base))
    return bool(job and job.thread and job.thread.is_alive())


def start(base: Path, wanted: str, demo: bool = False) -> None:
    with _guard:
        if _copying(base):
            raise StorageError("Your files are already being copied.")
        found = check(base, wanted, demo)
        if not found["ok"]:
            raise StorageError(found["why"])
        target = Path(found["path"])
        back = _way_back(target, base)
        into = _beside(target, "-new") if back else target
        move = _read(_beside(base, ".move.json"))
        if move and move.get("to") != str(into):
            _discard(base)
        try:
            marker = _read(_beside(into, ".moving"))
            existed = marker.get("existed", into.exists())
            began = marker.get("began") if marker else time.time_ns()   # when anything was first copied there
            into.parent.mkdir(parents=True, exist_ok=True)
            _write(_beside(into, ".moving"), {"from": str(base), "existed": existed, "began": began})
            into.mkdir(exist_ok=True)
            _write(_beside(base, ".move.json"), {"to": str(into), "state": "copying", "total": 0, "error": "", "began": began,
                                                 **({"back": str(target)} if back else {})})
        except OSError as e:
            raise StorageError("Workforce can't write there.") from e
        _run(base)


def resume(base: Path) -> None:
    """Workforce was closed while copying: start again (what is already there isn't copied twice)."""
    with _guard:
        pending = _beside(base, ".move.json")
        move = _read(pending)
        if move.get("state") != "copying" or _copying(base):
            return
        if _ours(Path(move["to"]), base) and os.path.isdir(move["to"]):
            _run(base)
        else:
            _write(pending, {**move, "state": "failed", "error": "The new folder isn't there any more."})


def stop() -> None:
    """Workforce is closing: the copy stops soon and carries on at the next start."""
    for job in list(_jobs.values()):
        job.stop.set()


def _discard(base: Path) -> None:
    """Forget the move and remove our own partial copy, never anything else."""
    pending = _beside(base, ".move.json")
    move = _read(pending)
    target = Path(move["to"]) if move.get("to") else None
    if target and _ours(target, base) and not _relation(target, base):
        marker = _beside(target, ".moving")
        try:
            if target.is_dir():
                for name in os.listdir(_long(target)):
                    _remove(os.path.join(_long(target), name))
                if not _read(marker).get("existed"):
                    target.rmdir()
            marker.unlink()
        except OSError as e:
            print(f"Couldn't remove all of the unfinished copy in {target}: {e}")   # still marked, so still ours
    pending.unlink(missing_ok=True)


def cancel(base: Path) -> None:
    with _guard:
        job = _jobs.pop(str(base), None)
        if job:
            job.stop.set()
            job.thread.join()
        _discard(base)


# ---------------------------------------------------------------------- finishing, at the next start
def finish(base: Path) -> None:
    """Call before any business is loaded: copy what changed, check it, and switch over. Never stops Workforce starting."""
    pending = _beside(base, ".move.json")
    if not pending.exists():
        return
    try:
        source = _read(pending).get("from")     # stopped partway through a move back: its notes are beside the other folder
        if source:
            if not _beside(Path(source), ".move.json").exists():
                return pending.unlink()
            base = Path(source)
            pending = _beside(base, ".move.json")
        while (fd := running._lock(_beside(base, ".move.lock"))) is None:
            time.sleep(0.5)          # another start of Workforce is doing this right now
        try:
            _finish(base, pending)
        finally:
            running.release(fd)
    except Exception as e:  # noqa: BLE001
        print(f"Moving your files: {type(e).__name__}: {e}")


def _put_back(base: Path, move: dict) -> None:
    """Undo a switch that failed or was cut short: the old folder under its name again, and for a move back the link
    where it was. Does nothing for what never happened."""
    old = move.get("old")
    if old and os.path.isdir(old) and (_is_link(base) or not _filled(base)):
        if os.path.lexists(base):
            _unlink_dir(base)
        os.rename(old, base)
    if move.get("back"):
        back, copy = Path(move["back"]), Path(move["to"])
        if back.is_dir() and not _is_link(back) and not os.path.lexists(copy) and _ours(copy, base):
            os.rename(back, copy)          # the copy, not yet in use: beside the old place again
        if not os.path.lexists(back) and base.is_dir():
            _link(str(base), str(back))
        if _is_link(back):
            _beside(back, ".move.json").unlink(missing_ok=True)


def _tidy(base: Path, pending: Path, move: dict) -> None:
    """The switch is made: forget the move."""
    _beside(Path(move["to"]), ".moving").unlink(missing_ok=True)
    _beside(base, ".old.json").unlink(missing_ok=True)
    if move.get("back"):
        _beside(Path(move["back"]), ".move.json").unlink(missing_ok=True)
    pending.unlink(missing_ok=True)


def _rename(base: Path, old: Path) -> None:
    """Windows refuses while any program stands in the folder. One that is just closing gets a few seconds."""
    for left in range(9, -1, -1):
        try:
            return os.rename(base, old)
        except PermissionError as e:
            if not left:
                raise StorageError("Another program is using a folder of your businesses. Close File Explorer windows, games "
                                   "and command windows that are open in it, then try again.") from e
            time.sleep(1)


def _finish(base: Path, pending: Path) -> None:
    move = _read(pending)
    back = Path(move["back"]) if move.get("back") else None
    if back and not _is_link(back) and _way_back(base, back):
        return _tidy(base, pending, move)          # stopped after the switch: only forgetting it was left
    _put_back(base, move)
    if move.get("state") != "ready":
        return

    def failed(e: Exception) -> None:
        print(f"Your files weren't moved: {type(e).__name__}: {e}")
        _write(pending, {**_read(pending), "state": "failed", "error": _reason(e)})
    old = Path(move["old"]) if move.get("old") else None
    if old and old.is_dir() and not _is_link(base):
        return failed(StorageError(f"Your files may be in {old}. Nothing was changed."))
    if not base.is_dir():
        return failed(StorageError("The folder with your files isn't there."))
    lock = running._lock(base / "running.lock")
    if lock is None:
        return       # Workforce is open on these files: finished the next time it starts
    running.release(lock)
    target = Path(move["to"])
    final = back or target
    before = _old_paths(base)
    try:
        if not (_ours(target, base) and target.is_dir()) or _relation(target, base):
            raise StorageError("The new folder isn't there any more.")
        if back and not _way_back(back, base):
            raise StorageError("The old place no longer leads to your files.")
        print("Finishing the move of your files...")
        _mirror(base, target, strict=True, began=move.get("began"), checked=move.get("checked"))
        if _differs(base, target):
            raise StorageError("The copy didn't match your files.")
        old, n = _beside(base, "-old"), 2
        while os.path.lexists(old):
            old, n = _beside(base, f"-old-{n}"), n + 1
        move = {**move, "old": str(old)}
        _write(pending, move)
        _keep_old(final, [*before, str(old)])      # before the switch, so it's known even if stopped right after
        if back:
            _write(_beside(back, ".move.json"), {"from": str(base)})
        _rename(base, old)
        if back:
            _unlink_dir(back)                      # only the link: the files it led to are now in <name>-old
            os.rename(target, back)
        _link(str(final), str(base))
        for name in ("companies.json", "companies.demo.json"):
            if (old / name).exists() and (base / name).read_bytes() != (old / name).read_bytes():
                raise StorageError("The list of businesses couldn't be read from the new place.")
        os.listdir(base)
    except Exception as e:  # noqa: BLE001 - whatever it was, carry on from the old place
        _put_back(base, move)
        _keep_old(final, [])
        return failed(e)
    _tidy(base, pending, move)


# ---------------------------------------------------------------------- the old copy
def delete_old(base: Path, path: str) -> None:
    """Delete the old copy the owner was shown, and nothing else."""
    with _guard:
        paths = _old_paths(base)
        if not paths or path != paths[-1]:
            raise StorageError("That isn't the old copy, so nothing was deleted.")
        old = Path(path)
        if _is_link(old) or not base.is_dir() or _within(base, old) or _within(old, base):
            raise StorageError("Your files are still in use there, so nothing was deleted.")
        try:
            _remove(_long(old))
        except OSError as e:
            raise StorageError("Some files couldn't be deleted. Close other programs and try again.") from e
        _keep_old(base, paths[:-1])


# ---------------------------------------------------------------------- what Setup and Settings show
def _counted(path: str) -> int | None:
    """A folder's size, counted in the background and kept for a minute. None until the first count is done."""
    then, size = _sizes.get(path, (0.0, None))
    if (size is None or time.monotonic() - then > 60) and path not in _counting:
        _counting.add(path)

        def count() -> None:
            try:
                _sizes[path] = (time.monotonic(), _size(path))
            finally:
                _counting.discard(path)
        threading.Thread(target=count, daemon=True).start()
    return size


def drives() -> list[dict]:
    """The drives in this computer the files could go on."""
    if os.name == "nt":
        found = [f"{c}:\\" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" if _drive_type(f"{c}:\\") == 3]
    else:
        mounted = [p for pat in ("Volumes/*", "mnt/*", "media/*", "media/*/*") for p in Path("/").glob(pat)]
        found = [str(Path.home()), *(str(p) for p in mounted if os.path.ismount(p))]
    out = []
    for path in found:
        try:
            use = shutil.disk_usage(path)
        except OSError:
            continue
        label = ""
        if os.name == "nt":
            import ctypes
            name = ctypes.create_unicode_buffer(261)
            if ctypes.windll.kernel32.GetVolumeInformationW(path, name, 261, None, None, None, None, 0):
                label = name.value
        else:
            label = "Home" if path == str(Path.home()) else os.path.basename(path)
        out.append({"path": path, "label": label, "free_bytes": use.free, "total_bytes": use.total})
    return out


def view(base: Path) -> dict:
    move = _read(_beside(base, ".move.json"))
    shown = None
    if move:
        job, total = _jobs.get(str(base)), move.get("total", 0)
        busy = job and move.get("state") == "copying"
        shown = {"to": move.get("back") or move.get("to", ""), "state": move.get("state", ""), "error": move.get("error", ""),
                 "done_bytes": min(job.done, job.total) if busy else total if move.get("state") == "ready" else 0,
                 "total_bytes": job.total if busy else total}
    old = _old_paths(base)
    try:
        free = shutil.disk_usage(base).free
    except OSError:
        free = None
    return {"path": str(base), "size_bytes": _counted(str(base)), "free_bytes": free, "drives": drives(), "move": shown,
            "old_copy": {"path": old[-1], "size_bytes": _counted(old[-1])} if old else None}
