"""The boss's own words, word for word. A leader may save something short the boss wrote as a Brain fact without asking; this
finds it in what the boss really wrote, so nothing anyone else worded passes for theirs.

Only whole messages count, with the whole question when it's an answer: a line on its own can say the opposite of what was
meant. Anything longer than a fact, a question, a password, a pick among options staff wrote, a directive the boss didn't
type (Directive.typed), or a chat message (it may only make sense beside the others) isn't saved like this: the leader
suggests the fact instead, and the boss approves it.
"""
from __future__ import annotations

import re

MAX_SAVED = 300             # as much as every prompt shows of a fact (brain.MAX_TEXT)
_SECRET = re.compile(r"(?i)pass(?:word|code|phrase|wd)|\b(?:pw|pwd|pin|log-?ins?|sign-?in|user ?names?|credentials?|secrets?|tokens?|2fa|otp)\b"
                     r"|\b(?:api|access|private|licen[cs]e|recovery|security)[\s_-]*(?:keys?|codes?)\b|\bkeys?\s*(?::|=|is\b)"
                     r"|\bcodes?\b\D{0,20}\d|(?:\d[ .-]?){9,}")      # a door code, a card, an ID number
_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})


def _plain(text: str) -> str:
    return " ".join(str(text or "").translate(_QUOTES).split())


def _sources(org) -> list[tuple[float, str, str, bool]]:
    """(when, the question it answers or "", the whole text, may it be saved), newest first."""
    from .decisions import by_workforce, choices, is_multi
    out = [(d.ts, "", d.text, True) for d in org.directives.values() if d.from_id == "human" and d.typed]
    out += [(float(m.get("ts") or 0), "", m["text"], False) for c in org.chats.values() for m in c["msgs"]
            if m.get("by") == "boss" and not m.get("source") and not m.get("answered_question")]
    for q in org.questions.values():
        if q.answered_by == "human" and q.status == "answered" and q.answer:
            own = by_workforce(q.__dict__)
            picked = q.checkin or q.kickoff_for or q.roadmap_for or own or is_multi(q.text, own) or choices(q.text, own)
            out.append((q.closed_ts or q.ts, _plain(q.text), q.answer, not picked))
    return sorted(out, key=lambda s: -s[0])


def find(org, words: str) -> tuple[str, float] | None:
    """What to save for these words of the boss's, and when they said it. None: they never wrote them, or the last time they
    did can't be saved as it stands."""
    want = _plain(words).strip(" \"'").rstrip(".!")
    if len(re.findall(r"\w", want)) < 3:
        return None
    look = re.compile(r"(?<!\w)" + re.escape(want) + r"(?!\w)", re.I)
    for when, about, text, may in _sources(org):
        said = _plain(text)
        if not look.search(said):
            continue
        out = "The boss said" + (f', on "{about}"' if about else "") + f": {said}"
        return (out, when) if may and "?" not in said and len(out) <= MAX_SAVED and not _SECRET.search(out) else None
    return None
