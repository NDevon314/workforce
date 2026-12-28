"""Company-wide search: the boss types "cover" or "pricing" and finds everything related in one place, and agents use
the same search (search_company) instead of re-asking or re-researching.

What is searched, straight from the business's state in memory (nothing is indexed ahead of time):
tasks (title, instructions, result), directives, questions and their answers, feed lines, Brain facts, playbook
lessons, Gallery outputs, staff (name, title, specialty), records-table rows (never their private columns, see
tables.py), and workspace files: their names, and the text of text files
up to MAX_FILE_TEXT each. Files come from a small cache per workspace, kept by modification time and size and refreshed
lazily (at most every WALK_EVERY_S seconds). The walk never follows a symlink or junction, never reads a file that
resolves outside the workspace, and skips SKIP_DIRS (.git, .workforce, node_modules, .venv ...). So Workforce's own
files under .workforce (state, the audit log) are never searched.

Scoring: every word of the query must appear (in the title or the text). A whole-word match ("cover", or its plural
"covers") scores more than a word that starts with it ("coverage"), which scores more than one inside another word
("discover"); a match in the title counts extra; and newer items get a small boost, never enough to put a partial
match above a whole-word one. Snippets are cut around the first
match and go through `redact`, so a key in a file or a task never shows.
"""
from __future__ import annotations

import math
import os
import re
import threading
import time
from pathlib import Path

from .secrets import redact

KINDS = ("task", "directive", "question", "feed", "brain", "lesson", "artifact", "file", "agent", "row")
KIND_LABEL = {"task": "Task", "directive": "Directive", "question": "Question", "feed": "Feed", "brain": "Brain fact",
              "lesson": "Lesson", "artifact": "Output", "file": "File", "agent": "Staff", "row": "Table row"}
MAX_LIMIT = 200
MAX_WORDS = 8
MAX_FILE_TEXT = 200 * 1024             # text files up to this size are searched by content
MAX_FILES = 20000                      # files walked per workspace
MAX_CACHE_TEXT = 64 * 1024 ** 2        # total text kept per workspace
WALK_EVERY_S = 3.0
SNIPPET = 180
SKIP_DIRS = {".git", ".workforce", "node_modules", ".venv", "venv", ".venv-win", ".venv-linux", "__pycache__", ".hg", ".svn", ".cache",
             ".ssh", ".aws", ".gnupg", ".claude", ".kube", ".docker"}   # never index credentials or agent settings
_BINARY_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".ico", ".pdf", ".zip", ".gz", ".7z", ".rar", ".exe",
               ".dll", ".bin", ".mp3", ".wav", ".ogg", ".mp4", ".mov", ".webm", ".safetensors", ".ckpt", ".pt",
               ".onnx", ".woff", ".woff2", ".ttf", ".otf", ".psd", ".so", ".pyc", ".sqlite", ".db"}


# ---------------------------------------------------------------- query and scoring
def words_of(query: str) -> list[str]:
    """Lowercase words of a query, punctuation trimmed from their ends, de-duplicated, at most MAX_WORDS."""
    out: list[str] = []
    for w in str(query or "").lower().split():
        w = w.strip("\"'`.,;:!?()[]{}<>")
        if w and w not in out:
            out.append(w)
    return out[:MAX_WORDS]


def _word_rx(w: str) -> re.Pattern:
    """The word on its own, or with a plural ending: "cover" matches "cover" and "covers", not "coverage"."""
    return re.compile(r"(?<![a-z0-9])" + re.escape(w) + r"(?:s|es)?(?![a-z0-9])")


def _start_rx(w: str) -> re.Pattern:
    return re.compile(r"(?<![a-z0-9])" + re.escape(w))


class _Query:
    def __init__(self, query: str):
        self.words = words_of(query)
        self.whole = [_word_rx(w) for w in self.words]
        self.start = [_start_rx(w) for w in self.words]

    def score(self, title: str, body: str, ts: float | None, now: float) -> float:
        """0 when a word is missing. Otherwise, per word, its best match: a whole word 4, the start of a word 2, inside
        a word 1, times 1.25 in the title. Then a recency boost of up to 1 (half after a week), so a whole-word match
        always outranks a partial one, however new."""
        t, b = title.lower(), body.lower()
        total = 0.0
        for w, whole, start in zip(self.words, self.whole, self.start):
            in_t, in_b = w in t, w in b
            if not in_t and not in_b:
                return 0.0
            best = 0.0
            for hay, there, weight in ((t, in_t, 1.25), (b, in_b, 1.0)):
                if there:
                    best = max(best, weight * (4 if whole.search(hay) else 2 if start.search(hay) else 1))
            total += best
        if ts:
            age_days = max(0.0, now - float(ts)) / 86400
            total += 1 / (1 + age_days / 7)
        return total


def snippet(text: str, words: list[str], width: int = SNIPPET) -> str:
    """About `width` characters of text around the first match, on one line, through `redact`. Starts at the top when
    nothing matches (a match in the title only)."""
    text = str(text or "")
    if not text.strip():
        return ""
    low = text.lower()
    hits = [p for p in (low.find(w) for w in words) if p >= 0]
    pos = min(hits) if hits else 0
    # Redact a wide window first, so a key that runs past the snippet's edge is still caught whole.
    a, b = max(0, pos - 500), min(len(text), pos + 500)
    win = redact(text[a:b])
    wl = win.lower()
    hits = [p for p in (wl.find(w) for w in words) if p >= 0]
    p = min(hits) if hits else 0
    start = max(0, p - width // 3)
    if start:   # begin at a word, not in the middle of one
        sp = win.rfind(" ", max(0, start - 20), start + 1)
        start = sp + 1 if sp >= 0 else start
    piece = win[start:start + width]
    end = start + len(piece)
    piece = " ".join(piece.split())
    return ("…" if a + start > 0 else "") + piece + ("…" if end < len(win) or b < len(text) else "")


def _one_line(s: str, n: int = 120) -> str:
    s = " ".join(str(s or "").split())
    return redact(s[:n] + ("…" if len(s) > n else ""))


# ---------------------------------------------------------------- workspace files
def _is_link(p: Path) -> bool:
    """A symlink or an NTFS junction (either can point outside the workspace)."""
    try:
        return p.is_symlink() or bool(getattr(os.path, "isjunction", lambda _p: False)(p))
    except OSError:
        return True


def _skip_dir(name: str) -> bool:
    return name.lower().rstrip(". ") in SKIP_DIRS


class _FileCache:
    """rel path -> {mtime, size, text}: text is None for binaries, big files and secret-looking names."""

    def __init__(self):
        self.files: dict[str, dict] = {}
        self.walked = 0.0
        self.lock = threading.Lock()


_caches: dict[str, _FileCache] = {}
_caches_lock = threading.Lock()


def clear_cache(root=None) -> None:
    """Forget cached files (for one workspace, or all), so the next search walks again."""
    with _caches_lock:
        if root is None:
            _caches.clear()
        else:
            _caches.pop(str(Path(root).resolve()), None)


def _read_text(p: Path, size: int) -> str | None:
    if size > MAX_FILE_TEXT or p.suffix.lower() in _BINARY_EXT:
        return None
    try:
        raw = p.read_bytes()
    except OSError:
        return None
    if b"\0" in raw[:4096]:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def workspace_files(root, force: bool = False) -> dict[str, dict]:
    """The workspace's files, from the cache: walked again at most every WALK_EVERY_S, and a file is read again only
    when its modification time or size changed."""
    from .decisions import is_record
    from .templates import SECRET_FILE
    base = Path(root).resolve()
    key = str(base)
    with _caches_lock:
        cache = _caches.setdefault(key, _FileCache())
    with cache.lock:
        if not force and time.monotonic() - cache.walked < WALK_EVERY_S:
            return cache.files
        seen: dict[str, dict] = {}
        text_total = 0
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            d = Path(dirpath)
            dirnames[:] = sorted(n for n in dirnames if not _skip_dir(n) and not _is_link(d / n))
            for name in sorted(filenames):
                if len(seen) >= MAX_FILES:
                    break
                p = d / name
                if _is_link(p):
                    continue
                try:
                    st = p.stat()
                    if not p.resolve().is_relative_to(base):
                        continue
                except OSError:
                    continue
                rel = p.relative_to(base).as_posix()
                if is_record(rel):
                    continue        # the boss's saved answers: found under questions, from the real answer
                old = cache.files.get(rel)
                if old and old["mtime"] == st.st_mtime and old["size"] == st.st_size:
                    entry = old
                else:
                    text = None if SECRET_FILE.search(rel) else _read_text(p, st.st_size)
                    entry = {"mtime": st.st_mtime, "size": st.st_size, "text": text}
                if entry["text"] is not None:
                    if text_total + len(entry["text"]) > MAX_CACHE_TEXT:
                        entry = {**entry, "text": None}
                    else:
                        text_total += len(entry["text"])
                seen[rel] = entry
            if len(seen) >= MAX_FILES:
                break
        cache.files = seen
        cache.walked = time.monotonic()
        return seen


# ---------------------------------------------------------------- the search
def _hit(kind: str, id_: str, title: str, body: str, ts, link: str, words: list[str], score: float, **extra) -> dict:
    return {"kind": kind, "id": id_, "title": _one_line(title), "snippet": snippet(body, words), "ts": ts,
            "link": link, "score": round(score, 3), **extra}


def search(org, query: str, kinds=None, limit: int = 50, files: dict | None = None) -> list[dict]:
    """Ranked hits [{kind, id, title, snippet, ts, link, score, ...}] for a query, best first. kinds: a list or a
    comma-separated string of KINDS (default: all). Every word of the query must appear. files: the workspace's
    files from workspace_files(), when the caller already walked them off the event loop."""
    q = _Query(query)
    if not q.words:
        return []
    if isinstance(kinds, str):
        kinds = [k.strip() for k in kinds.split(",") if k.strip()]
    want = set(kinds or KINDS) & set(KINDS)
    limit = max(1, min(int(limit or 50), MAX_LIMIT))
    now = time.time()
    hits: list[dict] = []

    def add(kind, id_, title, body, ts, link, **extra):
        s = q.score(title or "", body or "", ts, now)
        if s > 0:
            hits.append((s, kind, id_, title, body, ts, link, extra))

    if "task" in want:
        for t in list(org.tasks.values()):
            body = "\n".join(x for x in (t.instructions, t.result) if x)
            add("task", t.id, t.title, body, t.updated_ts, f"task:{t.id}", status=t.status,
                who=org.name_of(t.assignee_id) if t.assignee_id else "")
    if "directive" in want:
        for d in list(org.directives.values()):
            add("directive", d.id, d.text.strip().split("\n", 1)[0], d.text, d.ts, f"directive:{d.id}",
                status=d.status, who=org.name_of(d.to_id))
    if "question" in want:
        for x in list(org.questions.values()):
            body = x.text + (f"\nAnswer: {x.answer}" if x.answer else "")
            add("question", x.id, x.text.strip().split("\n", 1)[0], body, x.ts, f"question:{x.id}",
                status=x.status, who=org.name_of(x.from_id))
    if "feed" in want:
        for f in list(org.feed):
            add("feed", f.id, f.text.strip().split("\n", 1)[0], f.text, f.ts, f"feed:{f.id}", status=f.kind,
                who=org.name_of(f.from_id) if f.from_id not in ("", "human") else "you")
    if "brain" in want:
        for c in list(getattr(org, "brain", None) or []):
            add("brain", c["id"], c["text"], f"{c['text']}\n({c.get('category', 'other')})", c.get("ts"),
                f"brain:{c['id']}", status=c.get("status", "active"))
    if "lesson" in want:
        for l in list(getattr(org, "lessons", None) or []):
            body = l.get("text", "") + ("\nWhen: " + ", ".join(l["triggers"]) if l.get("triggers") else "")
            add("lesson", l.get("id", ""), l.get("topic", "") + ": " + l.get("text", ""), body, l.get("ts"),
                f"lesson:{l.get('id', '')}")
    if "artifact" in want:
        for a in list(getattr(org, "artifacts", None) or []):
            t = org.tasks.get(a.get("task_id") or "")
            body = (a["path"] + (f"\nFor: {t.title}" if t else "")
                    + (f"\nRejected: {a['reason']}" if a.get("reason") else ""))
            add("artifact", a["path"], a["path"], body, a.get("ts"), f"artifact:{a['path']}",
                status=a.get("status"), who=org.name_of(a.get("agent_id")) if a.get("agent_id") else "", _art=a)
    if "agent" in want:
        for ag in list(org.agents.values()):
            name = ag.name if ag.name == ag.title else f"{ag.name} ({ag.title})"
            add("agent", ag.id, name, f"{ag.title}\n{ag.specialty}", ag.fired_ts or ag.last_activity_ts,
                f"agent:{ag.id}", status=ag.status)
    if "row" in want:
        from .tables import search_items
        for t, r, title, body in search_items(org):
            add("row", r["id"], title, body, r["updated_ts"], f"row:{r['id']}", table=t["slug"])
    if "file" in want:
        for rel, e in (workspace_files(org.root) if files is None else files).items():
            add("file", rel, rel, e["text"] or "", e["mtime"], f"file:{rel}", size=e["size"],
                text=e["text"] is not None)

    hits.sort(key=lambda h: (h[0], h[5] or 0), reverse=True)
    out = []
    for s, kind, id_, title, body, ts, link, extra in hits[:limit]:
        if "_art" in extra:   # the Gallery's own view of it, so the dashboard can open its viewer
            from .artifacts import view
            extra = {**{k: v for k, v in extra.items() if k != "_art"}, "artifact": view(org, extra["_art"])}
        out.append(_hit(kind, id_, title, body, ts, link, q.words, s, **extra))
    return out


def compact(hits: list[dict], n: int = 10) -> str:
    """Hits as short lines for an agent: kind, id or path, title, and the snippet."""
    if not hits:
        return "No matches."
    lines = []
    for h in hits[:n]:
        stated = h.get("status") and h["kind"] in ("task", "question", "directive", "artifact")
        st = f" [{h['status']}]" if stated else ""
        head = h["id"] if h["kind"] in ("file", "artifact") else f"{h['id']}: {h['title']}"
        snip = h["snippet"] if h["snippet"] and h["snippet"] != h["title"] else ""
        lines.append(f"- {KIND_LABEL[h['kind']]}{st} {head}" + (f"\n  {snip}" if snip else ""))
    return "\n".join(lines)
