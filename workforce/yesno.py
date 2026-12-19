"""Reading the boss's answer to a question Workforce acts on by itself (run this, send this, raise the budget). Only a plain
choice counts: "A", "A: <that option's words>", or a short yes with nothing else in it. "OK hold on, don't do that yet" and
"A bit more thought first" start like a yes and aren't one, and what a wrong guess sets off can't always be undone."""
from __future__ import annotations

import re

_CORE = {"yes", "yep", "yeah", "y", "ok", "okay", "sure", "go", "do", "approve", "approved", "allow", "allowed"}
_POLITE = {"it", "this", "that", "ahead", "please", "thanks", "thank", "you", "fine", "good", "looks", "for", "now", "once",
           "that's", "that\u2019s", "sounds", "great", "perfect", "of", "course"}      # not "all": "OK, that's all for now"


def words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+(?:['\u2019][^\W_]+)*%?", str(text or "").lower())


def picked(answer: str, options: dict[str, str]) -> str:
    """The key of the option the boss picked, or "". options: {"A": "Raise it by 50%"}. After the letter only that option's
    own words count, from the start ("C: Approve always")."""
    m = re.match(r"\s*([a-z])(?![^\W_])[\s).:,\-\u2013\u2014]*(.*)$", str(answer or ""), re.I | re.S)
    key = m[1].upper() if m else ""
    if key not in options:
        return ""
    rest = words(m[2])
    own = rest == words(options[key])[:len(rest)] or key == "A" and set(rest) <= _CORE | _POLITE      # "A, go ahead"
    return key if own and "?" not in m[2] else ""


def plain_yes(answer: str, extra: str = "") -> bool:
    """ "yes", "ok, go ahead", "sure, do it please": nothing but a yes. extra: more words that are part of one here."""
    said = set(words(answer))
    return bool(said & _CORE) and said <= _CORE | _POLITE | set(extra.split()) and "?" not in str(answer)
