"""Automatic backups of every business into a folder the owner chooses. Off until one is chosen; nothing is uploaded.

<folder>/Workforce backups/<business id>/ holds the newest KEEP state-YYYY-MM-DD.zip files (Workforce's own state),
info.json and a git bundle of the business's history: files.bundle, plus files-<version>.bundle whenever the history
was started afresh or rewritten, each kept while a zip needs it. Without a history, the zips hold the files too.

Left out: anything under ~/.workforce (saved keys, passwords, private table values), files with secret-looking names,
and a repository's own settings. The business's own files are copied as they are, old versions included: a key typed
into one is in the backup, so the folder should be kept private.

Restoring always makes a new, paused business, with its email turned off: no existing one is replaced or changed.
"""
from __future__ import annotations

import asyncio
import copy
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import uuid
import zipfile
import zlib
from pathlib import Path

import yaml

from . import __version__, errorlog, history, tables, templates
from .companies import NAME_MAX, Companies, _unlock
from .config import ROOT
from .org import Org
from .search import _is_link
from .secrets import redact

SETTINGS = "backup.yaml"            # next to config.yaml
TOP = "Workforce backups"
BUNDLE, INFO, MANIFEST = "files.bundle", "info.json", "backup.json"
KEEP = 7                            # zips kept, unless the owner picks another number
DAY = 24 * 3600
EVERY = {"day": DAY, "week": 7 * DAY}
CHECK_S = 600                       # how often to look for businesses that are due
MAX_LOG = 20 * 1024 ** 2            # a log or an imported upload over this is left out
MAX_UNPACKED = 20 * 1024 ** 3
MAX_ENTRIES = 200_000
STATE_SKIP = {"trash", "resume"}    # the "Recently deleted" bin, and conversations kept over a restart
NOISE = ("audit.jsonl", "events-recent")       # these changing alone is no reason to back up again
ZIP_NAME = re.compile(r"state-\d{4}-\d{2}-\d{2}\.zip")
BUNDLE_NAME = re.compile(r"files(-[0-9a-f]{16})?\.bundle")

MISSING = "The backup folder can't be found. If it's on a removable drive, plug it in. Workforce tries again later."
SAME_DRIVE = "This folder is on the same drive as Workforce, so a broken drive would take both."
DAMAGED = "This backup is damaged, so nothing was restored."
UNSAFE = "This backup holds an unsafe path or a link, so nothing was restored."


class BackupError(Exception):
    pass


def _plain(e: Exception) -> str:
    if isinstance(e, BackupError):
        return str(e)
    if isinstance(e, OSError) and e.errno == errno.ENOSPC:
        return "The backup drive is full."
    if isinstance(e, PermissionError):
        return "Workforce isn't allowed to read or write a file, or it's open in another program."
    if isinstance(e, OSError):
        return f"Couldn't back up: {e.strerror or e}."
    return f"Couldn't back up: {redact(str(e))[:200]}"


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _state(cfg: dict, data: bytes) -> dict | None:
    """A business's saved state, or None when no business could open with it: it's opened the way Workforce does, in an
    empty folder where nothing runs. A new backup and a restore both ask this, so nothing that can't be restored ever
    replaces a copy that can."""
    try:
        state = json.loads(data)
        with tempfile.TemporaryDirectory(prefix="workforce-check-", ignore_cleanup_errors=True) as folder:
            org = Org(copy.deepcopy(cfg), root=folder)
            (org.meta / "state.json").write_bytes(data)
            org.load_state()
            return state if any(a.alive for a in org.agents.values()) else None
    except OSError:
        raise                   # a full or locked drive says nothing about the backup
    except Exception as e:           # noqa: BLE001 - whatever is wrong with it, a business wouldn't open either
        errorlog.note("checking a backup", e)
        return None


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _zips(folder: Path) -> list[Path]:
    """The dated zips of one business's backup, newest first."""
    return sorted((p for p in folder.glob("state-*.zip") if ZIP_NAME.fullmatch(p.name)), reverse=True)


def _manifest(packed: Path) -> dict | None:
    """What a zip says it is, or None when it can't be read."""
    try:
        with zipfile.ZipFile(packed) as z:
            data = json.loads(z.read(MANIFEST))
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError):
        return None
    return data if isinstance(data, dict) else None


def _bundle_of(manifest: dict) -> str:
    """The bundle a zip's files are in ("" when they're in the zip itself)."""
    if manifest.get("files") != "bundle":
        return ""
    name = str(manifest.get("bundle"))
    return name if BUNDLE_NAME.fullmatch(name) else BUNDLE


def _bundle_for(root: Path, dest: Path, old: dict, head: str) -> str:
    """The bundle to write `head` to: the last one only if the new history still holds all it did, so that every zip
    that names it can still be restored. A history started afresh or rewritten gets a bundle of its own."""
    last, was = str(old.get("bundle")), str(old.get("head"))
    if (BUNDLE_NAME.fullmatch(last) and re.fullmatch(r"[0-9a-f]{40,64}", was)
            and history._git(root, "--no-replace-objects", "merge-base", "--is-ancestor", was, head,
                             ok=None).returncode == 0):
        return last
    return f"files-{head[:16]}.bundle" if (dest / BUNDLE).exists() else BUNDLE


def _prune(dest: Path, new: Path, bundle: str, keep: int) -> None:
    """Keep the newest `keep` zips, and every bundle one of them needs."""
    zips = _zips(dest)
    if new not in zips:
        return                      # the folder can't be listed properly: remove nothing
    for extra in zips[keep:]:
        extra.unlink(missing_ok=True)
    manifests = [_manifest(z) for z in zips[:keep]]
    if None in manifests:
        return                      # can't tell what a damaged zip needs
    needed = {bundle, *(_bundle_of(m) for m in manifests)}
    for p in dest.glob("files*.bundle"):
        if BUNDLE_NAME.fullmatch(p.name) and p.name not in needed:
            p.unlink(missing_ok=True)


# --------------------------------------------------------------------------- what goes in
def _raise(e: OSError) -> None:
    if not isinstance(e, FileNotFoundError):      # removed while we were looking
        raise e


def _walk(top: Path):
    """os.walk that doesn't pass over a folder it can't read: a backup missing it would replace a good one."""
    return os.walk(top, onerror=_raise)


def _masked(data: bytes) -> bytes | None:
    """A table file safe to copy: in a table with private columns, only cells of its other columns stay readable (a file
    from an older version, or a damaged one, may still hold private values). None when it can't be read as a table."""
    def key(name) -> str:
        return " ".join(str(name).split()).lower()

    try:
        raw = json.loads(data.decode("utf-8"))
        table = tables.normalize(raw)
        if table is None:
            return None
        columns = [c for c in raw.get("columns") or [] if isinstance(c, dict)]
        private = {key(c.get("name")) for c in columns if c.get("private")}
        private |= {key(c["name"]) for c in table["columns"] if c.get("private")}
        if not private:
            return data
        public = {key(c.get("name")) for c in columns} - private
        rows = []
        for r in raw.get("rows") or []:
            if not isinstance(r, dict) or not isinstance(r.get("values"), dict):
                continue            # nothing says which of it is private
            row = {k: r[k] for k in ("id", "created_ts", "updated_ts", "created_by", "updated_by")
                   if isinstance(r.get(k), (str, int, float))}
            row["values"] = {k: v if key(k) in public else tables.MASK for k, v in r["values"].items() if v is not None}
            rows.append(row)
        kept = {k: raw[k] for k in ("id", "slug", "name", "description", "columns", "created_ts", "updated_ts", "by")
                if k in raw}
        return json.dumps({**kept, "rows": rows}, ensure_ascii=False).encode("utf-8")
    except Exception as e:       # noqa: BLE001 - whatever is wrong with it, the raw file is never the answer
        errorlog.note("copying a table for a backup", e)
        return None


def _state_files(root: Path) -> list[tuple[str, bytes]]:
    """Workforce's own files of one business, secrets redacted: [(path under .workforce, content)]."""
    meta, out = root / ".workforce", []
    for here, dirs, names in _walk(meta):
        dirs[:] = sorted(d for d in dirs if d not in STATE_SKIP and not d.startswith("newgit-")
                         and not _is_link(Path(here) / d))
        for name in sorted(names):
            p = Path(here) / name
            rel = p.relative_to(meta).as_posix()
            table = rel.startswith("tables/")
            if _is_link(p) or name.endswith(".tmp") or not table and templates.SECRET_FILE.search(rel):
                continue
            capped = name.endswith((".jsonl", ".log")) or rel.startswith("imports/")
            try:
                if capped and p.stat().st_size > MAX_LOG:
                    continue
                data = p.read_bytes()
            except FileNotFoundError:
                continue          # replaced or removed while we were looking
            if table:
                data = _masked(data)
                if data is None:
                    continue
            try:
                data = redact(data.decode("utf-8")).encode("utf-8")
            except UnicodeDecodeError:
                pass
            out.append((rel, data))
    return out


def _work_files(root: Path) -> list[str]:
    """The business's own files, by the history's rules for what is never saved (used when there's no history)."""
    out = []
    for here, dirs, names in _walk(root):
        dirs[:] = sorted(d for d in dirs if d.lower() not in history.SKIP_DIRS and not _is_link(Path(here) / d))
        for name in sorted(names):
            p = Path(here) / name
            rel = p.relative_to(root).as_posix()
            if not (name.startswith((".workforce", ".upload-", ".edit-")) or history._private(rel) or _is_link(p)):
                out.append(rel)
    return out


def _left_out(root: Path, head: str) -> dict:
    """How much of the business's own files the history doesn't hold (too big, git-ignored or unreadable)."""
    names = history._git(root, "ls-tree", "-r", "-z", "--name-only", head).stdout.split(b"\0")
    kept = {os.path.normcase(os.fsdecode(n)) for n in names}
    left = [rel for rel in _work_files(root) if os.path.normcase(rel) not in kept]
    return {"files": len(left), "size": sum(_size(root / rel) for rel in left)}


def _write_info(path: Path, info: dict) -> None:
    tmp = path.with_name(f".tmp-{uuid.uuid4().hex}.json")
    try:
        tmp.write_text(json.dumps(info, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _head(cfg: dict, root: Path) -> str:
    """The version to bundle, saving what changed first. "" when the files have to go in the zip instead."""
    if history.off_reason(cfg, root):
        return ""
    try:
        history._commit(cfg, root, "Saved for a backup", history.NAME, "")
        head = history._git(root, "rev-parse", "HEAD").stdout.decode().strip()
        names = history._git(root, "log", "-m", "-z", "--no-renames", "--format=", "--name-only", head).stdout
    except (history.HistoryError, OSError):
        return ""
    # Someone committed a private file by hand: a bundle would carry it, the zip leaves it out.
    return "" if any(history._private(os.fsdecode(n).strip("\n")) for n in names.split(b"\0") if n.strip()) else head


def write_backup(cfg: dict, business: dict, root: Path, dest: Path, keep: int = KEEP) -> dict | None:
    """Back one business up into dest. -> its new info.json, or None when nothing changed since the last one."""
    if not (root / ".workforce" / "state.json").is_file():
        raise BackupError("This business's saved state is missing, so it wasn't backed up.")
    head = _head(cfg, root)
    state = _state_files(root)
    files = [] if head else _work_files(root)
    left_out = _left_out(root, head) if head else {"files": 0, "size": 0}     # without a history, all go in the zip
    seen = hashlib.sha256(f"{business['name']}\0{head}".encode())
    for rel, data in state:
        if not rel.startswith(NOISE):
            seen.update(f"\0{rel}\0".encode() + hashlib.sha256(data).digest())
    for rel in files:
        st = (root / rel).stat()
        seen.update(f"\0{rel}\0{st.st_size}\0{st.st_mtime_ns}".encode())
    for left in dest.glob(".tmp-*"):
        try:
            left.unlink()
        except OSError:
            pass        # a git that outlived a quit still has it: next time
    old = _json(dest / INFO)
    if (old.get("fingerprint") == seen.hexdigest() and _zips(dest)
            and (not head or (dest / str(old.get("bundle"))).is_file())):
        if old.get("left_out") != left_out:
            _write_info(dest / INFO, {**old, "left_out": left_out})    # nothing to copy again, but the owner should know
        return None
    now = time.time()
    name = _bundle_for(root, dest, old, head) if head else ""
    manifest = {"id": business["id"], "name": business["name"], "ts": now, "head": head,
                "files": "bundle" if head else "zip", "bundle": name, "version": __version__}
    dest.mkdir(exist_ok=True)
    tag = f".tmp-{uuid.uuid4().hex}"
    bundle, packed = dest / f"{tag}.bundle", dest / f"{tag}.zip"
    try:
        if head:
            # Without the threshold git spends minutes looking for likenesses between big pictures and videos.
            history._git(root, "-c", "core.bigFileThreshold=4m", "bundle", "create", str(bundle), "HEAD")
            history._git(root, "bundle", "verify", str(bundle))
        with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as z:
            z.writestr(MANIFEST, json.dumps(manifest))
            for rel, data in state:
                z.writestr(f"state/{rel}", data)
            for rel in files:
                z.write(root / rel, f"files/{rel}")
        with zipfile.ZipFile(packed) as z:
            saved = "state/state.json" in z.namelist() and not z.testzip() and _state(cfg, z.read("state/state.json"))
        if not saved:
            raise BackupError("The new backup didn't read back correctly, so the previous one was kept.")
        sizes = {"bundle": _size(bundle), "state": _size(packed)}
        # Everything is written and checked: only now does anything replace a good copy.
        if head:
            os.replace(bundle, dest / name)
        target = dest / f"state-{time.strftime('%Y-%m-%d', time.localtime(now))}.zip"
        os.replace(packed, target)
        info = {**manifest, "created": business.get("created"), "sizes": sizes, "left_out": left_out,
                "fingerprint": seen.hexdigest()}
        _write_info(dest / INFO, info)
    finally:
        for p in (bundle, packed):
            p.unlink(missing_ok=True)
    _prune(dest, target, name, keep)
    return info


# --------------------------------------------------------------------------- restoring
def _remove(folder: Path) -> None:
    """A half-made restore, git's read-only files included."""
    if folder.exists():
        shutil.rmtree(folder, **{"onexc" if sys.version_info >= (3, 12) else "onerror": _unlock})


def _unpack(cfg: dict, packed: Path, stage: Path) -> dict:
    """Check a backup zip whole, then unpack it into the empty folder `stage`. -> its manifest."""
    try:
        with zipfile.ZipFile(packed) as z:
            infos = z.infolist()
            total = sum(i.file_size for i in infos)      # reading a member never gives more than it says here
            if len(infos) > MAX_ENTRIES or total > MAX_UNPACKED:
                raise BackupError("This backup is too big to be one of Workforce's, so nothing was restored.")
            if total > shutil.disk_usage(stage).free:
                raise BackupError("There isn't enough free space to restore this backup.")
            members = []
            for i in infos:
                name = templates._safe_name(i.filename)
                if name != i.filename or stat.S_ISLNK(i.external_attr >> 16):
                    raise BackupError(UNSAFE)
                top, *parts = name.split("/")
                if top == "state" and parts:
                    members.append((i, [".workforce", *parts]))
                elif top == "files" and parts:
                    if any(templates._norm_part(p) in (".git", ".workforce") for p in parts):
                        raise BackupError(UNSAFE)
                    members.append((i, parts))
            if z.testzip():
                raise BackupError(DAMAGED)
            manifest = json.loads(z.read(MANIFEST))
            for i, parts in members:
                p = stage.joinpath(*parts)
                p.parent.mkdir(parents=True, exist_ok=True)
                with z.open(i) as src, open(p, "xb") as out:
                    shutil.copyfileobj(src, out)
    except (zipfile.BadZipFile, zlib.error, EOFError, KeyError, ValueError, NotImplementedError) as e:
        raise BackupError(DAMAGED) from e
    state = stage / ".workforce" / "state.json"
    data = _state(cfg, state.read_bytes()) if state.is_file() else None
    if not isinstance(manifest, dict) or not data:
        raise BackupError(DAMAGED)
    for r in data.get("routines") or []:
        if isinstance(r, dict):
            r.pop("hook_hash", None)      # a webhook address belongs to the original only
    state.write_text(json.dumps(data), encoding="utf-8")
    inbox = stage / ".workforce" / "inbox.json"
    if inbox.exists():            # the copy must never read or send the original's mail
        inbox.write_text(json.dumps({**_json(inbox), "imap": {}, "smtp": {}, "status": {}}), encoding="utf-8")
    return manifest


def _checkout(cfg: dict, bundle: Path, head: str, stage: Path, repo: Path) -> None:
    """The files of version `head` from the bundle into `stage`, through a fresh repository with our settings only."""
    if not re.fullmatch(r"[0-9a-f]{40,64}", head):
        raise BackupError(DAMAGED)
    if not history._git_exe():
        raise BackupError("Git is needed to restore this backup. Install it, then try again.")

    def git(*args: str, **kw):
        safe = ["-c", "transfer.fsckObjects=true", "-c", "core.protectNTFS=true", "-c", "core.protectHFS=true"]
        return history._run([*safe, f"--git-dir={repo}", f"--work-tree={stage}", *args], stage, **kw)

    try:
        history._run(["init", "-q", "--bare", "--template=", str(repo)], stage)
        history._write_settings(repo)
        git("bundle", "verify", str(bundle))
        git("fetch", "-q", "--no-tags", str(bundle), "HEAD:refs/backup/head")
        wanted, size = [], 0
        for entry in git("ls-tree", "-r", "-z", "-l", head).stdout.split(b"\0"):
            if not entry:
                continue
            about, path = entry.split(b"\t", 1)
            mode, kind, _, length = about.split()
            rel = os.fsdecode(path)
            if mode == b"120000":
                raise BackupError(UNSAFE)
            if (kind == b"blob" and templates._safe_name(rel) == rel and not history._private(rel)
                    and not any(templates._norm_part(p) in (".git", ".workforce") for p in rel.split("/"))):
                wanted.append(path)
                size += int(length)
        if size > min(MAX_UNPACKED, shutil.disk_usage(stage).free):
            raise BackupError("There isn't enough free space to restore this backup.")
        git("update-ref", "refs/heads/main", head)      # the version that goes with this state
        git("update-ref", "-d", "refs/backup/head")
        git("read-tree", head)
        git("checkout-index", "-f", "-z", "--stdin", data=b"".join(p + b"\0" for p in wanted))
    except history.HistoryError as e:
        raise BackupError(DAMAGED) from e
    if cfg.get("history", {}).get("enabled", True):
        os.rename(repo, stage / ".git")


# --------------------------------------------------------------------------- the owner's settings and the daily run
def settings_file(cfg: dict) -> Path:
    p = cfg.get("config_path")
    return (Path(p).parent if p else ROOT) / SETTINGS


def read_settings(cfg: dict) -> dict:
    try:
        data = yaml.safe_load(settings_file(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        data = None
    data = data if isinstance(data, dict) else {}
    folder = data.get("folder") if isinstance(data.get("folder"), str) else ""
    every, keep = data.get("every"), data.get("keep")
    return {"on": data.get("on") is True and bool(folder), "folder": folder,
            "every": every if every in ("day", "week") else "day",
            "keep": keep if type(keep) is int and 1 <= keep <= 365 else KEEP}


def _write_settings(cfg: dict, settings: dict) -> None:
    settings_file(cfg).write_text("# Saved from the Settings page: automatic backups.\n" + yaml.safe_dump(settings),
                                  encoding="utf-8")


def write_setting(cfg: dict, name: str, value) -> None:
    """One setting changed on the Settings page; the rest of the file stays as it is."""
    _write_settings(cfg, {**read_settings(cfg), name: value})


async def _aside(fn, *args):
    """fn(*args) in a thread that quitting doesn't wait for: a half-written backup only ever has a temporary name."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()

    def work() -> None:
        try:
            result, error = fn(*args), None
        except Exception as e:      # noqa: BLE001 - raised again where it's awaited
            result, error = None, e
        try:
            loop.call_soon_threadsafe(lambda: done.cancelled() or (done.set_exception(error) if error
                                                                   else done.set_result(result)))
        except RuntimeError:        # Workforce has closed meanwhile
            pass

    threading.Thread(target=work, name="backup", daemon=True).start()
    return await done


class Backups:
    def __init__(self, companies: Companies):
        self.companies = companies
        self.errors: dict[str, str] = {}
        self.checked: dict[str, float] = {}     # business id -> when it was last found up to date or backed up
        self._job: asyncio.Task | None = None
        self._loop: asyncio.Task | None = None
        self._asked = False                     # "back up now" pressed and not yet done

    # ------------------------------------------------------------------ settings
    def settings(self) -> dict:
        return read_settings(self.companies.cfg)

    def check_folder(self, folder: str) -> Path:
        p = Path(folder).expanduser()
        if not p.is_absolute():
            raise BackupError("Give the full path of a folder.")
        if not p.is_dir():
            raise BackupError("That folder doesn't exist. Make it first, then choose it.")
        p = p.resolve()
        c = self.companies
        inside = [ROOT.resolve(), c.base, c.default_root, *(c._abs(m["workspace"]) for m in c.meta.values())]
        if any(p == x or x in p.parents for x in inside):
            raise BackupError("Choose a folder outside Workforce and its businesses.")
        probe = p / f".tmp-{uuid.uuid4().hex}"
        try:
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as e:
            raise BackupError("Workforce can't write to that folder.") from e
        return p

    def configure(self, on: bool | None = None, folder: str | None = None) -> None:
        new = self.settings()
        if folder is not None:
            folder = folder.strip().strip('"')
            new["folder"] = str(self.check_folder(folder)) if folder else ""
        if on and not new["folder"]:
            raise BackupError("Choose a folder first.")
        if on:
            self.check_folder(new["folder"])
        new["on"] = (new["on"] if on is None else on) and bool(new["folder"])
        _write_settings(self.companies.cfg, new)
        self.errors.clear()
        self.checked.clear()

    # ------------------------------------------------------------------ what there is
    def _dir(self, folder: str, business: dict) -> Path:
        """This business's backup folder. A deleted business's id can be used again: its backup is never written over."""
        top, cid, n = Path(folder) / TOP, business["id"], 2
        d = top / cid
        while _zips(d) and _json(d / INFO).get("created") != business.get("created"):
            d, n = top / f"{cid}-{n}", n + 1
        return d

    def _found(self, folder: str) -> list[dict]:
        out = []
        try:
            dirs = [d for d in (Path(folder) / TOP).iterdir() if d.is_dir() and not _is_link(d)] if folder else []
            for d in dirs:
                name = str(_json(d / INFO).get("name") or d.name)
                for z in _zips(d):
                    m = _manifest(z)
                    bundle = _bundle_of(m) if m else ""
                    if bundle and not (d / bundle).is_file():
                        continue            # its files are gone: nothing to offer
                    out.append({"key": f"{d.name}/{z.name}", "name": name, "ts": z.stat().st_mtime,
                                "size": _size(z) + (_size(d / bundle) if bundle else 0)})
        except OSError:
            return []
        return sorted(out, key=lambda f: -f["ts"])

    @property
    def running(self) -> bool:
        return bool(self._job and not self._job.done())

    def view(self) -> dict:
        s = self.settings()
        folder, warning = s["folder"], ""
        if folder:
            try:
                if not os.path.isdir(folder):
                    warning = MISSING
                elif os.stat(folder).st_dev == os.stat(ROOT).st_dev:
                    warning = SAME_DRIVE
            except OSError:
                warning = MISSING
        businesses = []
        for m in list(self.companies.meta.values()):
            info = _json(self._dir(folder, m) / INFO) if folder else {}
            sizes = info.get("sizes") or {}
            businesses.append({"id": m["id"], "name": m["name"], "last_ts": info.get("ts"),
                               "size": sum(sizes.values()) if sizes else None, "error": self.errors.get(m["id"], ""),
                               "left_out": info.get("left_out") or {"files": 0, "size": 0}})
        return {**s, "warning": warning, "running": self.running, "businesses": businesses,
                "found": self._found(folder)}

    # ------------------------------------------------------------------ backing up
    def start(self) -> None:
        self._loop = asyncio.get_running_loop().create_task(self._daily())

    def stop(self) -> None:
        for t in (self._loop, self._job):
            if t:
                t.cancel()

    async def _daily(self) -> None:
        await asyncio.sleep(60)           # let everything open first
        while True:
            if self.settings()["on"]:
                self.request()
            await asyncio.sleep(CHECK_S)

    def request(self, manual: bool = False) -> None:
        """Back up what's due (manual: everything that changed), unless a run is already going."""
        self._asked = self._asked or manual
        if not self.running:
            self._job = asyncio.get_running_loop().create_task(self._run())

    async def _run(self) -> None:
        while True:
            manual, self._asked = self._asked, False
            for cid in list(self.companies.meta):
                await self._one(cid, manual)
            if not self._asked:
                return

    async def _one(self, cid: str, manual: bool) -> None:
        s = self.settings()
        m, folder = self.companies.meta.get(cid), s["folder"]
        if not m or not folder or not manual and time.time() - self.checked.get(cid, 0) < DAY:
            return
        org = self.companies.orgs.get(cid)
        try:
            if not os.path.isdir(folder):
                raise BackupError(MISSING)        # never made somewhere else
            dest = await asyncio.to_thread(self._dir, folder, m)
            last = _json(dest / INFO).get("ts")
            if not manual and last and time.time() - last < EVERY[s["every"]]:
                return
            if org and (org._dirty or not (org.meta / "state.json").exists()):
                org._dirty = False
                org.save_state()
            dest.parent.mkdir(exist_ok=True)
            info = await _aside(write_backup, self.companies.cfg, dict(m), self.companies._abs(m["workspace"]), dest,
                                s["keep"])
        except Exception as e:      # noqa: BLE001 - one business's trouble never stops the others
            errorlog.note("automatic backup", e)
            why = _plain(e)
            if why != self.errors.get(cid):
                self._audit(org, "system", "backup_failed", {"business": m["name"], "why": why})
            self.errors[cid] = why
            return
        self.errors.pop(cid, None)
        self.checked[cid] = time.time()
        if info:
            self._audit(org, "human" if manual else "system", "backup",
                        {"business": m["name"], "bytes": sum(info["sizes"].values())})

    def _audit(self, org, actor: str, action: str, detail: dict) -> None:
        org = org or next(iter(self.companies.orgs.values()), None)    # an archived business has nobody to tell
        if org:
            org.audit(actor, action, "company", detail)

    # ------------------------------------------------------------------ restoring
    def _prepare_restore(self, key: str, stage: Path) -> dict:
        folder = self.settings()["folder"]
        if folder and not os.path.isdir(folder):
            raise BackupError(MISSING)
        if key not in {f["key"] for f in self._found(folder)}:      # looked up, never used as a path
            raise BackupError("That backup isn't in the backup folder.")
        d, name = key.split("/")
        src = Path(folder) / TOP / d
        stage.mkdir(parents=True)
        manifest = _unpack(self.companies.cfg, src / name, stage)
        if manifest.get("files") == "bundle":
            repo = stage.with_name(stage.name + "-repo")
            try:
                _checkout(self.companies.cfg, src / _bundle_of(manifest), str(manifest.get("head")), stage, repo)
            finally:
                _remove(repo)
        return manifest

    async def restore(self, key: str) -> dict:
        """A new, paused business from one backup. -> {"id", "name"}"""
        c = self.companies
        stage = c.base / f".restore-{uuid.uuid4().hex}"
        try:
            try:
                manifest = await asyncio.to_thread(self._prepare_restore, key, stage)
            except OSError as e:
                raise BackupError(f"Nothing was restored: {e.strerror or e}.") from e
            name = " ".join(str(manifest.get("name") or "").split())[:NAME_MAX] or "Business"
            if any(m["name"].lower() == name.lower() for m in c.meta.values()):
                name = c.free_name(f"{name[:NAME_MAX - 11]} (restored)")

            def fill(folder: Path) -> None:
                for child in stage.iterdir():
                    os.rename(child, folder / child.name)

            made = await c.create(name, prepare=fill, kickoff=False, paused=True)
        finally:
            await asyncio.to_thread(_remove, stage)
        org = c.get(made["id"])
        org._feed("system", "Restored from a backup. It's paused: nobody works until you unpause it. Keys and passwords "
                            "saved in Workforce, and private table values, aren't in backups.", from_id="system")
        org.audit("human", "restore_backup", "company", {"from": manifest.get("name"), "saved": manifest.get("ts")})
        org._dirty = True
        return {"id": made["id"], "name": made["name"]}
