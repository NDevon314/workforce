"""Memory clean-up: tidy the playbook and long leader notebooks while the graphics card has nothing else to do.

When this computer's local models and image jobs have been quiet for `limits.consolidate_idle_s` (10 minutes), at most
once every `limits.consolidate_every_s` (4 hours) per business, a free local model (Ollama, through the same GPU queue
as everything else) is asked to:
- merge duplicate or near-duplicate playbook lessons, and drop lessons a newer one contradicts, keeping who wrote them;
- shorten leader notebooks over `limits.consolidate_notebook_pct` (70%) of `limits.notebook_max_chars`: the older part
  is summarised (commitments, decisions and open threads kept, lines about the boss copied word for word), the newest
  part is kept as it is.

It never uses Claude: without a running Ollama it does nothing. Every answer is checked before it's used (readable JSON,
every lesson accounted for, smaller than before), a copy of what it replaced goes to .workforce/memory_backups/, the
feed gets a one-line summary, and the Playbook tab's "Undo last clean-up" puts the copy back.

Lessons the boss pinned, or reverted in the last 7 days, are never sent to the model (lesson_history.py). Every merge
is recorded in the lessons' version history, and when it replaces a lesson the boss edited or reverted, the feed says
so with a link to that lesson's history.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

from . import errorlog, lesson_history
from .models import new_id
from .secrets import redact

CHECK_S = 30                   # how often the background loop looks at the GPU
BATCH_CHARS = 9000             # lessons sent to the model per request (a local model's context is small)
LESSON_MAX = 600               # the same cap record_lesson uses
BACKUPS_KEPT = 20


class CleanupError(Exception):
    """A clean-up that can't run, or an undo with nothing to undo (shown to the boss as is)."""


class CleanupBusy(CleanupError):
    """An undo asked for while a clean-up is running (the API answers 409)."""


class Rejected(Exception):
    """The model's answer failed a check: it is thrown away and nothing changes."""


# ------------------------------------------------------------------ settings and state
def settings(cfg: dict) -> dict:
    lim = cfg.get("limits") or {}
    return {"idle_s": float(lim.get("consolidate_idle_s", 600)), "every_s": float(lim.get("consolidate_every_s", 14400)),
            "notebook_pct": float(lim.get("consolidate_notebook_pct", 70)),
            "notebook_cap": int(lim.get("notebook_max_chars") or 8000), "model": str(lim.get("consolidate_model") or "")}


def _state(org) -> SimpleNamespace:
    st = getattr(org, "_memory", None)
    if st is None:
        st = SimpleNamespace(lock=asyncio.Lock(), running=False, last_note="", task=None)
        org._memory = st
    return st


def backup_dir(org) -> Path:
    return org.meta / "memory_backups"


def _last_run_file(org) -> Path:
    return backup_dir(org) / "last_run.json"


def last_run(org) -> dict:
    try:
        return json.loads(_last_run_file(org).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_last_run(org, summary: str) -> None:
    d = backup_dir(org)
    d.mkdir(parents=True, exist_ok=True)
    _last_run_file(org).write_text(json.dumps({"ts": time.time(), "summary": summary}), encoding="utf-8")


def _latest_backup(org) -> Path | None:
    files = sorted(backup_dir(org).glob("cleanup-*.json")) if backup_dir(org).is_dir() else []
    return files[-1] if files else None


def status(org) -> dict:
    s, st, lr = settings(org.cfg), _state(org), last_run(org)
    b = _latest_backup(org)
    undo = None
    if b:
        try:
            data = json.loads(b.read_text(encoding="utf-8"))
            if not data.get("undone_ts"):
                undo = {"file": b.name, "ts": data.get("ts"), "summary": data.get("summary", "")}
        except (OSError, ValueError):
            pass
    return {"running": st.running, "last_run": lr.get("ts"), "last_summary": lr.get("summary", ""), "undo": undo,
            "ollama": local_brain(org) is not None, "idle_s": round(org.compute.idle_for()), "idle_needed_s": s["idle_s"],
            "every_s": s["every_s"], "note": st.last_note}


# ------------------------------------------------------------------ the model: a free local one, never Claude
class _Caller:
    """What OllamaProvider expects of its runtime: the company (for the GPU queue) and someone to show as waiting."""

    def __init__(self, org):
        self.org = org
        self.agent = SimpleNamespace(name="memory clean-up", activity="")

    def touch(self) -> None:
        pass


def _pick_model(cfg: dict, installed: list[str], wanted: str) -> str:
    from .config import real_provider
    tiers = cfg.get("tiers") or {}
    cands = [wanted] + [tiers[t].get("model", "") for t in ("local", "local_lead")
                        if t in tiers and real_provider(tiers[t]) == "ollama"]
    cands = [c for c in cands + [(cfg.get("ollama") or {}).get("default_model", "")] if c]
    if not installed:
        return cands[0] if cands else ""
    have = set(installed) | {m.split(":")[0] for m in installed if m.endswith(":latest")}
    return next((c for c in cands if c in have), installed[0])


def local_brain(org):
    """An Ollama provider for the clean-up, or None when no Ollama is running. Only ever Ollama: the clean-up must not
    spend Claude tokens, whatever the tiers are set to."""
    cfg = org.cfg
    if cfg.get("mock_mode") or not (cfg.get("ollama") or {}).get("enabled", True):
        return None
    hosts = [h for h in org.compute.hosts if h.kind == "ollama" and h.up]
    if not hosts:
        return None
    from .local_models import is_off, usable
    model = _pick_model(cfg, usable(cfg["ollama"], [m for h in hosts for m in h.models]), settings(cfg)["model"])
    if not model or is_off(cfg["ollama"], model):
        return None
    from .providers.ollama import OllamaProvider
    return OllamaProvider({"model": model, "max_tokens": 4096}, cfg["ollama"], runtime=_Caller(org))


async def _ask(brain, system: str, prompt: str) -> str:
    from .providers.base import ProviderError
    try:
        reply = await brain.chat(system, [{"role": "user", "content": prompt}], [])
    except ProviderError as e:
        raise Rejected(f"the local model didn't answer ({e})") from e
    return reply.text or ""


def parse_json(text: str) -> dict:
    t = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j < i:
        raise Rejected("the answer wasn't JSON")
    try:
        obj = json.loads(t[i:j + 1])
    except json.JSONDecodeError as e:
        raise Rejected(f"the answer wasn't valid JSON ({e.msg})") from e
    if not isinstance(obj, dict):
        raise Rejected("the answer wasn't a JSON object")
    return obj


# ------------------------------------------------------------------ playbook
LESSONS_SYSTEM = (
    "You tidy a company's playbook of lessons. Merge lessons that say the same thing (duplicates or near-duplicates) "
    "into one clear lesson. When an older lesson is contradicted by a newer one, drop the older one. Keep every other "
    "lesson as it is. Never merge lessons whose \"when\" lists differ: they apply in different situations. Never "
    "invent advice. Answer with JSON only, no other text.")


def _lessons_prompt(batch: list[dict], name_of) -> str:
    rows = [{"id": l["id"], "topic": l.get("topic", ""), "date": time.strftime("%Y-%m-%d", time.localtime(l.get("ts", 0))),
             "by": name_of(l.get("author_id")), "when": sorted(l.get("triggers") or []), "text": l.get("text", "")}
            for l in batch]
    return ("Lessons (oldest first):\n" + json.dumps(rows, ensure_ascii=False, indent=0) + "\n\n"
            "Answer with this JSON:\n"
            '{"lessons": [{"from": ["<id>", ...], "topic": "<topic>", "text": "<lesson>"}],\n'
            ' "dropped": [{"id": "<id>", "replaced_by": "<id of the newer lesson that contradicts it>", "reason": "..."}]}\n'
            "Rules: every id above must appear exactly once, either in one lesson's \"from\" or in \"dropped\". "
            "A lesson that isn't merged is listed alone: {\"from\": [\"<its id>\"]}. A merged lesson lists every id it "
            "replaces and keeps the details of each. \"when\" lists the words that make a lesson apply ([] means always): "
            "only merge lessons with the same \"when\" list. Only drop a lesson when a newer one contradicts it.")


def _batches(lessons: list[dict]) -> list[list[dict]]:
    """Lessons grouped by topic (so related ones are side by side), packed into requests of at most BATCH_CHARS. Only
    lessons with the same trigger words share a request: those are the only ones that may be merged."""
    out, cur, size, key = [], [], 0, None
    when = lambda l: tuple(sorted(l.get("triggers") or []))   # noqa: E731
    for l in sorted(lessons, key=lambda l: (when(l), (l.get("topic") or "").lower(), l.get("ts", 0))):
        n = len(l.get("text", "")) + len(l.get("topic", "")) + 80
        if cur and (size + n > BATCH_CHARS or when(l) != key):
            out.append(cur)
            cur, size = [], 0
        cur.append(l)
        size += n
        key = when(l)
    if cur:
        out.append(cur)
    return out


def _sources(l: dict) -> list[dict]:
    return l.get("sources") or [{"id": l["id"], "author_id": l.get("author_id"), "ts": l.get("ts", 0)}]


def apply_lesson_plan(batch: list[dict], plan: dict, fate: dict | None = None) -> tuple[list[dict], int, int]:
    """Check the model's plan for one batch and build the new lessons. Returns (lessons, merged, dropped); raises
    Rejected when any lesson would be lost, an id is unknown or used twice, or the batch doesn't get smaller.
    fate, when given, gets what happened to each lesson that was replaced: id -> (merged_into | drop, successor id,
    reason)."""
    gone: dict[str, tuple[str, str, str]] = {}
    by_id = {l["id"]: l for l in batch}
    groups, dropped = plan.get("lessons"), plan.get("dropped") or []
    if not isinstance(groups, list) or not isinstance(dropped, list):
        raise Rejected('"lessons" and "dropped" must be lists')
    seen: set[str] = set()

    def claim(i) -> str:
        if not isinstance(i, str) or i not in by_id:
            raise Rejected(f"unknown lesson id {i!r}")
        if i in seen:
            raise Rejected(f"lesson {i} is used twice")
        seen.add(i)
        return i

    out, merged, kept_ids = [], 0, {}
    for g in groups:
        if not isinstance(g, dict) or not isinstance(g.get("from"), list) or not g["from"]:
            raise Rejected('each lesson needs a non-empty "from" list')
        ids = [claim(i) for i in g["from"]]
        if len(ids) == 1:
            lesson = by_id[ids[0]]                 # not merged: kept exactly as it was
        else:
            text = " ".join(str(g.get("text") or "").split())
            if not text:
                raise Rejected("a merged lesson has no text")
            srcs = [by_id[i] for i in ids]
            if len({frozenset(l.get("triggers") or []) for l in srcs}) > 1:
                raise Rejected("lessons with different trigger words were merged")
            newest = max(srcs, key=lambda l: l.get("ts", 0))
            topic = " ".join(str(g.get("topic") or newest.get("topic") or "general").split())[:60]
            sources = [s for l in srcs for s in _sources(l)]
            lesson = {"id": new_id("ls"), "ts": newest.get("ts", time.time()), "author_id": newest.get("author_id"),
                      "topic": topic, "text": redact(text[:LESSON_MAX]), "sources": sources, "merged_ts": time.time()}
            triggers = list(dict.fromkeys(w for l in srcs for w in l.get("triggers") or []))   # the union, in order
            if triggers:
                lesson["triggers"] = triggers
            merged += len(ids) - 1
            for i in ids:
                gone[i] = ("merged_into", lesson["id"], "")
        out.append(lesson)
        for i in ids:
            kept_ids[i] = lesson
    for d in dropped:
        if not isinstance(d, dict):
            raise Rejected("each dropped entry must be an object")
        i = claim(d.get("id"))
        newer = kept_ids.get(d.get("replaced_by"))
        if newer is None:
            raise Rejected(f"lesson {i} was dropped without naming a kept lesson that replaces it")
        if by_id[d["replaced_by"]].get("ts", 0) <= by_id[i].get("ts", 0):
            raise Rejected(f"lesson {i} was dropped for an older lesson")
        gone[i] = ("drop", newer["id"], redact(" ".join(str(d.get("reason") or "").split()))[:300])
    lost = [i for i in by_id if i not in seen]
    if lost:
        raise Rejected(f"{len(lost)} lesson(s) went missing without being merged ({', '.join(lost[:5])})")
    if len(out) > len(batch):
        raise Rejected("the playbook got longer")
    if len(out) < len(batch) and sum(len(l["text"]) for l in out) >= sum(len(l["text"]) for l in batch):
        raise Rejected("the playbook didn't get smaller")
    if fate is not None:
        fate.update(gone)
    return out, merged, len(dropped)


async def consolidate_lessons(org, brain, auto: bool) -> tuple[list[dict] | None, dict]:
    """New lesson list (None: unchanged) and what happened. Pinned lessons, and lessons the boss reverted in the last
    7 days, are left out: the model never sees them, so they are never edited or merged."""
    lessons = list(org.lessons)
    open_ = [l for l in lessons if not lesson_history.protected(org, l)]
    changed_ids: set[str] = set()
    info = {"before": len(lessons), "merged": 0, "dropped": 0, "rejected": [], "fate": {}, "changed_ids": changed_ids,
            "protected": len(lessons) - len(open_)}
    if len(open_) < 2:
        return None, info
    replace: dict[str, list[dict]] = {}       # first id of each changed batch -> its new lessons
    for batch in _batches(open_):
        if len(batch) < 2:
            continue
        if auto and org.compute.busy():        # other work arrived: leave the rest for next time
            break
        try:
            text = await _ask(brain, LESSONS_SYSTEM, _lessons_prompt(batch, org.name_of))
            fate: dict = {}
            new, merged, dropped = apply_lesson_plan(batch, parse_json(text), fate)
        except Rejected as e:
            info["rejected"].append(str(e))
            continue
        if merged or dropped:
            info["merged"] += merged
            info["dropped"] += dropped
            changed_ids |= {l["id"] for l in batch}
            replace[batch[0]["id"]] = new
            info["fate"].update(fate)
    if not changed_ids:
        return None, info
    out = [l for l in lessons if l["id"] not in changed_ids] + [l for new in replace.values() for l in new]
    out.sort(key=lambda l: l.get("ts", 0))
    info["after"] = len(out)
    return out, info


# ------------------------------------------------------------------ notebooks
NOTEBOOK_SYSTEM = (
    "You shorten the older part of a team leader's private notebook. Keep every commitment, decision, open thread, "
    "deadline, name and number; drop chatter, repetition and finished details. Copy the lines you are told to keep word "
    "for word. Answer with the shortened notes only: plain text, no preamble, no code fences.")

_BOSS = re.compile(r"\bboss\b", re.I)


def boss_lines(text: str) -> list[str]:
    """Lines about the boss (their decisions and wishes): these are kept word for word."""
    return [ln.strip() for ln in text.splitlines() if ln.strip() and _BOSS.search(ln)]


def split_notebook(text: str, keep_chars: int) -> tuple[str, str]:
    """(older part to summarise, newest part kept as is), split at a paragraph or line break."""
    if len(text) <= keep_chars:
        return "", text
    cut = len(text) - keep_chars
    for sep in ("\n\n", "\n"):
        i = text.find(sep, cut)
        if 0 < i < len(text) - 1:
            return text[:i], text[i:].lstrip("\n")
    return text, ""


def _clean_notes(text: str) -> str:
    t = (text or "").strip()
    m = re.fullmatch(r"```[a-z]*\s*(.*?)```", t, re.S)
    return (m.group(1) if m else t).strip()


def check_notebook(old: str, older: str, summary: str, new: str, cap: int) -> None:
    if not summary:
        raise Rejected("the summary was empty")
    if summary.lstrip().startswith(("{", "[")):
        raise Rejected("the summary wasn't plain notes")
    missing = [ln for ln in boss_lines(older) if ln not in summary]
    if missing:
        raise Rejected(f"{len(missing)} line(s) about the boss weren't kept word for word")
    if len(new) >= len(old):
        raise Rejected("the notebook didn't get shorter")
    if len(new) > cap:
        raise Rejected("the notebook is still over its limit")


async def consolidate_notebook(org, brain, a, cap: int) -> tuple[str | None, str]:
    """(new notebook or None, why not)."""
    old = a.notebook
    older, newest = split_notebook(old, int(cap * 0.3))
    if not older.strip():
        return None, "nothing old enough to summarise"
    keep = boss_lines(older)
    prompt = (f"Notebook of {a.name} ({a.title}), older part:\n<<<\n{older}\n>>>\n\n"
              f"Shorten it to at most {int(cap * 0.3):,} characters.")
    if keep:
        prompt += "\nCopy these lines exactly, word for word:\n" + "\n".join(keep)
    try:
        summary = _clean_notes(await _ask(brain, NOTEBOOK_SYSTEM, prompt))
        new = (summary + ("\n\n" + newest if newest.strip() else "")).strip()
        check_notebook(old, older, summary, new, cap)
    except Rejected as e:
        return None, str(e)
    return redact(new), ""


# ------------------------------------------------------------------ one run
def _write_backup(org, data: dict) -> Path:
    d = backup_dir(org)
    d.mkdir(parents=True, exist_ok=True)
    # Names sort in time order (the newest is the one "Undo" puts back), also for two clean-ups in the same second.
    now = time.time()
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{int(now * 1000) % 1000:03d}"
    path = d / f"cleanup-{stamp}.json"
    n = 1
    while path.exists():
        n += 1
        path = d / f"cleanup-{stamp}_{n}.json"
    path.write_text(redact(json.dumps(data, ensure_ascii=False, indent=1, default=str)), encoding="utf-8")
    for old in sorted(d.glob("cleanup-*.json"))[:-BACKUPS_KEPT]:
        try:
            old.unlink()
        except OSError:
            pass
    return path


def needs_work(org) -> bool:
    s = settings(org.cfg)
    limit = s["notebook_cap"] * s["notebook_pct"] / 100
    return len(org.lessons) >= 2 or any(a.alive and a.kind == "leader" and len(a.notebook or "") > limit
                                        for a in org.agents.values())


async def consolidate(org, auto: bool = False) -> str:
    """Run a clean-up now. Returns the one-line summary (also posted to the feed when something changed or a
    model answer was thrown away)."""
    st = _state(org)
    if st.lock.locked():
        raise CleanupError("A memory clean-up is already running.")
    async with st.lock:
        st.running = True
        org.bus.emit("memory", {"running": True})
        try:
            return await _consolidate(org, auto)
        finally:
            st.running = False
            org.bus.emit("memory", {"running": False})


async def _consolidate(org, auto: bool) -> str:
    st, s = _state(org), settings(org.cfg)
    brain = local_brain(org)
    if brain is None:
        st.last_note = "Skipped: Ollama isn't running (the clean-up only uses a free local model, never Claude)."
        raise CleanupError(st.last_note)
    _save_last_run(org, "running")
    t0 = time.time()
    lessons_before = list(org.lessons)
    retired_at_start = set(getattr(org, "retired_lessons", set()))
    marks_at_start = {l["id"]: _mark(org, l) for l in lessons_before}
    new_lessons, info = await consolidate_lessons(org, brain, auto)

    limit = s["notebook_cap"] * s["notebook_pct"] / 100
    notebooks: dict[str, dict] = {}
    nb_notes, rejected_nb = [], []
    for a in [a for a in org.agents.values() if a.alive and a.kind == "leader" and len(a.notebook or "") > limit]:
        if auto and org.compute.busy():
            break
        before = a.notebook
        new, why = await consolidate_notebook(org, brain, a, s["notebook_cap"])
        if new is None:
            if why != "nothing old enough to summarise":
                rejected_nb.append(f"{a.name}: {why}")
            continue
        if a.notebook != before:      # they rewrote it while the model was working: theirs wins
            continue
        notebooks[a.id] = {"name": a.name, "title": a.title, "before": before, "after": new}
        nb_notes.append(f"{a.name}'s notebook {len(before):,} → {len(new):,} characters")

    parts = []
    if new_lessons is not None:
        # Build from the playbook as it is now, replacing only the lessons the model merged or dropped: lessons recorded,
        # edited or brought back while it was working are kept exactly as they are now.
        known = {l["id"] for l in lessons_before}
        made = [l for l in new_lessons if l["id"] not in known]
        base = [l for l in org.lessons if l["id"] in known and l["id"] not in info["fate"]]   # fate: merged or dropped
        since = [l for l in org.lessons if l["id"] not in known]
        new_lessons = sorted(base + made, key=lambda l: l.get("ts", 0)) + since
        # The boss retired a lesson while the model was working: its merge result is out of date. Keep the playbook as it
        # is now (the retired lesson is already gone) and merge again next time, rather than risk losing one.
        if set(getattr(org, "retired_lessons", set())) - retired_at_start:
            new_lessons = None
        # Likewise when the boss edited, pinned or reverted a lesson the model was merging: theirs wins.
        elif any(_mark(org, lesson_history.live(org, i)) != marks_at_start.get(i) for i in info["changed_ids"]):
            new_lessons = None
    if new_lessons is not None:
        bits = [f"merged {info['merged']} duplicate{'s' * (info['merged'] != 1)}"] if info["merged"] else []
        if info["dropped"]:
            bits.append(f"dropped {info['dropped']} contradicted by newer ones")
        parts.append(f"Playbook: {len(lessons_before)} → {len(new_lessons)} lessons, {', '.join(bits)}")
    parts += nb_notes
    thrown = [f"playbook ({r})" for r in info["rejected"]] + [f"notebook of {r}" for r in rejected_nb]

    if new_lessons is None and not notebooks:
        summary = "Memory clean-up: nothing to change."
        if thrown:
            summary = "Memory clean-up: nothing changed; discarded the local model's answer for " + "; ".join(thrown) + "."
            org._feed("system", summary, from_id="system")
        st.last_note = summary
        _save_last_run(org, summary)
        return summary

    summary = "Memory clean-up: " + ". ".join(parts) + "."
    if thrown:
        summary += " Discarded the local model's answer for " + "; ".join(thrown) + "."
    backup = {"ts": time.time(), "summary": summary, "took_s": round(time.time() - t0, 1),
              "notebooks": notebooks}
    if new_lessons is not None:
        backup["lessons_before"] = lessons_before
        backup["lessons_after_ids"] = [l["id"] for l in new_lessons]
    path = _write_backup(org, backup)

    touched: list[str] = []
    if new_lessons is not None:
        org.lessons = new_lessons[-500:]
        touched = lesson_history.record_consolidation(org, lessons_before, org.lessons, info["fate"])
        org._write_playbook()
    for aid, nb in notebooks.items():
        a = org.agents.get(aid)
        if a:
            a.notebook = nb["after"]
            org.emit_agent(a)
    org._dirty = True
    org.audit("system", "memory_cleanup", "company", {"summary": summary, "backup": path.name})
    org._feed("system", summary + " Undo it from the Playbook tab.", from_id="system")
    _boss_lesson_notes(org, lessons_before, info["fate"], touched)
    org.bus.emit("playbook", {"count": len(org.lessons)})
    st.last_note = summary
    _save_last_run(org, summary)
    return summary


def _mark(org, l: dict | None):
    """What the boss can change about a lesson while the model works (None: it's gone from the playbook)."""
    if l is None:
        return None
    return (l.get("text"), tuple(l.get("triggers") or []), l.get("topic"), bool(l.get("pinned")),
            (getattr(org, "reverted_lessons", None) or {}).get(l.get("id")))


def _boss_lesson_notes(org, before: list[dict], fate: dict, touched: list[str]) -> None:
    """One feed line for each replaced lesson the boss had edited or reverted, linking to its history. Routine merges
    of lessons nobody touched get no line of their own."""
    old = {l["id"]: l for l in before}
    for i in touched[:5]:
        l, (act, _succ, _why) = old[i], fate[i]
        how = "merged it with similar lessons" if act == "merged_into" else "dropped it for a newer lesson"
        org._feed("system", f"Memory clean-up {how}: a lesson you {lesson_history.boss_touched(org, i)} "
                            f"([{l.get('topic', 'general')}] \"{l.get('text', '')[:120]}\"). Open its history to "
                            "compare versions or revert it.", from_id="system", lesson_id=i)
    if len(touched) > 5:
        org._feed("system", f"Memory clean-up also changed {len(touched) - 5} more lessons you edited or reverted. "
                            "Their histories are in the Playbook tab.", from_id="system")


# ------------------------------------------------------------------ undo
def undo(org) -> str:
    """Put back what the last clean-up replaced. Lessons recorded since are kept; a notebook its leader has rewritten
    since is left alone (the backup file keeps the old one)."""
    if _state(org).lock.locked():
        raise CleanupBusy("A memory clean-up is running right now. Wait for it to finish, then undo.")
    path = _latest_backup(org)
    if path is None:
        raise CleanupError("There's no memory clean-up to undo.")
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("undone_ts"):
        raise CleanupError("The last memory clean-up was already undone.")
    done, kept = [], []
    if "lessons_before" in data:
        before = data["lessons_before"]
        old_ids = {l["id"] for l in before} | set(data.get("lessons_after_ids") or [])
        since = [l for l in org.lessons if l["id"] not in old_ids]
        now_live = {l["id"]: l for l in org.lessons}
        # Retired since the clean-up: stay retired. A lesson in the playbook now is never "gone" (the boss reverted it).
        gone = set(getattr(org, "retired_lessons", set())) - set(now_live)
        before = [now_live.get(l["id"], l) for l in before]   # one changed since (edited, reverted) keeps its changes
        org.lessons = [l for l in before + since if l["id"] not in gone][-500:]
        lesson_history.record_undo(org, now_live, org.lessons)
        org._write_playbook()
        done.append(f"playbook back to {len(org.lessons)} lessons")
    for aid, nb in (data.get("notebooks") or {}).items():
        a = org.agents.get(aid)
        if not a:
            continue
        if a.notebook == nb["after"]:
            a.notebook = nb["before"]
            org.emit_agent(a)
            done.append(f"{a.name}'s notebook restored")
        else:
            kept.append(a.name)
    data["undone_ts"] = time.time()
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    org._dirty = True
    text = "Memory clean-up undone: " + (", ".join(done) or "nothing left to restore") + "."
    if kept:
        text += (f" Kept the current notebook of {', '.join(kept)} (rewritten since); the old one is in "
                 f".workforce/memory_backups/{path.name}.")
    org.audit("human", "memory_undo", "company", {"backup": path.name, "summary": text})
    org._feed("system", text, from_id="system")
    org.bus.emit("playbook", {"count": len(org.lessons)})
    _state(org).last_note = text
    return text


# ------------------------------------------------------------------ background
async def tick(org) -> str:
    """One look: run the clean-up if the GPU has been quiet long enough and it hasn't run lately. Returns why not."""
    s = settings(org.cfg)
    if s["idle_s"] <= 0:
        return "off"
    if _state(org).lock.locked():
        return "running"
    idle = org.compute.idle_for()
    if idle < s["idle_s"]:
        return "gpu busy"
    lr = last_run(org)
    if lr.get("ts") and time.time() - lr["ts"] < s["every_s"]:
        return "ran recently"
    if not needs_work(org):
        return "nothing to do"
    if local_brain(org) is None:
        return "no ollama"
    try:
        await consolidate(org, auto=True)
    except CleanupError as e:
        return str(e)
    return "ran"


async def run_forever(org) -> None:
    while True:
        await asyncio.sleep(CHECK_S)
        try:
            await tick(org)
        except asyncio.CancelledError:
            raise
        except Exception as e:     # say so once, keep checking
            errorlog.note("memory clean-up", e)
            if _state(org).last_note != f"Failed: {e}":
                _state(org).last_note = f"Failed: {e}"
                org._feed("alert", f"Memory clean-up failed: {e}", from_id="system")


def stop_now(org) -> None:
    """The business was paused: stop a clean-up that's running."""
    t = _state(org).task
    if t and not t.done():
        t.cancel()


def start_now(org) -> asyncio.Task:
    """The button: start a clean-up in the background (it can take a few minutes on a local model)."""
    st = _state(org)
    if org.halted:
        raise CleanupError("This business is paused. Unpause it to clean up its memory.")
    if st.lock.locked():
        raise CleanupError("A memory clean-up is already running.")
    if local_brain(org) is None:
        raise CleanupError("Ollama isn't running, so there's nothing to clean up with. The clean-up only uses a free "
                           "local model, never Claude.")

    async def go():
        try:
            await consolidate(org, auto=False)
        except CleanupError as e:
            org._feed("system", f"Memory clean-up: {e}", from_id="system")
        except Exception as e:
            errorlog.note("memory clean-up", e)
            org._feed("alert", f"Memory clean-up failed: {e}", from_id="system")

    st.task = asyncio.get_running_loop().create_task(go())
    return st.task
