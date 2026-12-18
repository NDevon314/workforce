"""Version history for playbook lessons: who changed a lesson, how, and a way back for just that lesson.

Every change to a lesson appends a version {v, ts, by, action, text, triggers, topic, why}:
- by: an agent id, "human" (the boss) or "consolidation" (the memory clean-up, memory.py).
- action: create, edit, merge (a lesson the clean-up made from others; `merged_from` lists them), merged_into and drop
  (the clean-up folded this lesson into another or dropped it for a newer one; `successor` names it), retire, revert
  (the boss went back to an older version; `reverted_to`), restore and undone (an "Undo last clean-up" brought the lesson
  back, or split a merged one back into its originals).

The history lives in .workforce/lesson_history.json, apart from state.json because it can grow, and is written
atomically (a temporary file, then a rename). Each lesson keeps its first version and its newest 29. A lesson that is
no longer in the playbook keeps its history, and `successor` points to the lesson it went into. Lessons saved before
history existed get a v1 with their current text when the business loads.

The boss can pin a lesson (the clean-up never edits or merges it) and revert one lesson to any version. A reverted
lesson is left alone by the clean-up for 7 days (org.reverted_lessons, saved like org.retired_lessons), so a bad merge
can't come straight back overnight.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import time

from .secrets import redact

FILE = "lesson_history.json"
MAX_VERSIONS = 30            # per lesson: the first version and the newest 29
MAX_GONE = 1000              # histories kept for lessons no longer in the playbook (merged away, retired)
REVERT_HOLD_S = 7 * 86400    # the clean-up leaves a lesson the boss reverted alone this long
MAX_WHY = 300
LIVE_ACTIONS = {"create", "edit", "merge", "revert", "restore"}
CLEANUP = "consolidation"


def _err(msg: str) -> Exception:
    from .models import OrgError
    return OrgError(msg)


def path(org):
    return org.meta / FILE


# ------------------------------------------------------------------ the file
def _norm_entry(e) -> dict | None:
    if not isinstance(e, dict):
        return None
    vs = [v for v in e.get("versions") or [] if isinstance(v, dict) and isinstance(v.get("v"), int)]
    if not vs:
        return None
    vs.sort(key=lambda v: v["v"])
    return {"versions": vs, "successor": e.get("successor") if isinstance(e.get("successor"), str) else None,
            "author_id": e.get("author_id"), "created_ts": float(e.get("created_ts") or vs[0].get("ts") or 0),
            "sources": e.get("sources") if isinstance(e.get("sources"), list) else None}


class Unreadable(Exception):
    """The history file exists but can't be read right now (locked, no permission): it must not be overwritten."""


READ_TRIES = 4


def load_file(meta) -> dict:
    """{lesson id: {versions, successor, author_id, created_ts, sources}}. No file: {}. A file that isn't valid JSON
    (cut short by a crash) is set aside as lesson_history.json.bad-<time> and history starts again from the lessons
    as they are. A file that can't be read (locked by another program, no permission) is retried briefly, then
    raises Unreadable: the caller keeps history in memory only and never writes over it."""
    p = meta / FILE
    raw, err = None, None
    for i in range(READ_TRIES):
        try:
            raw = p.read_bytes()      # decoded below, so a bad byte is "damaged" (set aside), not a crash
            break
        except FileNotFoundError:
            return {}
        except OSError as e:
            err = e
            time.sleep(0.05 * (i + 1))
    if raw is None:
        raise Unreadable(str(err))
    try:
        data = json.loads(raw.decode("utf-8"))   # UnicodeDecodeError is a ValueError
        lessons = data.get("lessons") if isinstance(data, dict) else None
        if not isinstance(lessons, dict):
            raise ValueError("no lessons")
    except ValueError:
        try:
            os.replace(p, meta / f"{FILE}.bad-{time.strftime('%Y%m%d-%H%M%S')}")
        except OSError:
            raise Unreadable("the file is damaged and couldn't be set aside")
        return {}
    out = {}
    for k, e in lessons.items():
        n = _norm_entry(e)
        if n:
            out[str(k)] = n
    return out


def _book(org) -> dict:
    book = getattr(org, "lesson_history", None)
    if book is None:
        try:
            book = load_file(org.meta)
        except Unreadable as e:
            book = {}
            org.lesson_history_readonly = True       # never write over a file we couldn't read
            org._feed("alert", f"Couldn't read the lesson history file (.workforce/{FILE}: {e}). It is left as it is; "
                               "lesson changes this session are kept in memory only. Restart Workforce once the file "
                               "can be read.", from_id="system")
        org.lesson_history = book
    return book


def save(org) -> None:
    """Write the whole history atomically. Histories of lessons long gone from the playbook are trimmed first."""
    book = _book(org)
    if getattr(org, "lesson_history_readonly", False):
        return
    live = {l.get("id") for l in org.lessons}
    gone = [k for k in book if k not in live]
    if len(gone) > MAX_GONE:
        gone.sort(key=lambda k: book[k]["versions"][-1].get("ts") or 0)
        for k in gone[:len(gone) - MAX_GONE]:
            del book[k]
    tmp = path(org).with_name(FILE + ".tmp")
    try:
        tmp.write_text(redact(json.dumps({"version": 1, "lessons": book}, ensure_ascii=False, default=str)),
                       encoding="utf-8")
        os.replace(tmp, path(org))
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


# ------------------------------------------------------------------ recording
def _clean_why(why) -> str:
    return redact(" ".join(str(why or "").split()))[:MAX_WHY]


def record(org, lesson: dict, action: str, by: str, why: str = "", *, ts: float | None = None, write: bool = True,
           **extra) -> dict:
    """Append a version with the lesson's text, triggers and topic as they are now. Returns the version."""
    book = _book(org)
    now = time.time() if ts is None else ts
    e = book.get(lesson["id"])
    if e is None:
        e = book[lesson["id"]] = {"versions": [], "successor": None, "author_id": lesson.get("author_id"),
                                  "created_ts": float(lesson.get("ts") or now), "sources": None}
    if lesson.get("sources"):
        e["sources"] = lesson["sources"]
    vs = e["versions"]
    v = {"v": vs[-1]["v"] + 1 if vs else 1, "ts": now, "by": by or "human", "action": action,
         "text": lesson.get("text", ""), "triggers": list(lesson.get("triggers") or []),
         "topic": lesson.get("topic") or "general", "why": _clean_why(why)}
    v.update({k: val for k, val in extra.items() if val is not None})
    vs.append(v)
    if len(vs) > MAX_VERSIONS:
        e["versions"] = [vs[0]] + vs[-(MAX_VERSIONS - 1):]
    if "successor" in extra:
        e["successor"] = extra["successor"]
    elif action in LIVE_ACTIONS:
        e["successor"] = None
    if write:
        save(org)
    return v


def migrate(org) -> int:
    """Give every lesson without a history a v1 with its current text. Returns how many were started."""
    book = _book(org)
    n = 0
    for l in org.lessons:
        if l.get("id") and l["id"] not in book:
            record(org, l, "create", l.get("author_id") or "human",
                   "Recorded before lessons had a history: this is its text when the history began.",
                   ts=float(l.get("merged_ts") or l.get("ts") or time.time()), write=False)
            n += 1
    if n:
        save(org)
    return n


def boss_touched(org, lesson_id: str) -> str:
    """"reverted" or "edited" when the boss has reverted or edited this lesson, else ""."""
    e = _book(org).get(lesson_id)
    acts = [v["action"] for v in (e or {}).get("versions", []) if v.get("by") == "human"]
    return "reverted" if "revert" in acts else "edited" if "edit" in acts else ""


def record_consolidation(org, before: list[dict], after: list[dict], fate: dict) -> list[str]:
    """After a memory clean-up: a "merge" version for each new lesson and a merged_into or drop version for each lesson
    it replaced. Returns the ids of replaced lessons the boss had edited or reverted (the feed names those)."""
    old = {l["id"]: l for l in before}
    touched = [i for i in fate if i in old and boss_touched(org, i)]
    made = {f[1] for f in fate.values() if f[0] == "merged_into"}
    for l in after:
        if l["id"] in old or l["id"] not in made:      # only lessons this clean-up made by merging
            continue
        srcs = [i for i, f in fate.items() if f[1] == l["id"] and f[0] == "merged_into"]
        record(org, l, "merge", CLEANUP, f"Memory clean-up merged {len(srcs)} lessons into this one.",
               write=False, merged_from=srcs)
    for i, (act, succ, reason) in fate.items():
        if i in old:
            why = reason or ("Merged with similar lessons." if act == "merged_into" else "A newer lesson contradicts it.")
            record(org, old[i], act, CLEANUP, why, write=False, successor=succ)
    save(org)
    return touched


def record_undo(org, live_before: dict[str, dict], now_live: list[dict]) -> None:
    """After "Undo last clean-up": lessons back in the playbook get a restore version, merged ones taken out an
    undone version."""
    ids = {l["id"] for l in now_live}
    for l in now_live:
        if l["id"] not in live_before:
            record(org, l, "restore", "human", "Memory clean-up undone: back in the playbook.", write=False)
    for i, l in live_before.items():
        if i not in ids:
            record(org, l, "undone", "human", "Memory clean-up undone: split back into the lessons it merged.",
                   write=False, successor=None)
    save(org)


# ------------------------------------------------------------------ the boss's changes
def live(org, lesson_id: str) -> dict | None:
    return next((l for l in org.lessons if l.get("id") == lesson_id), None)


def held(org, lesson_id: str, now: float | None = None) -> bool:
    """Reverted by the boss in the last 7 days: the clean-up leaves it alone."""
    ts = (getattr(org, "reverted_lessons", None) or {}).get(lesson_id)
    return bool(ts) and (now or time.time()) - ts < REVERT_HOLD_S


def protected(org, lesson: dict) -> bool:
    """The clean-up never edits or merges this lesson: pinned, or reverted lately."""
    return bool(lesson.get("pinned")) or held(org, lesson.get("id", ""))


def _changed(org, lesson: dict) -> None:
    org.bus.emit("lesson_updated", lesson)
    org.bus.emit("playbook", {"count": len(org.lessons)})
    org._write_playbook()
    org._dirty = True


def edit(org, lesson_id: str, by: str = "human", text=None, topic=None, triggers=None, why: str = "") -> dict:
    """Change a lesson's text, topic and/or trigger words. A change that changes nothing records nothing."""
    l = live(org, lesson_id)
    if not l:
        raise _err(f"No lesson {lesson_id}")
    before = {k: l.get(k) for k in ("text", "topic", "triggers")}
    if text is not None:
        t = redact(str(text).strip()[:600])
        if not t:
            raise _err("A lesson needs some text.")
        l["text"] = t
    if topic is not None:
        l["topic"] = str(topic).strip()[:60] or "general"
    if triggers is not None:
        words = org.clean_triggers(triggers)
        if words:
            l["triggers"] = words
        else:
            l.pop("triggers", None)
    after = {k: l.get(k) for k in before}
    if after == before:
        return l
    what = [k for k in ("text", "topic", "triggers") if before[k] != after[k]]
    record(org, l, "edit", by, why or ("Trigger words changed." if what == ["triggers"] else ""))
    org.audit(by, "lesson_edit", lesson_id, {"before": {k: before[k] for k in what}, "after": {k: after[k] for k in what},
                                             "why": _clean_why(why)})
    _changed(org, l)
    return l


def pin(org, lesson_id: str, pinned: bool, by: str = "human") -> dict:
    """A pinned lesson is never edited or merged by the memory clean-up."""
    l = live(org, lesson_id)
    if not l:
        raise _err(f"No lesson {lesson_id}")
    if bool(l.get("pinned")) == bool(pinned):
        return l
    if pinned:
        l["pinned"] = True
    else:
        l.pop("pinned", None)
    org.audit(by, "lesson_pin", lesson_id, {"pinned": bool(pinned), "text": l["text"][:200]})
    org.bus.emit("lesson_updated", l)
    org._dirty = True
    return l


def revert(org, lesson_id: str, v, by: str = "human") -> dict:
    """Put a lesson back to version v, as a new version. A lesson merged away, dropped or retired comes back into the
    playbook. Returns {lesson, restored, v (the new version's number)}."""
    e = _book(org).get(lesson_id)
    if not e:
        raise _err(f"No lesson {lesson_id}")
    try:
        want = int(v)
    except (TypeError, ValueError):
        raise _err(f"Version must be a number, not '{v}'.")
    ver = next((x for x in e["versions"] if x["v"] == want), None)
    if ver is None:
        raise _err(f"Lesson {lesson_id} has no version {want} (it keeps the first and the newest {MAX_VERSIONS - 1}).")
    if not str(ver.get("text") or "").strip():
        raise _err(f"Version {want} has no text to go back to.")
    l = live(org, lesson_id)
    restored = l is None
    before = None if restored else l["text"]
    if restored:
        l = {"id": lesson_id, "ts": float(e.get("created_ts") or time.time()), "author_id": e.get("author_id") or "human",
             "topic": ver.get("topic") or "general", "text": ver["text"]}
        if e.get("sources"):
            l["sources"] = e["sources"]
        org.lessons.append(l)
        org.lessons = org.lessons[-500:]
        org.retired_lessons.discard(lesson_id)
    else:
        if (l["text"], list(l.get("triggers") or []), l.get("topic")) == \
                (ver["text"], list(ver.get("triggers") or []), ver.get("topic") or l.get("topic")):
            raise _err(f"The lesson already says what version {want} says.")
        l["text"] = ver["text"]
        l["topic"] = ver.get("topic") or l.get("topic") or "general"
    if ver.get("triggers"):
        l["triggers"] = list(ver["triggers"])
    else:
        l.pop("triggers", None)
    org.reverted_lessons[lesson_id] = time.time()
    why = f"Back to v{want}" + (": restored to the playbook." if restored else ".")
    new = record(org, l, "revert", by, why, reverted_to=want)
    org.audit(by, "lesson_revert", lesson_id, {"v": want, "new_v": new["v"], "restored": restored,
                                               "before": before, "after": l["text"]})
    _changed(org, l)
    return {"lesson": l, "restored": restored, "v": new["v"]}


# ------------------------------------------------------------------ reading
_TOKENS = re.compile(r"\s+|\S+")


def word_diff(a: str, b: str) -> list[list[str]]:
    """Word-level difference from a to b: [["=", same], ["-", removed], ["+", added], ...]."""
    ta, tb = _TOKENS.findall(a or ""), _TOKENS.findall(b or "")
    out: list[list[str]] = []

    def add(op: str, s: str) -> None:
        if not s:
            return
        if out and out[-1][0] == op:
            out[-1][1] += s
        else:
            out.append([op, s])
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ta, tb, autojunk=False).get_opcodes():
        if tag == "equal":
            add("=", "".join(ta[i1:i2]))
        else:
            add("-", "".join(ta[i1:i2]))
            add("+", "".join(tb[j1:j2]))
    return out


def who(org, by: str) -> str:
    return "memory clean-up" if by == CLEANUP else org.name_of(by)


def view(org, lesson_id: str) -> dict:
    """The lesson's versions (oldest first), each with a word diff from the one before, and where it stands now."""
    book = _book(org)
    l = live(org, lesson_id)
    if lesson_id not in book:
        if l is None:
            raise _err(f"No lesson {lesson_id}")
        record(org, l, "create", l.get("author_id") or "human",
               "Recorded before lessons had a history: this is its text when the history began.",
               ts=float(l.get("ts") or time.time()))
    e = book[lesson_id]
    out, prev = [], None
    for x in e["versions"]:
        d = dict(x, by_name=who(org, x.get("by")))
        if prev is not None:
            d["diff"] = word_diff(prev.get("text", ""), x.get("text", ""))
            pt, xt = prev.get("triggers") or [], x.get("triggers") or []
            d["triggers_added"] = [w for w in xt if w not in pt]
            d["triggers_removed"] = [w for w in pt if w not in xt]
            d["topic_before"] = prev.get("topic") if prev.get("topic") != x.get("topic") else None
        else:
            d["diff"] = None
        out.append(d)
        prev = x
    succ = e.get("successor")
    sl = live(org, succ) if succ else None
    rts = (getattr(org, "reverted_lessons", None) or {}).get(lesson_id)
    last = e["versions"][-1]
    return {"id": lesson_id, "live": l is not None, "lesson": l, "pinned": bool(l and l.get("pinned")),
            "topic": (l or {}).get("topic") or last.get("topic") or "general",
            "status": "live" if l else ("retired" if lesson_id in org.retired_lessons else last.get("action")),
            "successor": succ, "successor_live": sl is not None, "successor_text": (sl or {}).get("text"),
            "reverted_ts": rts, "held_until": rts + REVERT_HOLD_S if held(org, lesson_id) else None,
            "max_versions": MAX_VERSIONS, "trimmed": len(e["versions"]) > 1 and e["versions"][1]["v"] != 2,
            "versions": out}
