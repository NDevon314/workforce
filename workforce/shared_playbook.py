"""The shared Playbook: lessons every business on this computer reads.

Each business learns its own lessons (org.lessons). A lesson that would help any business, such as how the boss likes
things or how to work well, can be shared: staff suggest it, the boss approves it, and from then on every business gets
it, new ones too. Nothing a business learned reaches another one without the boss's yes, except facts about the computer
they all run on (COMPUTER): which drive the boss wants big files on, what crashes it. Those count at once, a few short
ones, said in the feed, and the boss can stop any of them in the Playbook tab.

An entry is {id, topic, text, original, triggers, status, company_id, company, by, ts}. status:
- "suggested": waiting for the boss, in nobody's prompts
- "active": in every business's prompts (Org.relevant_lessons)
- "declined" / "retired": kept only so the same lesson isn't suggested again

It's one file next to the businesses' folders (shared-playbook.json), outside every business's own folder, so staff
can't write to it and deleting a business doesn't take its shared lessons along."""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

from .found_tools import private
from .models import OrgError, new_id
from .secrets import redact

MAX_TEXT = 600               # the same cap as a business's own lesson
MAX_ACTIVE = 100
COMPUTER = "this computer"   # the topic of those facts
MAX_FACTS, MAX_FACT = 12, 250     # they're in every prompt, so few and short
MAX_SUGGESTED = 20           # waiting for the boss; more than this and new suggestions are dropped
MAX_GONE = 300               # declined and retired ones remembered


def same(text: str) -> str:
    """The text as compared: case, spacing and a final full stop don't make a different lesson."""
    return " ".join(str(text or "").split()).lower().rstrip(".")


def _clean(text) -> str:
    text = " ".join(str(text or "").split())
    if not text:
        raise OrgError("A shared lesson needs some text.")
    return redact(text[:MAX_TEXT])


def _checked(rows: list) -> tuple[list[dict], int]:
    """The usable entries, each with every field and each lesson once, and how many rows were dropped."""
    good, ids, texts = [], set(), set()
    order = {"active": 0, "suggested": 1}       # of two with the same words, the shared one stays
    for at, e in sorted(((i, e) for i, e in enumerate(rows) if isinstance(e, dict)),
                        key=lambda x: order.get(str(x[1].get("status")), 2)):
        text = e.get("text")
        if (not isinstance(e.get("id"), str) or not e["id"] or not isinstance(text, str) or not text.strip()
                or e.get("status") not in ("suggested", "active", "declined", "retired")
                or e["id"] in ids or same(text) in texts):
            continue
        ids.add(e["id"])
        texts.add(same(text))
        s = {k: e[k] if isinstance(e.get(k), str) else "" for k in ("topic", "original", "company_id", "company", "by")}
        ts = e.get("ts")
        good.append({"at": at, **s, "id": e["id"], "text": text, "status": e["status"], "topic": s["topic"] or "general",
                     "original": s["original"] or text,
                     "triggers": [t for t in e.get("triggers") or [] if isinstance(t, str)]
                     if isinstance(e.get("triggers"), list) else [],
                     "ts": float(ts) if isinstance(ts, (int, float)) and not isinstance(ts, bool) and abs(ts) < 1e11 else 0.0})
    good.sort(key=lambda e: e.pop("at"))        # as they were in the file
    return good, len(rows) - len(good)


class SharedPlaybook:
    def __init__(self, path: Path, on_change=None):
        self.path, self.on_change = Path(path), on_change
        self.entries: list[dict] = []
        self.names = lambda: ()      # what the owner's businesses are called: never in a fact for all of them
        self.problem = ""            # the file couldn't be read: nothing is written over it this session
        self._load()

    # ------------------------------------------------------------------ the file
    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            rows = data["lessons"]
            if not isinstance(rows, list):
                raise ValueError("no list of lessons")
        except FileNotFoundError:
            return
        except OSError as e:
            self.problem = f"Couldn't read {self.path.name} ({e}). Restart Workforce once the file can be opened."
            return
        except (ValueError, KeyError, TypeError):
            bad = self.path.with_name(f"{self.path.name}.bad-{int(time.time())}")
            try:
                os.replace(self.path, bad)
            except OSError as e:
                self.problem = f"{self.path.name} is damaged and couldn't be set aside ({e})."
            return
        self.entries, lost = _checked(rows)
        if lost:             # someone edited it by hand, or it's half damaged: use what's good, keep the file as it was
            try:
                shutil.copy2(self.path, self.path.with_name(f"{self.path.name}.bad-{int(time.time())}"))
            except OSError as e:
                self.problem = f"Part of {self.path.name} can't be read, and a copy couldn't be saved ({e})."

    def _save(self, entries: list[dict]) -> None:
        """Write first, then switch over: a change that can't be saved didn't happen."""
        if self.problem:
            raise OrgError(self.problem)
        gone = [e for e in entries if e["status"] in ("declined", "retired")]
        drop = {e["id"] for e in sorted(gone, key=lambda e: e.get("ts") or 0)[:-MAX_GONE]}
        entries = [e for e in entries if e["id"] not in drop]
        tmp = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps({"version": 1, "lessons": entries}, indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            raise OrgError(f"Couldn't save the shared Playbook: {e}")
        self.entries = entries
        if self.on_change:
            self.on_change()

    # ------------------------------------------------------------------ reading
    def active(self) -> list[dict]:
        return [e for e in self.entries if e["status"] == "active"]

    def facts(self) -> list[dict]:
        return [e for e in self.active() if e["topic"] == COMPUTER and len(e["text"]) <= MAX_FACT
                and not private(e["text"], self.names())][:MAX_FACTS]

    def visible(self) -> list[dict]:
        """What the Playbook tab shows: waiting for the boss, and shared."""
        return [dict(e) for e in self.entries if e["status"] in ("suggested", "active")]

    def get(self, entry_id: str) -> dict:
        for e in self.entries:
            if e["id"] == entry_id:
                return e
        raise OrgError(f"No shared lesson {entry_id}")

    def find(self, text: str) -> dict | None:
        """The entry with these words, now or as first written: a shared one first, then one that's waiting."""
        want = same(text)
        hits = [e for e in self.entries if want in (same(e["text"]), same(e.get("original")))]
        return min(hits, key=lambda e: {"active": 0, "suggested": 1}.get(e["status"], 2), default=None)

    # ------------------------------------------------------------------ changes
    def _room(self) -> None:
        if len(self.active()) >= MAX_ACTIVE:
            raise OrgError(f"The shared Playbook is full ({MAX_ACTIVE} lessons). Stop sharing an old one first.")

    def add(self, org, topic: str, text: str, triggers=None, *, by: str = "human", suggested: bool = False,
            quiet: bool = False) -> dict:
        """Share a lesson (the boss), or suggest one. A lesson that's already here isn't added twice, and one the boss
        turned down or stopped sharing comes back only when the boss shares it."""
        text = _clean(text)
        e = self.find(text)
        if e and (suggested or e["status"] == "active"):
            return e
        if e:         # one that was waiting keeps the boss's own edit of it
            return self._set(org, e["id"], "shared_lesson_add", status="active",
                             text=e["text"] if e["status"] == "suggested" else text)
        if suggested and sum(1 for x in self.entries if x["status"] == "suggested") >= MAX_SUGGESTED:
            raise OrgError(f"{MAX_SUGGESTED} shared lessons are already waiting for the boss.")
        if not suggested:
            self._room()
        # Reusing an ID would cause the loader to discard a lesson on restart.
        used = {entry["id"] for entry in self.entries}
        for _ in range(10):
            entry_id = new_id("sl")
            if entry_id not in used:
                break
        else:
            raise OrgError("Could not assign a unique lesson ID. Please try again.")
        e = {"id": entry_id, "topic": redact(" ".join(str(topic or "").split())[:60]) or "general", "text": text,
             "original": text, "triggers": org.clean_triggers(triggers), "status": "suggested" if suggested else "active",
             "company_id": org.company_id or "", "company": org.company_name or "", "ts": time.time(),
             "by": "human" if by == "human" else org.name_of(by)}
        self._save([*self.entries, e])
        org.audit(by, "shared_lesson_suggest" if suggested else "shared_lesson_add", e["id"], {"text": text})
        if suggested and not quiet:
            org._feed("system", f"{org.name_of(by)} suggests a lesson for all your businesses: \"{text}\". "
                                "Approve it in the Playbook tab.", from_id=by)
        return e

    def add_fact(self, org, by: str, text: str) -> dict:
        """Staff learned something about the computer itself. One that's known, or that the boss stopped, isn't added."""
        text = _clean(text)
        if len(text) > MAX_FACT:
            raise OrgError(f"Keep a fact about this computer under {MAX_FACT} characters.")
        if private(text, (org.company_name, *self.names())):
            raise OrgError("Every business reads this: leave out names of businesses, people's details and folder paths.")
        known = self.find(text)
        if not known and len(self.facts()) >= MAX_FACTS:
            raise OrgError(f"There are already {MAX_FACTS} facts about this computer. Tell the boss if this one matters more.")
        if known and known["status"] != "suggested":
            return known
        e = known or self.add(org, COMPUTER, text, by=by, suggested=True, quiet=True)
        e = {**e, "status": "active", "topic": COMPUTER, "ts": time.time()}
        self._save([e if x["id"] == e["id"] else x for x in self.entries])
        org.audit(by, "computer_fact_add", e["id"], {"text": text})
        org._feed("system", f"{org.name_of(by)} noted for all your businesses, about this computer: \"{text}\". "
                            "Not right? Stop sharing it in the Playbook tab.", from_id=by)
        return e

    def _set(self, org, entry_id: str, action: str, **change) -> dict:
        old = self.get(entry_id)
        if change.get("status") == "active" and old["status"] != "active":
            self._room()
        new = {**old, **change, "ts": time.time()}
        self._save([new if e["id"] == entry_id else e for e in self.entries])
        org.audit("human", action, entry_id, {"before": old["text"], "after": new["text"]})
        return new

    def _in(self, entry_id: str, *status: str) -> dict:
        e = self.get(entry_id)
        if e["status"] not in status:
            raise OrgError("That lesson has changed since you opened the page. Look at the Playbook again.")
        return e

    def approve(self, org, entry_id: str, text: str) -> dict:
        """text: the words the boss was looking at. Changed since then (on another device): they read it again first."""
        e = self._in(entry_id, "suggested", "active")
        if e["text"] != text:
            raise OrgError("That lesson's words have changed since you opened the page. Read it again, then approve it.")
        if e["status"] == "active":      # tapped twice, or on two devices
            return e
        return self._set(org, entry_id, "shared_lesson_approve", status="active")

    def decline(self, org, entry_id: str) -> dict:
        self._in(entry_id, "suggested")
        return self._set(org, entry_id, "shared_lesson_decline", status="declined")

    def retire(self, org, entry_id: str) -> dict:
        self._in(entry_id, "active")
        return self._set(org, entry_id, "shared_lesson_retire", status="retired")

    def edit(self, org, entry_id: str, text: str) -> dict:
        self._in(entry_id, "suggested", "active")
        text = _clean(text)
        other = self.find(text)
        if other and other["id"] != entry_id and other["status"] in ("suggested", "active"):
            raise OrgError("That lesson is already in the shared Playbook.")
        return self._set(org, entry_id, "shared_lesson_edit", text=text)
