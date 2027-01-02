"""The decision inbox: every open question to the boss, across all businesses, in one list (GET /api/decisions).
(inbox.py is something else: the watched email inbox, which owns /api/inbox.)

- `options(text)` reads the answer choices out of a question: "A) ...", "B: ..." or "A · Go". An option is recommended
  only when its remark says so: "(recommended", "- recommended: ..." ("no longer recommended" doesn't count). A remark
  that names a letter ("B) CAD - recommended: A") marks that letter. Anything unclear marks nothing, because accepting
  acts on it.
- `parse(text)` is the one rule, for the Inbox, the question cards and phone notifications, for whether a question
  holds several decisions ("29 open site decisions, reply '1A 2A…'"): `multi`, with `items: [{n, title, options}]`. An
  item with no options needs typed input. `ambiguous` means no reliable form can be built (the numbering restarts
  or is missing, or it's unclear whose options they are): no buttons and no form, the boss answers in words.
- `settle` runs on every answer from the boss to such a question. Codes ("1A 2B") mean nothing to an agent reading
  them later, so they're spelled out ("1A Currency: USD"), and the question with its answer is saved in
  docs/boss-decisions/<question id>.md. Agents can't edit it with their file tools, `saved` puts it back if a command
  changed it, and read_file builds the text from the question: the answer there is the truth, the file a copy. The asker's event and later briefings give that path. Raising the briefing's clip
  instead would repeat up to 15 long answers in every turn of a local model with a 16k context; a file costs one line
  and loses nothing.
- Questions Workforce writes itself (plans, goal and eval proposals, guardrail exceptions, budgets, approvals, email
  drafts) end with their options, after text an agent or a stranger wrote. Only that closing block is read, so a line
  such as "A) Send it (recommended)" inside a drafted email can't pass for the real option A.
- `accept_recommended(orgs, ids)` answers each listed question with its recommended option, through Org.answer, so
  every hook runs exactly as if the boss had tapped the button. Anything unclear is skipped, with the reason.
"""
from __future__ import annotations

import os
import re
import time
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

STALE_AFTER_S = 24 * 3600
MAX_ACCEPT = 200
FILL_MAX = 2000
BOSS = (None, "", "human")
ADDED = "The boss added, in their own words"     # the line a note typed on a question card gets on its answer

# "A) Go", "B: Change it", "- C) Stop", "**A)** Matte", "Option B - Gloss", "A · Go", "A. Matte", "Option A (recommended): now",
# "### Option A: Matte". Keys A to H.
_OPT_LINE = re.compile(r"^(?P<ind>\s*)(?P<bul>[-*\u2022]\s+)?(?:#{1,6}\s+)?(?:\*\*)?(?:(?i:option)\s+)?\(?(?P<key>[A-Ha-h])(?:\*\*)?"
                       r"(?:\s*(?:\)|:|\u00b7)|\.(?=\s)|\s+[-\u2013\u2014](?=\s)"
                       r"|(?=\s*\(\s*(?i:recommended)[^()]*\)\s*:))\s*(?:\*\*)?\s*(?P<label>\S.*)$")
# "1) Currency", "2. Domain", "3: Host", "- **3)** Legal name", "(4) Ink"; not "2.5 kg".
# With a prefix the mark after the number is optional: "Q1. Currency", "#1 Currency", "### 1. Currency".
_ITEM_LINE = re.compile(r"^\s*(?:[-*\u2022]\s+)?(?:\*\*)?(?:(?:\#{1,6}\s+(?:\*\*)?|\#\s?|(?:\#{1,6}\s+)?(?:\*\*)?(?i:question|item|decision|q)\s*\#?)"
                        r"(?P<p>\d{1,3})(?![\w.]*\d)(?:\*\*)?\s*[).:]?|\(?(?P<b>\d{1,3})(?:\*\*)?(?:\)|[.:](?=[\s*]|$)))"
                        r"(?:\s|\*\*|$)\s*(?:\*\*)?\s*(?P<body>.*)$")
# A further option on the same line: "A) USD B) CAD", "(A) USD (B) CAD".
_INLINE = re.compile(r"(?:^|(?<=[\s:;,/|]))\(?(?:\*\*)?(?P<key>[A-Ha-h])\)(?:\*\*)?\s*")
# A recommendation opens the label or a remark: "(recommended", ", recommended", "- recommended: ...", "my recommended".
_REC = re.compile(r"(?P<pre>^\W*|\(\s*|[,;\u2013\u2014]\s*|(?:^|(?<=\s))-\s*|\b(?=my\s))[*_]*(?P<my>my\s+)?recommended\b"
                  r"(?!\s+against\b)(?!\s*\?)(?P<colon>[*_]*\s*:)?", re.I)
_REC_END = re.compile(r"\s*(?:[*_,;.!)\]\u2013\u2014-]|$)")                  # what may follow one with no colon or bracket
_NEGATED = re.compile(r"\b(?:not|never|least|less|no\s+longer|previously|formerly|once|un|non)\s*$|n['\u2019]t\s*$", re.I)
_REC_TAIL = re.compile(r"recommend\w*[^\w)]*(?:option\s+)?$", re.I)          # ends with "... recommended: "
_REC_LINE = re.compile(r"^\W*(?:my\s+)?(?:recommended|recommendations?)\s*:\s*(?P<rest>\S.*)$", re.I)
_LETTER = re.compile(r"(?:(?i:option|choice)\s+)?\(?\**(?P<key>[A-H])(?![\w'\u2019]|-\w)\**\)?\s*(?P<after>.*)", re.S)
_MORE = re.compile(r"(?:[/,&+]|or\b|and\b)\s*\(?[A-H](?![\w'\u2019])")   # "A or B"
_WHY = re.compile(r"(?:because|since|as|for|if|unless|so)\b")             # "A because ...", not "A good match"
_CODES = re.compile(r"(?:\d{1,3}\s*[A-Ha-h]\b[\s,;.]*)+")
_TYPE_IN = re.compile(r"^\W*type\s+in\b\W*", re.I)
# An item that asks the boss to type: "Type in: name", "Your email (type in)", "Legal name: type in: the registered one".
# Not "Buyers can type in a name".
_ASKS_TYPING = re.compile(r"(?:^\W*|[:(\u2013\u2014]\s*|\s-\s+)type\s+in\b|\btype\s+in\W*$", re.I)


def _remarks(text: str):
    """The recommendation remarks in a label or title: (where it starts, where it ends, in brackets or not, colon)."""
    for m in _REC.finditer(text):
        paren = m["pre"].startswith("(")
        if not paren and _NEGATED.search(text[:m.start()]):      # "Do not (recommended)" recommends "Do not"
            continue            # "not my recommended", "previously - recommended"
        if not (paren or m["my"] or m["colon"] or _REC_END.match(text, m.end())):
            continue            # "Recommended settings" is a name, not a remark
        yield m.start(), m.end(), paren, bool(m["colon"])


def _clean(label: str) -> str:
    return re.sub(r"[\s/|;,\u00b7\u2013\u2014-]+$", "", label.replace("**", "").strip())


def plain_label(label: str) -> str:
    """The choice without its recommendation remark: "USD (recommended, most buyers)" -> "USD"."""
    for start, _, paren, _ in _remarks(label):
        rest = re.sub(r"^\([^()]*\)?", "", label[start:]) if paren else ""
        return _clean(label[:start].rstrip() + rest).lstrip(" :") or _clean(label)
    return _clean(label)


def _named(rest: str) -> str:
    """The letter a recommendation names: "A", "" (it names none) or "?" (unclear)."""
    if re.match(r"\d{1,3}\s*[A-H]\b", rest):
        return "?"
    m = _LETTER.match(rest)
    if not m:
        return ""
    if _MORE.match(m["after"]) or (m["key"] == "A" and re.match(r"\w", m["after"]) and not _WHY.match(m["after"])):
        return "?"              # "A or B"; "A good match for mugs" (an article, or a letter?)
    return m["key"]


def _split(text: str, first: str = "") -> tuple[str, list[dict], bool]:
    """(text before the first option, options, unclear) of a line holding one or more options in order. With `first`,
    the line already began with that option and `text` follows its marker. A key inside brackets ("see B) below") is
    part of the label. unclear: a key is out of order, so a label may hold a second option."""
    marks, start, odd = ([(first.upper(), 0, 0)] if first else []), 0, False
    for m in _INLINE.finditer(text):
        want = chr(ord(marks[-1][0]) + 1) if marks else "A"
        before = text[start:m.start()]
        if before.count("(") > before.count(")"):
            continue
        if _REC_TAIL.search(before) and (m["key"].upper() != want or not re.match(r"\w", text[m.end():])):
            continue            # "... recommended: A)" names an option, it doesn't start one
        if m["key"].upper() == want:
            marks.append((want, m.start(), m.end()))
            start = m.end()
        elif marks and m["key"].isupper():
            odd = True
    if not marks:
        return text, [], False
    ends = [m[1] for m in marks[1:]] + [len(text)]
    opts = [{"key": k, "raw": text[b:e], "shared": len(marks) > 1} for (k, _, b), e in zip(marks, ends) if text[b:e].strip()]
    return text[:marks[0][1]], opts, odd


def _mark(raws: list[dict], said: list[str] = (), title: str = "", unclear: bool = False) -> list[dict]:
    """The finished options, with the recommended one marked. said: letters named elsewhere ("Recommended: B")."""
    own, named = set(), set(said)
    for _, end, _, _ in _remarks(title):
        named.add(_named(title[end:].lstrip(" \t:=*-\u2013\u2014")))
    for i, o in enumerate(raws):
        others = [plain_label(x["raw"]).lower() for x in raws if x is not o]
        for _, end, paren, colon in _remarks(o["raw"]):
            rest = o["raw"][end:].lstrip(" \t:=*-\u2013\u2014")
            name = _named(rest)
            if name:
                named.add(name)
            elif any(len(x) > 1 and re.match(re.escape(x) + r"(?!\w)", rest.lower()) for x in others):
                named.add("?")      # it names another option by its words
            elif paren or not colon or (rest and not (o["shared"] and i == len(raws) - 1)):
                own.add(o["key"])
            else:
                named.add("?")      # "A) USD B) CAD. Recommended: the first one": about the line, not about B
    named.discard("")
    if unclear or named - {o["key"] for o in raws} or (named and len(named | own) > 1):
        own, named = set(), set()
    return [{"key": o["key"], "label": _clean(o["raw"]), "recommended": o["key"] in own | named} for o in raws]


def _add(opts: list[dict], new: list[dict]) -> bool:
    """Add options; True when a key was already there (two lists run together)."""
    twice = False
    for o in new:
        if any(x["key"] == o["key"] for x in opts):
            twice = True
        else:
            opts.append(o)
    return twice


def _is_set(opts: list[dict]) -> bool:
    """Two or more choices from A, not just the letters in a sentence ("reply A) or B) please")."""
    return len(opts) > 1 and opts[0]["key"] == "A" and not re.fullmatch(r"\W*(?:or|and)?\W*", opts[0]["raw"], re.I)


# Anything that looks like an option marker, in more spellings than the form can read: "A)", "[A]", "A.", "A:", "A - ".
_MARKER = re.compile(r"(?:^|(?<=[\s:;,/|\[(]))[(\[]?\**(?P<key>[A-Ha-h])\**(?P<sep>[)\]]|\s?[.:=\u00b7](?=\s)|\s[-\u2013\u2014](?=\s))")


def _bare(text: str) -> str:
    """The text without a mention of the choices themselves: "Reply A) or B)"."""
    return re.sub(r"\b([A-H])\)?\s*(?:,|/|or|and)\s*\(?[A-H]\b\)?", " ", text)


def _sets_seen(lines: list[str], loose: bool = True) -> int:
    """How many lists of options the lines seem to hold: how often both "A" and "B" turn up as markers. Used only to
    notice a list the rules below missed. loose: count "A:", "A." and "A -" too, not just "A)" and "[A]"."""
    count = {"A": 0, "B": 0}
    for line in lines:
        if _REC_LINE.match(line):
            continue
        om, start = _OPT_LINE.match(line), 0
        own = om["key"].upper() if om else ""
        line = _bare(line)
        for m in _MARKER.finditer(line):
            key, before = m["key"].upper(), line[start:m.start()]
            if before.count("(") > before.count(")") or _REC_TAIL.search(before):
                continue
            if m["sep"] not in (")", "]") and (not loose or m["key"].islower() or (key == own and start)):
                continue        # "a - b"; "A) Plan A: the cheap one"
            start = m.end()
            if key in count:
                count[key] += 1
    return min(count.values())


def _run(text: str) -> str:
    """The first letter of two choices in a row on one line ("Domain: C) x.com D) x.io" -> "C"), or ""."""
    text, last, start = _bare(text), "", 0
    for m in _INLINE.finditer(text):
        before = text[start:m.start()]
        if before.count("(") > before.count(")"):
            continue
        if last and ord(m["key"].upper()) == ord(last) + 1 and before.strip():
            return last
        last, start = m["key"].upper(), m.end()
    return ""


def _section(rows: list[dict]) -> dict:
    """One run of option lines, read together: {opts, twice, odd, single, lines}. twice: it holds more than one list.
    single: one option a line. lines: what's left to check for lists that were missed."""
    out = {"opts": [], "twice": False, "odd": False, "single": True, "lines": []}
    keys = [r["key"] for r in rows]
    if len(set(keys)) < len(keys):
        # "Option A: cheaper. Option B: costs more." explains the list that has a line for each: not an option itself.
        about = [r for r in rows if not r["hard"] and _sets_seen([r["line"]]) and keys.count(r["key"]) > 1]
        if about and len(about) < len(rows):
            rows = [r for r in rows if r not in about]
            keys = [r["key"] for r in rows]
            out["lines"] += [r["line"] for r in about]
    blocks = [r["block"] for r in rows]
    out["twice"] = sum(blocks.count(b) > 1 for b in set(blocks)) > 1       # two lists, a title between them
    for r in rows:
        inner = {m["key"].upper() for m in _INLINE.finditer(r["label"])}
        if _is_set(_split(_bare(r["label"]))[1]):
            out["twice"] = True                 # "A) Currency: A) USD B) CAD"
        if inner and inner <= set(keys):        # "A) Matte, unlike B) it hides prints": B has its own line
            opts, odd = [{"key": r["key"], "raw": r["label"], "shared": False}], False
            out["lines"].append(f"{r['key']}) -")
        else:
            _, opts, odd = _split(r["label"], r["key"])
            out["lines"].append(r["line"])
        out["single"] &= len(opts) == 1
        out["odd"] |= odd
        out["twice"] |= _add(out["opts"], opts)
    return out


def parse(text: str) -> dict:
    """{"options": [{key, label, recommended}], "items": [{n, title, options}], "multi": bool, "ambiguous": bool}.
    multi: the question holds more than one list of options, or a numbered line has its own ("1) Currency: A) USD B)
    CAD") or asks for typing ("Type in: ..."). `items` is filled only when every list belongs to a number; otherwise
    it's ambiguous. Numbered lines without options are context ("We finished: 1. Cover 2. Interior" and then "A) Ship
    B) Wait" is one choice), or typed-input items of a multi question."""
    top: list[dict] = []                # option lines before any numbered line
    items: list[dict] = []
    said: list[str] = []
    codes: dict[int, str] = {}
    prose: list[tuple] = []             # lists inside a line that's neither an option nor numbered: "Currency: A) USD B) CAD"
    runs: list[str] = []
    other: list[str] = []
    block = 0
    for line in str(text or "").splitlines():
        om = _OPT_LINE.match(line)
        im = None if om else _ITEM_LINE.match(line)
        if om:
            row = {"key": om["key"].upper(), "label": om["label"], "line": line, "block": block,
                   "hard": line[om.end("key"):].lstrip("* ").startswith(")"), "indented": bool(om["ind"])}
            (items[-1]["rows"] if items else top).append(row)
            continue
        if rm := (None if im else _REC_LINE.match(line)):
            if _CODES.fullmatch(rm["rest"]):
                codes = {int(n): k.upper() for n, k in re.findall(r"(\d{1,3})\s*([A-Ha-h])\b", rm["rest"])}
            elif items and (items[-1]["inline"] or items[-1]["rows"]):
                items[-1]["said"].append(_named(rm["rest"]))
            else:
                said.append(_named(rm["rest"]))
            continue
        other.append(line)
        if im:
            title, opts, skipped = _split(im["body"])
            if _TYPE_IN.match(title):
                title, opts, skipped = im["body"], [], False      # "29) Type in: a) legal name b) email"
            else:
                runs.append(_run(im["body"]))
            items.append({"n": int(im["p"] or im["b"]), "title": title, "inline": opts, "rows": [], "odd": skipped,
                          "loose": not opts and _sets_seen([line]) > 0, "said": []})
            continue
        found = _split(line)
        runs.append(_run(line))
        if _is_set(found[1]):
            prose.append(found)
        elif items and not items[-1]["title"].strip():
            items[-1]["title"] = line.strip()                  # "Q1." with its title on the next line
        if re.match(r"#|\*\*|\S.*[:?]\W*$", line):
            block += 1                                         # a title: options after it may be another list
    plain = {"options": [], "items": [], "multi": False, "ambiguous": False}
    unclear = {**plain, "multi": True, "ambiguous": True}
    head = _section(top)
    for it in items:
        it["sec"] = _section(it["rows"])
        it["after"] = it["sec"]["opts"]
        it["odd"] |= it["sec"]["odd"]
    inline = [it for it in items if it["inline"]]
    after = [it for it in items if it["after"]]
    typed = [it for it in items if not it["inline"] and _ASKS_TYPING.search(it["title"])]
    last_only = not inline and bool(after) and after[0] is items[-1]     # only the last numbered line has options under it
    secs = [x for x in (head, *(it["sec"] for it in items)) if x["opts"]]
    lists = [*(x[1] for x in prose), *(x["opts"] for x in secs), *(it["inline"] for it in inline)]
    runs = [r for r in runs if r]
    clean = len(lists) == len(secs) == 1 and secs[0]["single"] and _is_set(secs[0]["opts"]) and not any(it["loose"] for it in items)
    seen = _sets_seen(other + [x for sec in (head, *(it["sec"] for it in items)) for x in sec["lines"]], loose=not clean)
    if (any(x["twice"] for x in secs) or (prose and len(lists) > 1) or seen > max(1, sum(map(_is_set, lists)))
            or (any(r != "A" for r in runs) and len(runs) + len(secs) > 1)):
        return unclear                  # more lists of options than the numbers account for
    if not inline and not typed and (not after or (last_only and (len(items) == 1 or not items[-1]["rows"][0]["indented"]))):
        raws, odd = list(head["opts"]), head["odd"]
        for it in after:        # they're the question's own
            if _add(raws, it["after"]):
                return unclear
            odd |= it["odd"]
            said += it["said"]
        if not raws and prose:
            _, raws, odd = prose[0]
        if len(raws) < 2 or "A" not in {o["key"] for o in raws}:
            raws = []               # a stray "B) ..." isn't a choice; buttons would hide the others
        return {**plain, "options": _mark(raws, said, unclear=odd)}
    chosen = [it["inline"] or it["after"] for it in items]
    if (top or prose or last_only or (inline and after) or len({it["n"] for it in items}) < len(items)
            or any(len(c) == 1 for c in chosen) or not all(_clean(it["title"]) for it in items)):
        return unclear
    return {**plain, "multi": True, "items": [
        {"n": it["n"], "title": re.sub(r"^[\s:\-\u2013\u2014]+|[\s:\-\u2013\u2014]+$", "", _clean(it["title"])),
         "options": _mark(raws, it["said"] + [codes.get(it["n"], "")], it["title"], it["odd"])}
        for it, raws in zip(items, chosen)]}


def options(question_text: str) -> list[dict]:
    """The question's answer choices: [{key, label, recommended}] (the top-level ones; see parse for items)."""
    return parse(question_text)["options"]


def closing_options(text: str) -> dict:
    """Like parse, reading only the block of option lines that ends the text, one option per line (questions
    Workforce writes itself)."""
    raws: list[dict] = []
    for line in reversed(str(text or "").rstrip().splitlines()):
        m = _OPT_LINE.match(line)
        if not m or m["bul"] or (raws and ord(m["key"].upper()) != ord(raws[0]["key"]) - 1):
            break
        raws.insert(0, {"key": m["key"].upper(), "raw": m["label"], "shared": False})
    return {"options": _mark(raws), "items": [], "multi": False, "ambiguous": False}


@lru_cache(maxsize=4096)
def _read_text(text: str, own: bool) -> tuple[bool, bool, tuple]:
    p = closing_options(text) if own else parse(text)
    return p["multi"], p["ambiguous"], tuple((o["key"], o["label"], o["recommended"]) for o in p["options"])


def by_workforce(q: dict) -> bool:
    """Did Workforce write the question's options itself? Then it's one choice, whatever the text above them says."""
    return bool(q.get("fixed") or q.get("plan_for") or q.get("gated_tool") or q.get("from_id") == "system")


def flags(q) -> dict:
    """What the dashboard is told about a question: multi, ambiguous, and choices (the one-tap options) while it's open."""
    multi, ambiguous, opts = _read_text(q.text or "", by_workforce(q.__dict__))
    return {"multi": multi, "ambiguous": ambiguous, "choices": [
        {"key": k, "label": label, "recommended": rec} for k, label, rec in opts] if q.status == "open" else []}


def is_multi(text: str, own: bool = False) -> bool:
    return _read_text(text or "", own)[0]


def choices(text: str, own: bool = False) -> list[tuple[str, str]]:
    """[(key, label)] of a question that's one choice (phone notifications)."""
    return [(k, label) for k, label, _ in _read_text(text or "", own)[2]]


# ------------------------------------------------------------------ what to send
def _pick(opts: list[dict]) -> str:
    """The one recommended key, or "" when none (or more than one) is marked."""
    keys = [o["key"] for o in opts if o["recommended"]]
    return keys[0] if len(keys) == 1 else ""


def recommended(parsed: dict) -> list[str]:
    """The recommended key(s): ["B"] for a plain question, ["1A", "2B", ...] for a multi-item one (items with a
    recommendation only)."""
    if parsed["items"]:
        return [f"{it['n']}{_pick(it['options'])}" for it in parsed["items"] if _pick(it["options"])]
    return [o["key"] for o in parsed["options"] if o["recommended"]]


def send_for(letter: bool, opt: dict) -> str:
    """The answer a tap on this option sends: the bare letter for questions Workforce handles itself, which every
    handler reads the same way; "A: label" for an agent's own question, like the cards' one-tap buttons."""
    return opt["key"] if letter else f"{opt['key']}: {opt['label']}"


def plan_answer(letter: bool, parsed: dict, fill: dict | None = None, picks: dict | None = None) -> dict:
    """{"answer": str} for the recommended answer, or {"reason": str, "missing": [...]} when it can't be chosen.
    For a multi-item question, fill is {item number: typed text}, and picks {item number: key} is what the boss has
    chosen on screen: it replaces the recommendation."""
    fill = {str(k): " ".join(str(v or "").split())[:FILL_MAX] for k, v in (fill or {}).items()}
    picks = {str(k): str(v).upper() for k, v in (picks or {}).items()}
    if parsed["ambiguous"]:
        return {"reason": "several decisions, but it isn't clear which options belong to which number", "missing": []}
    if parsed["items"]:
        codes, lines, missing = [], [], []
        for it in parsed["items"]:
            n = str(it["n"])
            if it["options"]:
                key = picks.get(n) or _pick(it["options"])
                if any(o["key"] == key for o in it["options"]):
                    codes.append(f"{n}{key}")
                else:
                    missing.append({"n": it["n"], "title": it["title"], "type": "choice", "options": it["options"]})
            elif fill.get(n):
                lines.append(f"{n}: {fill[n]}")
            else:
                missing.append({"n": it["n"], "title": it["title"], "type": "text"})
        if missing:
            text = [m for m in missing if m["type"] == "text"]
            choice = [m for m in missing if m["type"] == "choice"]
            why = []
            if text:
                why.append("needs your input on " + ", ".join(f"item {m['n']} ({m['title'][:60]})" for m in text))
            if choice:
                why.append("no recommended option for " + ", ".join(f"item {m['n']}" for m in choice))
            return {"reason": "; ".join(why), "missing": missing}
        return {"answer": "\n".join([" ".join(codes), *lines]).strip()}
    recs = [o for o in parsed["options"] if o["recommended"]]
    if not parsed["options"]:
        return {"reason": "no options to choose from: answer it in your own words", "missing": []}
    if not recs:
        return {"reason": "no option is marked recommended", "missing": []}
    if len(recs) > 1:
        return {"reason": "more than one option is marked recommended: pick one", "missing": []}
    return {"answer": send_for(letter, recs[0])}


# ------------------------------------------------------------------ what the asker gets
def _first_line(text: str, n: int) -> str:
    return next((x.strip() for x in (text or "").splitlines() if x.strip()), "")[:n]


def _short_title(title: str) -> str:
    """'Legal name: type in: the registered name' -> 'Legal name'; 'Type in: legal name, email' -> 'legal name, email'."""
    if _TYPE_IN.match(title):
        return _TYPE_IN.sub("", title).strip() or title
    return re.split(r"[\s:(\u2013\u2014-]+type\s+in\b", title, maxsplit=1, flags=re.I)[0].strip() or title


def explain(text: str, answer: str) -> str:
    """The boss's codes spelled out, one line per item ("1A Currency: USD", "29 Legal details: ..."). The answer comes
    back unchanged unless every part of it is understood."""
    whole = answer
    added = [x.strip() for x in answer.splitlines() if x.strip().startswith(ADDED + ":")]
    answer = "\n".join(x for x in answer.splitlines() if not x.strip().startswith(ADDED + ":"))
    items = {it["n"]: it for it in parse(text)["items"]}
    got: dict[int, str] = {}
    for line in filter(None, (x.strip() for x in answer.splitlines())):
        if _CODES.fullmatch(line):
            for n, key in re.findall(r"(\d{1,3})\s*([A-Ha-h])\b", line):
                it = items.get(int(n))
                o = next((o for o in it["options"] if o["key"] == key.upper()), None) if it else None
                if o is None or int(n) in got:
                    return whole
                got[int(n)] = f"{int(n)}{o['key']} {_short_title(it['title'])}: {plain_label(o['label'])}"
        else:
            m = re.match(r"(\d{1,3})\s*[:.)]\s*(\S.*)$", line)
            if not m or int(m[1]) not in items or int(m[1]) in got:
                return whole
            got[int(m[1])] = f"{int(m[1])} {_short_title(items[int(m[1])]['title'])}: {m[2]}"
    if not got:
        return whole
    left = [str(n) for n in items if n not in got]
    return "\n".join([got[n] for n in items if n in got] + ([f"Not answered: {', '.join(left)}"] if left else []) + added)


RECORDS = ("docs", "boss-decisions")
_RECORD_NAME = re.compile(r"q_[^/\\]*\.md", re.I)


def record_path(qid: str) -> str:
    return "/".join((*RECORDS, f"{qid}.md"))


def is_record(rel) -> bool:
    """Is this workspace path one of the boss's saved answers (docs/boss-decisions/q_*.md)? Other files there are the
    team's own. Spellings Windows treats as the same file count too ("Docs/", "q_1.md.", "q_1.md::$DATA")."""
    parts = [x.split(":")[0].rstrip(". ").lower() for x in str(rel).replace("\\", "/").split("/") if x not in ("", ".")]
    return len(parts) == 3 and tuple(parts[:2]) == RECORDS and bool(_RECORD_NAME.fullmatch(parts[2]))


def record_id(org, path) -> str:
    """The question id when this path (as written, or where it really leads) is a saved answer, else ""."""
    root = Path(org.root).resolve()
    for full in (lambda: Path(os.path.normpath(root / str(path))), lambda: (root / str(path)).resolve()):
        try:
            rel = full().relative_to(root).as_posix()
        except (OSError, ValueError, RuntimeError):
            continue
        if is_record(rel):
            return rel.split("/")[2].split(":")[0].rstrip(". ")[:-3].lower()
    return ""


def _render(q, answer: str) -> str:
    from .secrets import redact
    return redact(f"# The boss's decisions ({q.id})\n\nThese are settled. Workforce keeps this file: changes to it are "
                  "undone.\n\n## Answers\n\n" + "\n".join(f"- {x}" for x in answer.splitlines() if x.strip())
                  + f"\n\n## The question\n\n{q.text.strip()}\n")


def _store(org, q, answer: str) -> str:
    """Make docs/boss-decisions/<question id>.md say exactly what the boss answered. Returns its path, or "" when it
    can't be written (the answer itself never depends on it)."""
    tmp = None
    try:
        data = _render(q, answer).encode("utf-8", "replace")
        folder = Path(org.root).resolve().joinpath(*RECORDS)
        if folder.resolve() != folder:
            return ""               # a link to somewhere else, maybe a published folder: make nothing there
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{q.id}.md"
        if not path.is_symlink() and path.is_file() and path.stat().st_size == len(data) and path.read_bytes() == data:
            return record_path(q.id)
        tmp = folder / f".{q.id}.{uuid4().hex[:8]}.tmp"
        with open(tmp, "xb") as f:
            f.write(data)
        os.replace(tmp, path)
        return record_path(q.id)
    except (OSError, ValueError, RuntimeError):
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return ""


def saved(org, q) -> str:
    """The workspace path of the boss's saved answer to this question, or "". The answer on the question is the truth:
    a file that was changed or deleted is put back first, so nobody is ever pointed at words the boss didn't say.
    Questions answered before answers were saved have no file, and don't get one."""
    return _store(org, q, q.answer) if q.recorded and q.status == "answered" else ""


def record_text(org, path) -> str | None:
    """What read_file shows for a saved answer: built from the question, never from the file, so a copy somebody
    changed is never read. None when the path isn't one, or no question has that id."""
    qid = record_id(org, path)
    q = org.questions.get(qid) if qid else None
    if q is None:
        return None
    saved(org, q)
    if q.status != "answered" or q.answered_by != "human":
        return f"The boss hasn't answered {q.id} (it's {q.status}), so there's no decision here."
    return _render(q, q.answer)


_ASKS = re.compile(r"\s*(?:wdym|huh|explain|why|tell me|(?:when|where|who)\s+(?:is|are|was|do|does|did|will|would|can|could|should)"
                   r"|which\s+(?:one|is|are|do|does|did|will|would|can|should)|how\s+(?:much|many|long|come|is|are|do|does|did|will|would"
                   r"|can|should)|what(?:'s|\s+(?:is|are|do|does|did|if|happens|about|would|will|should))"
                   r"|.*\b(?:clarify|don['\u2019]?t understand|do not understand|not sure what))\b", re.I)


def _asks(text: str) -> bool:
    """Reads as a question about the card, which an explanation settles. Anything else is a wish, and is kept."""
    return text.rstrip().endswith("?") or bool(_ASKS.match(text))


def boss_notes(org, q, note: str = "") -> list[str]:
    """What the boss wrote on an open question besides an answer, so none of it is dropped: notes added from a chat,
    what they asked back that nobody has explained yet (not the plain "Explain this"), what they wrote before an
    explanation unless it was a question (an explanation settles a question, not a wish), then `note`. One line each."""
    notes: list[str] = []
    thread = q.thread if q.status == "open" else []
    last = max((i for i, m in enumerate(thread) if m["by"] != "human"), default=-1)       # the last explanation
    said = [m["text"] for i, m in enumerate(thread)
            if m["by"] == "human" and (i > last or m.get("note") or not _asks(m["text"]))]
    for t in [*said, note]:
        t = " / ".join(x.strip() for x in str(t or "").splitlines() if x.strip())[:FILL_MAX]
        if t and t != org.EXPLAIN and t not in notes:
            notes.append(t)
    return notes


def with_notes(org, q, answer: str, note: str = "") -> tuple[str, list[str]]:
    """What the boss wrote on a question card besides the answer: the notes they asked back that nobody explained, and
    `note`. Nothing they type is dropped. (the answer with a line per note, []) when the answer is only saved and read by
    agents; (the answer unchanged, the notes) where Workforce reads the answer itself (a plan's A must stay A), so the
    notes go to whoever asked."""
    from . import budgets
    notes = boss_notes(org, q, note)
    if not notes:
        return answer, []
    if (read(org, q)[1] or q.roadmap_for or budgets._find_by_qid(org, q.id)):
        return answer, notes
    return answer + "\n" + "\n".join(f"{ADDED}: {t}" for t in notes), []


def settle(org, q, answer: str) -> tuple[str, str]:
    """The boss answers a question with several decisions: (the answer spelled out, the path it's saved at). Any other
    question: (answer, ""). A failed save never stops the answer."""
    if q.to_id not in BOSS or not flags(q)["multi"] or not read(org, q)[2]["multi"]:
        return answer, ""
    answer = explain(q.text, answer)
    q.recorded = True
    return answer, _store(org, q, answer)


def answer_event(q, who: str, path: str) -> str:
    """What the asker reads. The path comes first, and the list stays under the briefing's 3,000 characters an event,
    so nothing is cut without saying where the rest is."""
    lines = [x if len(x) <= 600 else x[:600] + "… (cut)" for x in q.answer.splitlines()]
    shown, size = [], 0
    for x in lines:
        size += len(x) + 1
        if size > 2200:
            break
        shown.append(x)
    rest = len(lines) - len(shown)
    return (f"Answer to your question {q.id} (\"{_first_line(q.text, 160)}\") from {who}. The question and the full answer "
            f"are saved in {path}: read it before you act on an item.\n" + "\n".join(shown)
            + (f"\n(+{rest} more in {path})" if rest else ""))


# ------------------------------------------------------------------ the inbox
def _handled(org) -> dict:
    """Question ids with their own answer handler that live in files: {"exception": ids, "email": ids}."""
    from . import guardrails, inbox
    return {"exception": set(guardrails.load(org).get("pending") or {}), "email": set(inbox.load(org).get("drafts") or {})}


def read(org, q, handled: dict | None = None) -> tuple[str, bool, dict]:
    """(kind, letter, parsed). letter: Workforce wrote the question and handles the answer itself."""
    handled = _handled(org) if handled is None else handled
    kind = ("plan" if q.plan_for else
            "goal" if q.id in (org.goal_proposals or {}) else
            "eval" if q.id in (org.eval_proposals or {}) else
            "exception" if q.id in handled["exception"] else "")
    if kind or q.fixed or q.gated_tool or q.from_id == "system" or q.id in handled["email"]:
        return kind or "plain", True, closing_options(q.text)
    parsed = parse(q.text)
    return "multi" if parsed["multi"] else "plain", False, parsed


_STOP = {"this", "that", "with", "from", "your", "have", "what", "which", "should", "would", "could", "about", "there",
         "their", "them", "they", "will", "want", "need", "needs", "please", "reply", "answer", "question", "options",
         "option", "recommended", "choose", "pick", "decide", "decision", "decisions", "before", "after", "into",
         "these", "those", "open", "here", "also", "just", "more", "some", "when", "where", "does", "make"}


def topic_words(text: str) -> set:
    first = next((ln for ln in str(text or "").splitlines() if ln.strip()), "")
    return {w for w in re.findall(r"[^\W\d_][\w'-]{3,}", first.lower()) if w not in _STOP}


def same_topic(old, new) -> bool:
    """The newer question names the older one, or their first lines share most of their words."""
    if old.id in new.text:
        return True
    a, b = topic_words(old.text), topic_words(new.text)
    both = a & b
    return len(both) >= 3 and len(both) / min(len(a), len(b)) >= 0.6


def asker_gone(org, q) -> bool:
    a = org.agents.get(q.from_id)
    return q.from_id not in ("system", "") and (a is None or not a.alive)


def replaced_by(org, q, open_qs: list, letter: bool):
    """A newer open question from the same agent on the same topic. (One asked with `replaces` already withdrew the
    old one.) Questions Workforce writes share their wording, and replace their own older versions: not compared."""
    if letter:
        return None
    return next((x for x in open_qs if x.from_id == q.from_id and x.ts > q.ts and not x.gated_tool and not x.plan_for
                 and same_topic(q, x)), None)


def open_questions(org) -> list:
    return sorted((q for q in org.questions.values() if q.status == "open" and q.to_id in BOSS), key=lambda q: q.ts)


def held(org, q) -> bool:
    """The one rule for a business the boss paused: its open questions to them are kept, and can still be answered, but
    aren't shown or announced until it resumes. A budget stop pauses staff, not the business, so its question shows."""
    return org.halted and q.status == "open" and q.to_id in BOSS


def shown_questions(org) -> list:
    return [q for q in open_questions(org) if not held(org, q)]


def _choices(org, q, letter: bool, parsed: dict) -> dict:
    """What a card shows to choose from, the same while the question is open and once it's answered."""
    return {
        "checkin_cards": [{"title": item["question"], "found": item["found"], "options": item.get("cards", [])}
                          for item in q.checkin["items"]] if q.checkin else [],
        "options": [{**o, "send": send_for(letter, o)} for o in parsed["options"]], "items": [
            {**it, "found": f["found"]} for it, f in zip(parsed["items"], q.checkin["items"])] if q.checkin else parsed["items"],
        "multi": parsed["multi"], "ambiguous": parsed["ambiguous"], "images": list(q.images or []),
        "roadmap_for": q.roadmap_for, "roadmap_changes": q.roadmap_changes,
        "thread": [{**m, "who": getattr(org.agents.get(m["by"]), "name", "")} for m in q.thread]}


_NEEDS_TEXT = re.compile(r"<your [^>]+>|: type your ", re.I)      # an option that's sent with what the boss typed


def picked(parsed: dict, answer: str) -> tuple[dict, dict, str]:
    """Read a sent answer back onto its card: ({item number: key}, {item number: typed text}, what isn't on the card).
    A question with one set of options uses "" as its item number. Only the exact lines a tap or explain() writes count
    as a choice. Anything else is the boss's own words: never guessed at, and always in the third part."""
    if parsed["ambiguous"]:
        return {}, {}, answer
    if not parsed["items"]:
        m = re.match(r"([A-Ha-h])(?:[):]\s*|\s*$)", answer)
        o = next((o for o in parsed["options"] if o["key"] == m[1].upper()), None) if m else None
        said = answer[m.end():].strip() if m else ""
        if o and said in ("", o["label"], plain_label(o["label"])):
            return {"": o["key"]}, {}, ""
        return ({"": o["key"]} if o and _NEEDS_TEXT.search(o["label"]) else {}), {}, answer
    lines, typed = {}, {}
    for it in parsed["items"]:
        n, title = it["n"], _short_title(it["title"])
        for o in it["options"]:
            lines[f"{n}{o['key']} {title}: {plain_label(o['label'])}"] = (n, o["key"])
        if not it["options"]:
            typed[f"{n} {title}: "] = typed[f"{n}: "] = n
    keys = {it["n"]: {o["key"] for o in it["options"]} for it in parsed["items"]}
    picks, fills, left = {}, {}, []
    for line in filter(None, (x.strip() for x in answer.splitlines())):
        codes = ([lines[line]] if line in lines else
                 [(int(n), k.upper()) for n, k in re.findall(r"(\d{1,3})\s*([A-Ha-h])\b", line)] if _CODES.fullmatch(line) else [])
        head = next((h for h in typed if line.startswith(h)), "")
        if codes and all(k in keys.get(n, ()) for n, k in codes):
            if any(picks.get(str(n), k) != k for n, k in codes) or len(dict(codes)) < len(set(codes)):
                return {}, {}, answer        # two answers to one item: show what was said, mark nothing
            picks.update({str(n): k for n, k in codes})
        elif head and str(typed[head]) not in fills:
            fills[str(typed[head])] = line[len(head):].strip()
        else:
            left.append(line)
    blank = ", ".join(str(it["n"]) for it in parsed["items"] if str(it["n"]) not in {**picks, **fills})
    return picks, fills, "\n".join(x for x in left if not blank or x != f"Not answered: {blank}")


def entry(org, q, open_qs: list, now: float, handled: dict, business: dict) -> dict:
    kind, letter, parsed = read(org, q, handled)
    a = org.agents.get(q.from_id)
    plan = plan_answer(letter, parsed)
    gone, newer = asker_gone(org, q), replaced_by(org, q, open_qs, letter)
    stale = [why for why, on in ((f"waiting {int((now - q.ts) // 3600)} hours", now - q.ts > STALE_AFTER_S),
                                 ("the asker was fired", gone),
                                 (f"replaced by a newer question ({newer.id})" if newer else "", newer)) if on]
    can, effect = dismiss_effect(org, q, kind, handled)
    sent = (d.plan if (d := org.directives.get(q.plan_for)) else None) or {}
    sent = sent if sent.get("qid") == q.id else {}
    return {
        "business": business, "business_id": business["id"], "id": q.id,
        "from": a.title if a else ("Workforce" if q.from_id == "system" else q.from_id),
        "from_name": a.name if a else ("Workforce" if q.from_id == "system" else q.from_id), "from_id": q.from_id,
        "ts": q.ts, "age_s": max(0, int(now - q.ts)), "text": q.text, "kind": kind,
        **_choices(org, q, letter, parsed), "recommended": recommended(parsed), "recommended_answer": plan.get("answer", ""),
        "skip_reason": plan.get("reason", ""), "missing": plan.get("missing", []),
        "bulk_skip": "the asker was fired" if gone else "it was asked again since" if newer else "",
        "can_dismiss": can, "dismiss_effect": effect,
        "ready": bool(plan.get("answer")) and not gone and not newer,    # what "accept all" for a business includes
        "stale": bool(stale), "stale_reasons": stale,
        "plan_version": sent.get("version", 0), "plan_note": sent.get("note", ""),
    }


def business_of(org, meta: dict | None = None) -> dict:
    meta = meta or {}
    return {"id": org.company_id or "default", "name": meta.get("name") or getattr(org, "company_name", "") or "Business",
            "color": meta.get("color") or ""}


def _old_history(org, ids):
    """Before closing times were saved, the audit log recorded answers and separately delivered notes."""
    from .audit_api import MAX_LIMIT, read_audit
    times, notes = {}, {}
    if ids:
        try:
            events = read_audit(org, action="answer,boss_note,inbox_dismiss", limit=MAX_LIMIT)
        except OSError:
            events = []
        for event in events:
            key = (event.get("entity") or {}).get("id")
            if key in ids:
                times.setdefault(key, event.get("ts"))
                if event["action"] == "boss_note":
                    notes[key] = "\n".join((event.get("detail") or {}).get("notes") or [])
    return times, notes


def receipt(org, q) -> str:
    """One line for the boss on what their answer did, from what Workforce recorded, never guessed from their words."""
    what = "Plan" if q.plan_for else "Roadmap"
    d = org.directives.get(q.plan_for) if q.plan_for else None
    to = org.agents.get((d.plan or {}).get("by") or d.to_id if d else q.checkin.get("reading") or q.from_id)
    who = to.name if to and to.alive else ""
    state = org.roadmaps["files"].get(q.roadmap_for, {}).get("state") if q.roadmap_for else ""
    if q.outcome == "go" and q.roadmap_for and state != "approved":
        return "You approved the version on the card. The file has changed since, so the newer version comes to you too."
    if q.outcome == "go":
        said = f"{what} approved." + (f" {who} hands out the work." if who else "")
    elif q.outcome == "change":
        said = f"{what} sent back" + (f" to {who}" if who else "") + " for changes. You'll see the new version before work follows it."
    elif q.outcome == "stop":
        said = f"{what} stopped. No work goes out for it."
    elif q.outcome == "keep":
        said = ("You kept the old roadmap. The file is in use, so Workforce puts the old version back as soon as it can."
                if state == "restoring" else "You kept the old roadmap. The change is dropped.")
    elif q.checkin and not q.checkin.get("reading"):
        return "Your choice is saved. The people it affects will build on it."
    else:
        said = f"Your answer went to {who}." if who else "Your answer is saved."
    return said + (" They'll read it once this business is resumed." if who and org.halted and q.outcome != "stop" else "")


def history(orgs, meta, business="", search="", offset=0, limit=30, qid=""):
    """Read-only. Include the complete stored wording, even where a feed excerpt has rolled off."""
    rows = []
    needle = search.strip().casefold()
    for org in orgs:
        biz = business_of(org, meta.get(org.company_id))
        if business and biz["id"] != business:
            continue
        closed = [q for q in org.questions.values() if q.to_id in BOSS and q.status in ("answered", "cancelled", "expired")
                  and (not qid or q.id == qid)]
        times, notes = _old_history(org, {q.id for q in closed if not q.closed_ts})
        requests = {}
        for f in org.feed:
            if f.question_id and f.directive_id:
                requests[f.question_id] = f.directive_id
            if f.kind == "withdrawn" and f.question_id:
                times.setdefault(f.question_id, f.ts)
        for q in closed:
            a = org.agents.get(q.from_id)
            kind = ("Plan" if q.plan_for else "Roadmap" if q.roadmap_for else "First questions" if q.kickoff_for else "Check-in" if q.checkin
                    else "Approval" if q.approval or q.gated_tool else "Question")
            d = org.directives.get(q.plan_for or q.kickoff_for or q.request_id or requests.get(q.id))
            context = d.text if d else q.roadmap_for or q.gated_tool
            name = a.name if a else "Workforce" if q.from_id == "system" else q.from_id
            note = q.owner_note or notes.get(q.id, "")
            if not note and not q.closed_ts and f"\n{ADDED}: " in q.answer:
                note = q.answer.rsplit(f"\n{ADDED}: ", 1)[1]
            answer = q.answer
            if note:
                flat = " / ".join(line.strip() for line in note.splitlines() if line.strip())
                answer = answer.removesuffix(f"\n{ADDED}: {flat}")
            fields = [biz["name"], name, kind, context, q.text, answer, note, q.withdraw_reason]
            if needle and not any(needle in (field or "").casefold() for field in fields):
                continue
            rows.append(dict(id=q.id, business=biz, from_name=name, kind=kind, context=context,
                             text=q.text, answer=answer, note=note, status=q.status, reason=q.withdraw_reason,
                             reply=q.thread[-1]["text"] if q.replied and q.thread else "",
                             ts=q.ts, closed_ts=q.closed_ts or times.get(q.id), of=(org, q)))
    rows.sort(key=lambda row: row["closed_ts"] or row["ts"], reverse=True)
    page, handled = rows[offset:offset + limit], {}
    for row in page:         # only what's shown is read again: the card as it was, and what was chosen on it
        org, q = row.pop("of")
        if id(org) not in handled:
            handled[id(org)] = _handled(org)
        _, letter, parsed = read(org, q, handled[id(org)])
        picks, fills, left = picked(parsed, row["answer"])
        row.update(_choices(org, q, letter, parsed), business_id=row["business"]["id"], picks=picks, fills=fills,
                   answer_left=left.replace(f"{ADDED}: ", ""))
        if row["reply"]:
            row["thread"] = row["thread"][:-1]
    return {"count": len(rows), "questions": page}


def inbox(orgs: list, meta: dict | None = None, now: float | None = None) -> dict:
    """Open questions to the boss across businesses, newest first by original ask time."""
    now = time.time() if now is None else now
    meta = meta or {}
    from .activity_monitor import nobody_working
    out, groups = [], []
    for org in orgs:
        open_qs = shown_questions(org)
        kept = len(open_questions(org)) - len(open_qs)
        biz = business_of(org, meta.get(org.company_id))
        handled = _handled(org) if open_qs else {}
        rows = [entry(org, q, open_qs, now, handled, biz) for q in reversed(open_qs)]
        out += rows
        groups.append({**biz, "waiting_on_you": bool(rows) and nobody_working(org),
                       "count": len(rows), "held": kept, "stale": sum(r["stale"] for r in rows),
                       "ready": sum(r["ready"] for r in rows)})
    out.sort(key=lambda q: (q["ts"], q["id"]), reverse=True)
    latest = {q["business_id"]: q["ts"] for q in reversed(out)}
    groups.sort(key=lambda b: latest.get(b["id"], 0), reverse=True)
    return {"count": len(out), "stale": sum(r["stale"] for r in out), "businesses": groups, "questions": out}


# ------------------------------------------------------------------ answering
def find(orgs: list, qid: str, business: str = "") -> list:
    """[(org, question)] for a question to the boss. More than one only if two businesses hold the same id (a copy
    made by export and import) and `business` wasn't given."""
    return [(o, q) for o in orgs if (not business or (o.company_id or "default") == business)
            and (q := o.questions.get(qid)) is not None and q.to_id in BOSS]


def accept_recommended(orgs: list, ids: list, fill: dict | None = None, business: str = "",
                       picks: dict | None = None, notes: dict | None = None) -> dict:
    """Answer each question with its recommended option, as the boss (by="human"), through Org.answer.
    fill: {question id: {item number: text}} for multi-item questions' free-text items.
    picks: {question id: {item number: key}}, the choices on the boss's screen: they replace the recommendation.
    notes: {question id: text}, what the boss wrote on the card: it goes with the answer (with_notes).
    Returns {"answered": [{id, business_id, answer, kind}], "skipped": [{id, business_id, reason, missing}]}."""
    answered, skipped = [], []
    for qid in dict.fromkeys(str(x) for x in ids or []):
        found = find(orgs, qid, business)
        org, q = found[0] if found else (None, None)
        biz = (org.company_id or "default") if len(found) == 1 else ""

        def skip(reason: str, missing: list | None = None) -> None:
            skipped.append({"id": qid, "business_id": biz, "reason": reason, "missing": missing or []})
        if len(found) != 1:
            skip("in more than one business: say which" if found else "no such question")
            continue
        if q.status != "open":
            skip(f"already {q.status}")
            continue
        if asker_gone(org, q):
            skip("the asker was fired: dismiss it instead")
            continue
        kind, letter, parsed = read(org, q)
        plan = plan_answer(letter, parsed, (fill or {}).get(qid), (picks or {}).get(qid))
        if "answer" not in plan:
            skip(plan["reason"], plan["missing"])
            continue
        try:
            org.answer(qid, by="human", answer=plan["answer"], note=(notes or {}).get(qid, ""))
        except Exception as e:   # noqa: BLE001  (one bad question doesn't stop the rest)
            skip(f"couldn't be answered: {e}")
            continue
        org.audit("human", "inbox_accept", qid, {"answer": q.answer, "kind": kind, "asked_by": q.from_id,
                                                  "question": q.text[:300]})
        answered.append({"id": qid, "business_id": biz, "answer": q.answer, "kind": kind})
    return {"answered": answered, "skipped": skipped}


def dashboard_questions(org, rows):
    """Enrich only open owner cards. Load file-backed handlers at most once per batch."""
    handled = None
    for row in rows:
        q = org.questions.get(row.get("id"))
        if q and q.to_id == "human" and q.status == "open":
            if handled is None:
                handled = _handled(org)
            can, effect = dismiss_effect(org, q, read(org, q, handled)[0], handled)
            yield {**row, "can_dismiss": can, "dismiss_effect": effect}
        else:
            yield row


def dismiss_effect(org, q, kind: str, handled: dict) -> tuple[bool, str]:
    """(can it be dismissed, what happens then), said to the boss before they do it."""
    from . import budgets
    if budgets._find_by_qid(org, q.id):
        return False, "The team stays paused until you choose, so this one can't be dismissed."
    if q.id in handled["email"]:
        return True, "The reply isn't sent, and its writer is told."
    if q.gated_tool:
        return True, "The action is refused."
    if q.roadmap_for:
        return True, "It comes back in an hour. No new building work for it goes out until you answer."
    if q.kickoff_for:
        return True, "They start with their recommended choices."
    if q.checkin:
        return True, "They go with their recommended choices for now."
    return True, {"plan": "The leader is asked to revise the plan or drop it. No work goes out until you say Go.",
                  "goal": "It counts as \"Don't add it\".", "eval": "It counts as \"Don't add it\".",
                  "exception": "The words stay blocked."}.get(kind, "The asker is told to use their judgment.")


def dismiss(org, qid: str, reason: str = "", note: str = "") -> None:
    """Take a question off the boss's list without an answer, and make sure the work behind it moves on: a proposal
    counts as declined, an email draft is withdrawn, and the asker is told. note: what was in the card's text box."""
    from . import checkins, evals, goals, guardrails, inbox as mail, kickoff, roadmaps
    from .org import OrgError
    q = org.questions.get(qid)
    if q is None:
        raise OrgError(f"No question {qid}")
    if q.status != "open":
        raise OrgError(f"Question {qid} is already {q.status}.")
    handled = _handled(org)
    kind = read(org, q, handled)[0]
    can, effect = dismiss_effect(org, q, kind, handled)
    if not can:
        raise OrgError(effect)
    if (q.kickoff_for or q.checkin) and (got := kickoff._codes(q, note)) and (got[0] or got[1]):
        org.answer(qid, by="human", answer=note)     # codes or "go with your picks" in the box are the answer, as on Send
        return
    blocked = q.future is not None and not q.future.done()      # withdraw_question wakes a worker waiting on it
    notes = boss_notes(org, q, note)                            # what they wrote on it first goes on, like with an answer
    reason = " ".join(str(reason or "").split())[:200] or "dismissed by the boss from the decision inbox"
    org.withdraw_question(qid, by="human", reason=reason)
    q.owner_note = note
    org.audit("human", "inbox_dismiss", qid, {"asked_by": q.from_id, "question": q.text[:300], "reason": reason,
                                               "kind": kind})
    if kind in ("goal", "eval", "exception"):      # their own "B": the proposal is cleared and the asker hears no
        {"goal": goals, "eval": evals, "exception": guardrails}[kind].on_answer(org, SimpleNamespace(id=qid, answer="B"))
    elif qid in handled["email"]:
        mail._finish(org, qid, "withdrawn", "withdrawn, not sent (the boss dismissed the question)")
    elif kind == "plan":
        org.notify(q.from_id, {"kind": "plan", "ref": q.plan_for, "text":
                   f"The boss dismissed your plan for {q.plan_for} ({qid}) without a Go. Revise it and call submit_plan "
                   "again, or drop it if it's no longer needed. No work goes out until the boss says Go."})
    elif q.roadmap_for:
        roadmaps.dismissed(org, q)
    elif q.kickoff_for and kickoff.on_answer(org, q, dismissed=True, notes=notes):
        notes = []
    elif q.checkin and checkins.on_answer(org, q, dismissed=True, notes=notes):
        notes = []
    elif not blocked and q.from_id in org.agents:
        org.notify(q.from_id, {"kind": "withdrawn", "ref": qid, "text":
                   f"The boss dismissed your question {qid}: \"{_first_line(q.text, 200)}\". Use your judgment and carry "
                   "on; don't ask it again."})
    org.pass_boss_notes(q, notes, "dismissed")
