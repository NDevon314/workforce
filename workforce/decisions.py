"""The decision inbox: every open question to the boss, across all businesses, in one list (GET /api/decisions).
(inbox.py is something else: the watched email inbox, which owns /api/inbox.)

- `options(text)` reads the answer choices out of a question: "A) ...", "B: ..." or "A · Go". An option is recommended
  only when the text says "(recommended" or "recommended:". A recommendation that names a letter ("B) CAD -
  recommended: A") marks that letter. Anything unclear marks nothing, because accepting acts on it.
- `parse(text)` is the one rule, for the Inbox, the question cards and phone notifications, for whether a question
  holds several decisions ("29 open site decisions, reply '1A 2A…'"): `multi`, with `items: [{n, title, options}]`. An
  item with no options needs typed input. `ambiguous` means no reliable form can be built (the numbering restarts, or
  it's unclear whose options they are): no buttons and no form, the boss answers in words.
- `settle` runs on every answer from the boss to such a question. Codes ("1A 2B") mean nothing to an agent reading
  them later, so they're spelled out ("1A Currency: USD"), and the question with its answer is saved in
  docs/decisions/<question id>.md. The asker's event and later briefings give that path. Raising the briefing's clip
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
from types import SimpleNamespace

STALE_AFTER_S = 24 * 3600
MAX_ACCEPT = 200
FILL_MAX = 2000
BOSS = (None, "", "human")

# "A) Go", "B: Change it", "- C) Stop", "**A)** Matte", "Option B - Gloss", "A · Go", "A. Matte". Keys A to H.
_OPT_LINE = re.compile(r"^(?P<ind>\s*)(?P<bul>[-*\u2022]\s+)?(?:\*\*)?(?:(?i:option)\s+)?\(?(?P<key>[A-Ha-h])(?:\*\*)?"
                       r"(?:\s*(?:\)|:|\u00b7)|\.(?=\s)|\s+[-\u2013\u2014](?=\s))\s*(?:\*\*)?\s*(?P<label>\S.*)$")
# "1) Currency: ...", "2. Domain", "- **3)** Legal name"; not "2.5 kg".
_ITEM_LINE = re.compile(r"^\s*(?:[-*\u2022]\s+)?(?:\*\*)?(?P<n>\d{1,3})(?:\*\*)?(?:\)|\.(?=[\s*]))\s*(?:\*\*)?\s*(?P<body>\S.*)$")
# A further option on the same line: "A) USD B) CAD", "(A) USD (B) CAD".
_INLINE = re.compile(r"(?:^|(?<=[\s:;,/|]))\(?(?:\*\*)?(?P<key>[A-Ha-h])\)(?:\*\*)?\s*")
_REC = re.compile(r"\(\s*recommended\b(?!\s+against)|(?<!not )(?<!n't )(?<!n\u2019t )\brecommended\s*:", re.I)
_REC_TAIL = re.compile(r"recommend\w*\W*(?:option\s+)?$", re.I)          # ends with "... recommended: "
_REC_LINE = re.compile(r"^\W*(?:my\s+)?(?:recommended|recommendations?)\s*:\s*(?P<rest>\S.*)$", re.I)
_LETTER = re.compile(r"(?:(?i:option|choice)\s+)?\(?\**(?P<key>[A-H])(?![\w'\u2019]|-\w)\**\)?\s*(?P<after>.*)", re.S)
_MORE = re.compile(r"(?:[/,&+]|or\b|and\b)\s*\(?[A-H](?![\w'\u2019])")   # "A or B"
_WHY = re.compile(r"(?:because|since|as|for|if|unless|so)\b")             # "A because ...", not "A good match"
_CODES = re.compile(r"(?:\d{1,3}\s*[A-Ha-h]\b[\s,;.]*)+")
_TYPE_IN = re.compile(r"^\W*type\s+in\b\W*", re.I)


def _clean(label: str) -> str:
    return re.sub(r"[\s/|;,\u00b7\u2013\u2014-]+$", "", label.replace("**", "").strip())


def plain_label(label: str) -> str:
    """The choice without its recommendation remark: "USD (recommended, most buyers)" -> "USD"."""
    s = re.sub(r"\s*\(\s*recommended[^()]*\)", "", label, flags=re.I)
    s = re.sub(r"[\s,.;(\u2013\u2014-]*(?<!not )(?<!n't )(?<!n\u2019t )\brecommended\s*:.*$", "", s, flags=re.I | re.S)
    return _clean(s) or _clean(label)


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
    for m in _REC.finditer(title):
        named.add(_named(title[m.end():].lstrip(" \t:=*-\u2013\u2014")))
    for i, o in enumerate(raws):
        others = [plain_label(x["raw"]).lower() for x in raws if x is not o]
        for m in _REC.finditer(o["raw"]):
            rest = o["raw"][m.end():].lstrip(" \t:=*-\u2013\u2014")
            name = _named(rest)
            if name:
                named.add(name)
            elif any(len(x) > 1 and re.match(re.escape(x) + r"(?!\w)", rest.lower()) for x in others):
                named.add("?")      # it names another option by its words
            elif m.group().startswith("(") or (rest and not (o["shared"] and i == len(raws) - 1)):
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


def parse(text: str) -> dict:
    """{"options": [{key, label, recommended}], "items": [{n, title, options}], "multi": bool, "ambiguous": bool}.
    multi: numbered lines have their own options. Numbered lines that don't are context ("We finished: 1. Cover
    2. Interior" and then "A) Ship  B) Wait" is one choice), or typed-input items of a multi question."""
    top: list[dict] = []
    items: list[dict] = []
    said: list[str] = []
    codes: dict[int, str] = {}
    spare: tuple = ("", [], False)      # options inside a sentence, used when there are no option lines at all
    odd = doubled = False
    for line in str(text or "").splitlines():
        om = _OPT_LINE.match(line)
        im = None if om else _ITEM_LINE.match(line)
        if om:
            _, opts, skipped = _split(om["label"], om["key"])
            if not items:
                odd |= _add(top, opts) or skipped
            else:
                it = items[-1]
                doubled |= _add(it["after"], opts)
                it["odd"] |= skipped
                it["indented"] |= bool(om["ind"])
        elif im:
            title, opts, skipped = _split(im["body"])
            if _TYPE_IN.match(title):
                title, opts, skipped = im["body"], [], False      # "29) Type in: a) legal name b) email"
            items.append({"n": int(im["n"]), "title": title, "inline": opts, "after": [], "odd": skipped,
                          "indented": False, "said": []})
        elif rm := _REC_LINE.match(line):
            if _CODES.fullmatch(rm["rest"]):
                codes = {int(n): k.upper() for n, k in re.findall(r"(\d{1,3})\s*([A-Ha-h])\b", rm["rest"])}
            elif items and (items[-1]["inline"] or items[-1]["after"]):
                items[-1]["said"].append(_named(rm["rest"]))
            else:
                said.append(_named(rm["rest"]))
        elif not spare[1] and re.search(r"\bA\)", line):
            found = _split(line)
            if len(found[1]) > 1:
                spare = found
    plain = {"options": [], "items": [], "multi": False, "ambiguous": False}
    inline = [it for it in items if it["inline"]]
    after = [it for it in items if it["after"]]
    last_only = not inline and bool(after) and after[0] is items[-1]     # only the last numbered line has options under it
    if not inline and (not after or (last_only and (len(items) == 1 or not items[-1]["indented"]))):
        raws = list(top)
        for it in after:        # they're the question's own
            odd |= _add(raws, it["after"]) or it["odd"]
            said += it["said"]
        if not raws:
            _, raws, odd = spare
        return {**plain, "options": _mark(raws, said, unclear=odd or doubled)}
    chosen = [it["inline"] or it["after"] for it in items]
    if (top or doubled or last_only or (inline and after) or len({it["n"] for it in items}) < len(items)
            or any(len(c) == 1 for c in chosen)):
        return {**plain, "multi": True, "ambiguous": True}
    return {**plain, "multi": True, "items": [
        {"n": it["n"], "title": re.sub(r"[\s:\-\u2013\u2014]+$", "", _clean(it["title"])),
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
def _flags(text: str) -> tuple[bool, bool]:
    p = parse(text)
    return p["multi"], p["ambiguous"]


def flags(q) -> dict:
    """{"multi", "ambiguous"} for a question as the dashboard sees it. Questions Workforce writes are one choice."""
    own = q.plan_for or q.gated_tool or q.from_id == "system"
    multi, ambiguous = (False, False) if own else _flags(q.text or "")
    return {"multi": multi, "ambiguous": ambiguous}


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
    items = {it["n"]: it for it in parse(text)["items"]}
    got: dict[int, str] = {}
    for line in filter(None, (x.strip() for x in answer.splitlines())):
        if _CODES.fullmatch(line):
            for n, key in re.findall(r"(\d{1,3})\s*([A-Ha-h])\b", line):
                it = items.get(int(n))
                o = next((o for o in it["options"] if o["key"] == key.upper()), None) if it else None
                if o is None or int(n) in got:
                    return answer
                got[int(n)] = f"{int(n)}{o['key']} {_short_title(it['title'])}: {plain_label(o['label'])}"
        else:
            m = re.match(r"(\d{1,3})\s*[:.)]\s*(\S.*)$", line)
            if not m or int(m[1]) not in items or int(m[1]) in got:
                return answer
            got[int(m[1])] = f"{int(m[1])} {_short_title(items[int(m[1])]['title'])}: {m[2]}"
    if not got:
        return answer
    left = [str(n) for n in items if n not in got]
    return "\n".join([got[n] for n in items if n in got] + ([f"Not answered: {', '.join(left)}"] if left else []))


def record_path(qid: str) -> str:
    return f"docs/decisions/{qid}.md"


def saved(org, q) -> str:
    """The workspace path of this question's saved answer, or "" when there is none."""
    rel = record_path(q.id)
    return rel if q.status == "answered" and flags(q)["multi"] and (org.root / rel).is_file() else ""


def settle(org, q, answer: str) -> tuple[str, str]:
    """The boss answers a question with several decisions: (the answer spelled out, the path it's saved at). Any other
    question: (answer, ""). A failed save never stops the answer."""
    if q.to_id not in BOSS or not flags(q)["multi"] or not read(org, q)[2]["multi"]:
        return answer, ""
    from .secrets import redact
    from .tools.base import ToolError, safe_path
    answer = explain(q.text, answer)
    rel = record_path(q.id)
    body = (f"# The boss's decisions ({q.id})\n\nAsked by {org.name_of(q.from_id)}, answered "
            f"{time.strftime('%Y-%m-%d %H:%M')}. These are settled.\n\n## Answers\n\n"
            + "\n".join(f"- {x}" for x in answer.splitlines() if x.strip()) + f"\n\n## The question\n\n{q.text.strip()}\n")
    try:
        path = safe_path(org.root, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(redact(body), encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, ToolError):
        return answer, ""
    return answer, rel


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
    if kind or q.gated_tool or q.from_id == "system" or q.id in handled["email"]:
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


def _same_topic(old, new) -> bool:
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
                 and _same_topic(q, x)), None)


def open_questions(org) -> list:
    return sorted((q for q in org.questions.values() if q.status == "open" and q.to_id in BOSS), key=lambda q: q.ts)


def entry(org, q, open_qs: list, now: float, handled: dict, business: dict) -> dict:
    kind, letter, parsed = read(org, q, handled)
    a = org.agents.get(q.from_id)
    plan = plan_answer(letter, parsed)
    gone, newer = asker_gone(org, q), replaced_by(org, q, open_qs, letter)
    stale = [why for why, on in ((f"waiting {int((now - q.ts) // 3600)} hours", now - q.ts > STALE_AFTER_S),
                                 ("the asker was fired", gone),
                                 (f"replaced by a newer question ({newer.id})" if newer else "", newer)) if on]
    can, effect = dismiss_effect(org, q, kind, handled)
    return {
        "business": business, "business_id": business["id"], "id": q.id,
        "from": a.title if a else ("Workforce" if q.from_id == "system" else q.from_id),
        "from_name": a.name if a else ("Workforce" if q.from_id == "system" else q.from_id), "from_id": q.from_id,
        "ts": q.ts, "age_s": max(0, int(now - q.ts)), "text": q.text, "kind": kind,
        "options": [{**o, "send": send_for(letter, o)} for o in parsed["options"]], "items": parsed["items"],
        "multi": parsed["multi"], "ambiguous": parsed["ambiguous"], "recommended": recommended(parsed), "recommended_answer": plan.get("answer", ""),
        "skip_reason": plan.get("reason", ""), "missing": plan.get("missing", []),
        "bulk_skip": "the asker was fired" if gone else "it was asked again since" if newer else "",
        "can_dismiss": can, "dismiss_effect": effect,
        "ready": bool(plan.get("answer")) and not gone and not newer,    # what "accept all" for a business includes
        "stale": bool(stale), "stale_reasons": stale, "images": list(q.images or []),
    }


def business_of(org, meta: dict | None = None) -> dict:
    meta = meta or {}
    return {"id": org.company_id or "default", "name": meta.get("name") or getattr(org, "company_name", "") or "Business",
            "color": meta.get("color") or ""}


def inbox(orgs: list, meta: dict | None = None, now: float | None = None) -> dict:
    """Open questions to the boss in every business (in the order given), newest first in each."""
    now = time.time() if now is None else now
    meta = meta or {}
    out, groups = [], []
    for org in orgs:
        open_qs = open_questions(org)
        biz = business_of(org, meta.get(org.company_id))
        handled = _handled(org) if open_qs else {}
        rows = [entry(org, q, open_qs, now, handled, biz) for q in reversed(open_qs)]
        out += rows
        groups.append({**biz, "count": len(rows), "stale": sum(r["stale"] for r in rows),
                       "ready": sum(r["ready"] for r in rows)})
    return {"count": len(out), "stale": sum(r["stale"] for r in out), "businesses": groups, "questions": out}


# ------------------------------------------------------------------ answering
def find(orgs: list, qid: str, business: str = "") -> list:
    """[(org, question)] for a question to the boss. More than one only if two businesses hold the same id (a copy
    made by export and import) and `business` wasn't given."""
    return [(o, q) for o in orgs if (not business or (o.company_id or "default") == business)
            and (q := o.questions.get(qid)) is not None and q.to_id in BOSS]


def accept_recommended(orgs: list, ids: list, fill: dict | None = None, business: str = "",
                       picks: dict | None = None) -> dict:
    """Answer each question with its recommended option, as the boss (by="human"), through Org.answer.
    fill: {question id: {item number: text}} for multi-item questions' free-text items.
    picks: {question id: {item number: key}}, the choices on the boss's screen: they replace the recommendation.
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
            org.answer(qid, by="human", answer=plan["answer"])
        except Exception as e:   # noqa: BLE001  (one bad question doesn't stop the rest)
            skip(f"couldn't be answered: {e}")
            continue
        org.audit("human", "inbox_accept", qid, {"answer": q.answer, "kind": kind, "asked_by": q.from_id,
                                                  "question": q.text[:300]})
        answered.append({"id": qid, "business_id": biz, "answer": q.answer, "kind": kind})
    return {"answered": answered, "skipped": skipped}


def dismiss_effect(org, q, kind: str, handled: dict) -> tuple[bool, str]:
    """(can it be dismissed, what happens then), said to the boss before they do it."""
    from . import budgets
    if budgets._find_by_qid(org, q.id):
        return False, "The team stays paused until you choose, so this one can't be dismissed."
    if q.id in handled["email"]:
        return True, "The reply isn't sent, and its writer is told."
    if q.gated_tool:
        return True, "The action is refused."
    return True, {"plan": "The leader is asked to revise the plan or drop it. No work goes out until you say Go.",
                  "goal": "It counts as \"Don't add it\".", "eval": "It counts as \"Don't add it\".",
                  "exception": "The words stay blocked."}.get(kind, "The asker is told to use their judgment.")


def dismiss(org, qid: str, reason: str = "") -> None:
    """Take a question off the boss's list without an answer, and make sure the work behind it moves on: a proposal
    counts as declined, an email draft is withdrawn, and the asker is told."""
    from . import evals, goals, guardrails, inbox as mail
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
    blocked = q.future is not None and not q.future.done()      # withdraw_question wakes a worker waiting on it
    reason = " ".join(str(reason or "").split())[:200] or "dismissed by the boss from the decision inbox"
    org.withdraw_question(qid, by="human", reason=reason)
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
    elif not blocked and q.from_id in org.agents:
        org.notify(q.from_id, {"kind": "withdrawn", "ref": qid, "text":
                   f"The boss dismissed your question {qid}: \"{_first_line(q.text, 200)}\". Use your judgment and carry "
                   "on; don't ask it again."})
