"""How well a saved fact or lesson fits the work at hand, by the words they share. A word few of them have (a model's or
a program's name) says more than one most of them have; everyday words and the words any rule holds say nothing."""
from __future__ import annotations

import math
import re

from .found_tools import COMMON, NOT_A_KIND, _stem, _words

MIN = 1.5               # below this score it only shares a few ordinary words
PART = 0.3              # ...unless what it shares is this much of what it's about ("Never use red." and red)
RULE_WORDS = _words("never always must ask asks get gets use uses")       # in any rule and any brief: they match nothing


def kind(text: str) -> set[str]:
    """The words that tell what it's about, in any language with spaces between its words."""
    return {_stem(w) for w in re.findall(r"[^\W_]{3,}", text.lower()) if w not in COMMON} - NOT_A_KIND - RULE_WORDS


def fits(about: dict[str, set[str]], words: set[str], named: set[str] = frozenset(),
         least: int = 1, loose: bool = False) -> dict[str, tuple[float, bool]]:
    """{id: (score, whether its match is most telling)} of those that fit. about: each one's words. named: the words of the
    task's title, which count twice. least: one with fewer telling words counts as if it had this many.
    loose: also those that share any telling word at all."""
    words, have = words | named, {}
    for ws in about.values():
        for w in ws:
            have[w] = have.get(w, 0) + 1
    worth = {w: math.log((len(about) + 1) / n) for w, n in have.items()}
    out = {}
    for i, every in about.items():
        both = words & every
        if not both:
            continue
        shared = sum(worth[w] for w in both)
        part = shared / (sum(worth[w] for w in every) or 1)
        score = (shared + sum(worth[w] for w in both & named)) / math.sqrt(min(max(len(every), least), 16))   # a long one isn't held against it
        # A word in the title that hardly any other has is enough by itself.
        if loose or part >= PART or any(have[w] <= 2 for w in both & named) or score >= MIN and (len(both) > 1 or both & named):
            out[i] = (score, part >= PART)
    return out
