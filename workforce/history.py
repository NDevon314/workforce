"""A local git history of each business's folder, saved by Workforce itself (no model calls), so nothing staff
overwrite is lost and `git log` / `git diff` work for them.

The repository is <workspace>/.git, marked as ours in its own config. A .git without that mark is the user's: it is
never written to. Every command names --git-dir and --work-tree, so git can't fall through to a repository further up
(the business folders sit inside Workforce's own checkout). There is never a remote.

Staff share the folder, so a version saved after one task can hold someone else's half-done files.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from .search import _is_link
from .secrets import redact
from .tools import ToolError
from .tools.base import safe_path

NAME, EMAIL = "Workforce", "workforce@localhost"
STALE_LOCK_S = 600          # a lock file this old was left by a git that was stopped
SLOW_S = 600                # longest one git command may take
LOG_MAX = 500

# Never saved: Workforce's own state, tooling and caches.
SKIP_DIRS = {".workforce", ".git", "node_modules", ".venv", "venv", ".venv-win", ".venv-linux", ".virtualenv", "__pycache__", ".pytest_cache",
             ".mypy_cache", ".ruff_cache", ".cache", ".godot", ".import", ".ssh", ".aws", ".gnupg"}
# templates.SECRET_FILE as git patterns (a test holds the two together). Also checked in Python: a business's own
# .gitignore can switch an exclude back on.
SECRET_PATTERNS = [".env", ".env.*",
                   *(f"{a}.{b}" for a in ("secret", "secrets") for b in ("env", "json", "yaml", "yml", "toml")),
                   *(f"*.{x}" for x in ("pem", "key", "p12", "pfx", "keystore", "jks")),
                   *(f"id_{x}{pub}" for x in ("rsa", "dsa", "ecdsa", "ed25519") for pub in ("", ".pub")),
                   "credential", "credentials", "credential.*", "credentials.*", ".npmrc", ".pypirc", ".netrc",
                   ".git-credentials", "config.yaml", "*token*.json"]
EXCLUDE = "\n".join(["# Written by Workforce. A business's own .gitignore works as usual.",
                     *sorted(f"{d}/" for d in SKIP_DIRS - {".git", ".workforce"}),
                     ".workforce*", ".upload-*", ".edit-*", ".DS_Store", "settings.local.json", *SECRET_PATTERNS]) + "\n"
# Files are kept byte for byte, and nothing in a .gitattributes can make git run a filter.
ATTRIBUTES = "* -text -filter -ident !working-tree-encoding\n"

OFF_SETTING = "Version history is switched off in the settings (history.enabled)."
NO_GIT = "Git isn't installed on this computer, so there's no version history."
NOT_OURS = "This folder already has its own git repository, so Workforce leaves it alone."

_locks: dict[str, threading.RLock] = {}


class HistoryError(Exception):
    pass


def _lock(root: Path) -> threading.RLock:
    return _locks.setdefault(os.path.normcase(str(root)), threading.RLock())


def _mac_developer_tools() -> bool:
    try:
        return subprocess.run(["/usr/bin/xcode-select", "-p"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _git_exe() -> str | None:
    found = shutil.which("git")
    if found == "/usr/bin/git" and sys.platform == "darwin" and not _mac_developer_tools():
        return None      # only a stand-in there: running it opens an "install developer tools" window
    return os.path.abspath(found) if found else None


def _run(args: list[str], cwd: Path, data: bytes | None = None, env: dict | None = None, ok=(0,)):
    """One git command that reads nobody's settings but ours."""
    exe = _git_exe()
    if not exe:
        raise HistoryError(NO_GIT)
    clean = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    clean.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
                 GIT_AUTHOR_EMAIL=EMAIL, GIT_COMMITTER_NAME=NAME, GIT_COMMITTER_EMAIL=EMAIL,
                 GIT_AUTHOR_NAME=NAME)
    clean.update(env or {})
    settings = ("core.excludesFile=" + os.devnull, "core.attributesFile=" + os.devnull,
                "core.hooksPath=" + os.devnull, "core.fsmonitor=false", "core.autocrlf=false", "core.safecrlf=false",
                "core.longpaths=true", "commit.gpgSign=false", "gc.auto=0", "maintenance.auto=false",
                "init.defaultBranch=main", "init.defaultObjectFormat=sha1", "init.defaultRefFormat=files")
    cmd = [exe, *(x for s in settings for x in ("-c", s)), *args]
    try:
        done = subprocess.run(cmd, cwd=str(cwd), env=clean, capture_output=True, timeout=SLOW_S,
                              **({"input": data} if data is not None else {"stdin": subprocess.DEVNULL}),
                              **({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}))
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HistoryError(f"git didn't run: {e}") from e
    if ok is not None and done.returncode not in ok:
        said = done.stderr.decode("utf-8", "replace").strip()
        raise HistoryError(said[-400:] or f"git stopped with code {done.returncode}")
    return done


def _git(root: Path, *args: str, **kw):
    return _run([f"--git-dir={root / '.git'}", f"--work-tree={root}", "--literal-pathspecs", *args], root, **kw)


def _ours(root: Path) -> bool:
    dot = root / ".git"
    if _is_link(dot) or not (dot / "config").is_file():
        return False
    got = _run(["config", "--file", str(dot / "config"), "--get", "workforce.managed"], root, ok=None)
    return got.stdout.strip() == b"true"


def off_reason(cfg: dict, root: Path) -> str:
    """Why this folder gets no history; "" when it does."""
    if not cfg.get("history", {}).get("enabled", True):
        return OFF_SETTING
    if not _git_exe():
        return NO_GIT
    if os.path.lexists(root / ".git") and not _ours(root):
        return NOT_OURS
    return ""


def _config() -> str:
    win = os.name == "nt"
    core = {"repositoryformatversion": "0", "filemode": "false" if win else "true", "bare": "false",
            "logallrefupdates": "true", "autocrlf": "false", "longpaths": "true",
            "ignorecase": "true" if win or sys.platform == "darwin" else "false"}
    if win:
        core["symlinks"] = "false"
    return ("[core]\n" + "".join(f"\t{k} = {v}\n" for k, v in core.items())
            + f"[user]\n\tname = {NAME}\n\temail = {EMAIL}\n[workforce]\n\tmanaged = true\n")


def _write_settings(dot: Path) -> None:
    """Our repository's settings, put back if anyone changed them: git would run a command named in its config."""
    for name, text in (("config", _config()), ("info/exclude", EXCLUDE), ("info/attributes", ATTRIBUTES)):
        p = dot / name
        data = text.encode()
        if not p.is_file() or p.read_bytes() != data:
            p.parent.mkdir(exist_ok=True)
            tmp = p.with_name(f"{p.name}.{uuid.uuid4().hex}")
            tmp.write_bytes(data)
            os.replace(tmp, p)


def _open(cfg: dict, root: Path) -> None:
    """Make the repository if the folder has none. Raises HistoryError when there's to be no history."""
    why = off_reason(cfg, root)
    if why:
        raise HistoryError(why)
    dot = root / ".git"
    if not os.path.lexists(dot):
        # Built aside and moved into place, so a .git never exists without our mark.
        new = root / ".workforce" / f"newgit-{uuid.uuid4().hex}"
        new.parent.mkdir(exist_ok=True)
        try:
            _run(["init", "-q", "--bare", "--template=", str(new)], root)
            _write_settings(new)
            os.rename(new, dot)
        finally:
            if new.exists():
                shutil.rmtree(new, ignore_errors=True)
    _write_settings(dot)


def _has_head(root: Path) -> bool:
    return _git(root, "rev-parse", "-q", "--verify", "HEAD", ok=None).returncode == 0


def _busy(root: Path) -> bool:
    """Is another git at work here? Clears locks old enough to have been left behind."""
    dot = root / ".git"
    for name in ("index.lock", "HEAD.lock", "refs/heads/main.lock"):
        try:
            if time.time() - (dot / name).stat().st_mtime < STALE_LOCK_S:
                return True
            (dot / name).unlink()
        except FileNotFoundError:
            pass
    return False


def _changed(root: Path) -> list[str]:
    out = _git(root, "ls-files", "-z", "--others", "--modified", "--deleted", "--exclude-standard").stdout
    return list(dict.fromkeys(os.fsdecode(p) for p in out.split(b"\0") if p))


def _private(rel: str) -> bool:
    """By its name: never in the history, and never shown from it."""
    from .templates import SECRET_FILE      # templates imports org, which imports this
    parts = rel.lower().rstrip("/").split("/")
    return any(p in SKIP_DIRS for p in parts) or parts[-1] == "settings.local.json" or bool(SECRET_FILE.search(rel))


def _wanted(root: Path, rel: str) -> bool:
    parts = rel.rstrip("/").split("/")
    if _private(rel):
        return False
    p = root / rel
    # never through a link or junction, which can lead anywhere
    return not any(_is_link(x) for x in (p, *p.parents[:len(parts) - 1]))


def _stage(root: Path, limit: int) -> tuple[list[str], list[str]]:
    """Put every change in the index. Returns (files too big to save, files that couldn't be read)."""
    # A folder with a git repository of its own is listed as one entry, "name/". Git treats it as an ordinary folder
    # once the index holds anything inside it, so a stand-in goes in; being no real file, it comes out again below.
    seeded: set[str] = set()
    while True:
        paths = _changed(root)
        nested = [p for p in paths if p.endswith("/") and p not in seeded and _wanted(root, p)]
        if not nested:
            break
        blob = _git(root, "hash-object", "-w", "--stdin", data=b"").stdout.decode().strip()
        for folder in nested:
            _git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},{folder}.workforce-stand-in")
            seeded.add(folder)
    big, take = [], []
    for rel in paths:
        if rel.endswith("/"):
            continue
        p = root / rel
        if not os.path.lexists(p) or p.is_dir():
            take.append(rel)                      # deleted
        elif _wanted(root, rel):
            try:
                (big if p.stat().st_size > limit else take).append(rel)
            except OSError:
                pass

    def put(batch: list[str]) -> list[str]:
        """update-index saves all of a batch or none, so a failing one is halved until the bad file is alone."""
        done = _git(root, "update-index", "--add", "--remove", "--replace", "-z", "--stdin",
                    data=b"".join(os.fsencode(p) + b"\0" for p in batch), ok=None)
        if done.returncode == 0:
            return []
        if len(batch) == 1:
            return batch
        half = len(batch) // 2
        return put(batch[:half]) + put(batch[half:])

    unread = put(take) if take else []
    # Someone else's `git add` lands in the same index: private files come out again before the save.
    held = [os.fsdecode(p) for p in _git(root, "ls-files", "-z", "--cached").stdout.split(b"\0") if p]
    if out := [p for p in held if _private(p)]:
        _git(root, "update-index", "--force-remove", "-z", "--stdin", data=b"".join(os.fsencode(p) + b"\0" for p in out))
    return big, unread


def _commit(cfg: dict, root: Path, message: str | None, author: str, task_id: str) -> dict:
    """Save what changed. -> {"id": the new version or None, "big": [...], "unread": [...]}"""
    with _lock(root):
        _open(cfg, root)
        if _busy(root):
            return {"id": None, "big": [], "unread": []}      # try again next time
        limit = float(cfg.get("history", {}).get("max_file_mb", 50)) * 1024 ** 2
        big, unread = _stage(root, int(limit))
        first = not _has_head(root)
        if not first and _git(root, "diff", "--cached", "--quiet", "--no-ext-diff", ok=(0, 1)).returncode == 0:
            return {"id": None, "big": big, "unread": unread}
        subject = message or ("First saved version" if first else "Changes found when the business opened")
        subject = " ".join(redact(subject).split())[:200] or "Saved"
        body = subject + (f"\n\nTask: {task_id}" if task_id else "")
        who = " ".join(re.sub(r"[<>]", "", author or "").split()) or NAME
        _git(root, "commit", "-q", "--no-verify", "--allow-empty", "-F", "-", data=body.encode("utf-8", "replace"),
             env={"GIT_AUTHOR_NAME": who})
        return {"id": _git(root, "rev-parse", "HEAD").stdout.decode().strip(), "big": big, "unread": unread}


# --------------------------------------------------------------------------- what the business calls
def _say_once(org, key, kind: str, text: str) -> None:
    if key not in org.history_said:
        org.history_said.add(key)
        org._feed(kind, text, from_id="system")


def _tell(org, got: dict | Exception) -> None:
    """Keep org.history_on current, and put each problem in the feed once."""
    if isinstance(got, Exception):
        org.history_on = False
        if str(got) not in (OFF_SETTING, NO_GIT, NOT_OURS):
            _say_once(org, "save", "alert", f"Version history couldn't be saved: {got}. Work carries on; "
                                            "Workforce tries again after the next task.")
        return
    org.history_on = True
    org.history_said.discard("save")
    for rel in got["big"]:
        _say_once(org, ("big", rel), "system", f"{rel} is over the history size limit, so it isn't kept in the history.")
    for rel in got["unread"]:
        _say_once(org, ("unread", rel), "alert", f"{rel} couldn't be read, so the history doesn't have its latest "
                                                 "contents.")


def _attempt(org, message, author, task_id) -> dict | Exception:
    try:
        return _commit(org.cfg, org.root.resolve(), message, author, task_id)
    except Exception as e:      # noqa: BLE001 - history never stops the work
        return e


def save(org, message: str | None = None, author: str = NAME, task_id: str = "") -> str | None:
    got = _attempt(org, message, author, task_id)
    _tell(org, got)
    return None if isinstance(got, Exception) else got["id"]


async def save_async(org, message: str | None = None, author: str = NAME, task_id: str = "") -> None:
    _tell(org, await asyncio.to_thread(_attempt, org, message, author, task_id))


async def ensure(org) -> None:
    """As a business opens: start its history, or save what changed while it was closed."""
    if org.cfg.get("history", {}).get("enabled", True):
        await save_async(org)


def later(org, message: str, author: str = NAME, task_id: str = "") -> None:
    """Save in the background, off the event loop."""
    if not org.cfg.get("history", {}).get("enabled", True):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        save(org, message, author, task_id)
        return
    job = loop.create_task(save_async(org, message, author, task_id))
    org.history_jobs.add(job)
    job.add_done_callback(org.history_jobs.discard)


# --------------------------------------------------------------------------- looking back
def _ready(org) -> Path:
    root = org.root.resolve()
    why = off_reason(org.cfg, root)
    if not why and not (root / ".git").is_dir():
        why = "There's no history here yet."
    if why:
        raise HistoryError(why)
    _write_settings(root / ".git")
    return root


def _rel(root: Path, path: str) -> str:
    try:
        p = safe_path(root, path)
    except (ToolError, OSError, ValueError) as e:
        raise HistoryError(str(e)) from e
    rel = p.relative_to(root).as_posix()
    if any(part.lower().rstrip(". ") == ".git" for part in rel.split("/")):
        raise HistoryError("The .git folder is reserved.")
    if rel != "." and _private(rel):
        raise HistoryError(f"'{rel}' is private, so it isn't kept in the history.")
    return rel


def status(org) -> str:
    """"" when history is on here, else why not."""
    try:
        _ready(org)
    except HistoryError as e:
        return str(e)
    return ""


def log(org, path: str | None = None, limit: int = 50) -> list[dict]:
    """Saved versions, newest first, of one file or folder or of everything."""
    root = _ready(org)
    rel = _rel(root, path) if path else "."
    if not _has_head(root):
        return []
    out = _git(root, "log", "-z", "--no-show-signature", "--format=%H%x1f%ct%x1f%an%x1f%s%x1f%b",
               "-n", str(max(1, min(int(limit), LOG_MAX))), *([] if rel == "." else ["--", rel])).stdout
    versions = []
    for entry in out.decode("utf-8", "replace").split("\0"):
        if not entry.strip():
            continue
        sha, ts, by, title, body = entry.split("\x1f", 4)
        task = re.search(r"^Task: (\S+)$", body, re.M)
        versions.append({"id": sha.strip(), "ts": int(ts), "title": title, "by": by,
                         "task_id": task.group(1) if task else None})
    return versions


def _old(root: Path, rel: str, version: str) -> tuple[bytes, int]:
    """(the file's bytes in that version, when it was saved)."""
    if not re.fullmatch(r"[0-9a-fA-F]{4,64}", version or ""):
        raise HistoryError("That isn't a version of this history.")
    kind = _git(root, "cat-file", "-t", version, ok=None)
    if kind.stdout.strip() != b"commit":
        raise HistoryError("That isn't a version of this history.")
    spec = f"{version}:{rel}"
    if rel == "." or _git(root, "cat-file", "-t", spec, ok=None).stdout.strip() != b"blob":
        raise HistoryError(f"'{rel}' isn't a file in that version.")
    ts = int(_git(root, "show", "-s", "--no-show-signature", "--format=%ct", version).stdout.split()[0])
    return _git(root, "cat-file", "blob", spec).stdout, ts


def show(org, path: str, version: str) -> bytes:
    root = _ready(org)
    return _old(root, _rel(root, path), version)[0]


def _now(root: Path, rel: str) -> str:
    p = root / rel
    return _git(root, "hash-object", "--no-filters", "--", rel).stdout.decode().strip() if p.is_file() else ""


def now(org, path: str) -> str:
    """What the file holds now, as one code ("" when it's gone): restore() refuses when it no longer matches."""
    root = _ready(org)
    return _now(root, _rel(root, path))


def restore(org, path: str, version: str, seen: str | None = None) -> dict:
    """Put one file back as it was. What's there now is saved first. seen: now() when the boss looked."""
    root = _ready(org)
    with _lock(root):
        rel = _rel(root, path)
        data, ts = _old(root, rel, version)
        p = root / rel
        if p.is_dir():
            raise HistoryError(f"'{rel}' is a folder now.")
        before = _now(root, rel) if seen is None else seen
        changed = HistoryError(f"'{rel}' changed since you looked, so it was left as it is. Look again, then decide.")
        if before != _now(root, rel):
            raise changed
        _commit(org.cfg, root, f"Before putting back {rel}", NAME, "")
        if before != _now(root, rel):       # also while that was being saved
            raise changed
        if p.exists():
            saved = _git(root, "rev-parse", "-q", "--verify", f"HEAD:{rel}", ok=None).stdout.strip()
            if saved.decode() != _now(root, rel):
                raise HistoryError(f"What's in '{rel}' now couldn't be saved first (too big, ignored or in use), so it was left "
                                   "as it is. Rename or move it, then try again.")
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".edit-{uuid.uuid4().hex}")
        try:
            tmp.write_bytes(data)
            if p.exists():
                shutil.copymode(p, tmp)
            # Last look. Another program writing between this line and the next would still lose that write.
            if before != _now(root, rel):
                raise changed
            os.replace(tmp, p)
        finally:
            tmp.unlink(missing_ok=True)
        _commit(org.cfg, root, f"Put back {rel} from {when}", "The boss", "")
    return {"ok": True, "path": rel, "from": when}
