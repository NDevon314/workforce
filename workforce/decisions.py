"""The decision inbox: every open question to the boss, across all businesses, in one list (GET /api/decisions).
(inbox.py is something else: the watched email inbox, which owns /api/inbox.)

- `options(text)` reads the answer choices out of a question: "A) ...", "B: ..." or "A · Go". An option is recommended
  only when its own text says "(recommended" or "recommended:". Nothing is guessed: accepting acts on it.
- Numbered multi-item questions ("29 open site decisions, reply '1A 2A…'") are read item by item: `parse(text)` gives
  `items: [{n, title, options}]`. An item with no options needs typed input (a name, a date): it's a free-text item.
- Questions Workforce writes itself (plans, goal and eval proposals, guardrail exceptions, budgets, approvals, email
  drafts) end with their options, after text an agent or a stranger wrote. Only that closing block is read, so a line
  such as "A) Send it (recommended)" inside a drafted email can't pass for the real option A.
- `accept_recommended(orgs, ids)` answers each listed question with its recommended option, through Org.answer, so
  every hook runs exactly as if the boss had tapped the button. Anything unclear is skipped, with the reason.
"""
from __future__ import annotations

import re
import time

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
_REC = re.compile(r"\(\s*recommended(?!\s+against)|(?<!not )(?<!n't )\brecommended\s*:", re.I)


def _clean(label: str) -> str:
    return re.sub(r"[\s/|;,\u00b7]+$", "", label.replace("**", "").strip())


def _opt(key: str, label: str) -> dict:
    return {"key": key.upper(), "label": _clean(label), "recommended": bool(_REC.search(label))}


def _split(text: str, first: str = "") -> tuple[str, list[dict]]:
    """(text before the first option, options) of a line holding one or more options in order. With `first`, the line
    already began with that option and `text` is what follows its marker. A key inside brackets ("see B) below") is
    part of the label."""
    marks, start = ([(first.upper(), 0, 0)] if first else []), 0
    for m in _INLINE.finditer(text):
        want = chr(ord(marks[-1][0]) + 1) if marks else "A"
        before = text[start:m.start()]
        if m.group("key").upper() == want and before.count("(") <= before.count(")"):
            marks.append((want, m.start(), m.end()))
            start = m.end()
    if not marks:
        return text, []
    ends = [m[1] for m in marks[1:]] + [len(text)]
    opts = [_opt(k, text[b:e]) for (k, _, b), e in zip(marks, ends) if text[b:e].strip()]
    return text[:marks[0][1]], opts


def _add(opts: list[dict], new: list[dict]) -> None:
    for o in new:
        if not any(x["key"] == o["key"] for x in opts):
            opts.append(o)


def parse(text: str) -> dict:
    """{"options": [{key, label, recommended}], "items": [{n, title, options}]}. Items are listed only when at least
    one numbered line has its own options (a multi-item question); other numbered lines are just text."""
    top: list[dict] = []
    items: list[dict] = []
    loose: list[dict] = []      # unindented option lines after an item: the item's, or the question's (decided below)
    for line in str(text or "").splitlines():
        om = _OPT_LINE.match(line)
        im = None if om else _ITEM_LINE.match(line)
        if om:
            opts = _split(om.group("label"), om.group("key"))[1]
            if not items:
                _add(top, opts)
            elif om.group("ind") or om.group("bul"):
                _add(items[-1]["options"], opts)
            else:
                loose += opts
        elif im:
            if items:
                _add(items[-1]["options"], loose)
            loose = []
            title, opts = _split(im.group("body"))
            items.append({"n": int(im.group("n")), "title": re.sub(r"[\s:\-\u2013\u2014]+$", "", _clean(title)),
                          "options": opts})
    if loose:   # after the last item: its options if the other items have theirs, else the question's own
        _add(items[-1]["options"] if any(it["options"] for it in items[:-1]) else top, loose)
    if not any(it["options"] for it in items):
        return {"options": top, "items": []}
    if len({it["n"] for it in items}) < len(items):     # numbering restarts: "1A" would be ambiguous
        return {"options": [], "items": []}
    return {"options": top, "items": items}


def options(question_text: str) -> list[dict]:
    """The question's answer choices: [{key, label, recommended}] (the top-level ones; see parse for items)."""
    return parse(question_text)["options"]


def closing_options(text: str) -> dict:
    """Like parse, reading only the block of option lines that ends the text, one option per line (questions
    Workforce writes itself)."""
    opts: list[dict] = []
    for line in reversed(str(text or "").rstrip().splitlines()):
        m = _OPT_LINE.match(line)
        if not m or m.group("bul") or (opts and ord(m.group("key").upper()) != ord(opts[0]["key"]) - 1):
            break
        opts.insert(0, _opt(m.group("key"), m.group("label")))
    return {"options": opts, "items": []}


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


def plan_answer(letter: bool, parsed: dict, fill: dict | None = None) -> dict:
    """{"answer": str} for the recommended answer, or {"reason": str, "missing": [...]} when it can't be chosen.
    fill: {item number: text} for a multi-item question's free-text items."""
    fill = {str(k): " ".join(str(v or "").split())[:FILL_MAX] for k, v in (fill or {}).items()}
    if parsed["items"]:
        picks, lines, missing = [], [], []
        for it in parsed["items"]:
            if it["options"]:
                rec = _pick(it["options"])
                if rec:
                    picks.append(f"{it['n']}{rec}")
                else:
                    missing.append({"n": it["n"], "title": it["title"], "type": "choice", "options": it["options"]})
            elif fill.get(str(it["n"])):
                lines.append(f"{it['n']}: {fill[str(it['n'])]}")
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
        return {"answer": "\n".join([" ".join(picks), *lines]).strip()}
    recs = [o for o in parsed["options"] if o["recommended"]]
    if not parsed["options"]:
        return {"reason": "no options to choose from: answer it in your own words", "missing": []}
    if not recs:
        return {"reason": "no option is marked recommended", "missing": []}
    if len(recs) > 1:
        return {"reason": "more than one option is marked recommended: pick one", "missing": []}
    return {"answer": send_for(letter, recs[0])}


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
    return "multi" if parsed["items"] else "plain", False, parsed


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
    return {
        "business": business, "business_id": business["id"], "id": q.id,
        "from": a.title if a else ("Workforce" if q.from_id == "system" else q.from_id),
        "from_name": a.name if a else ("Workforce" if q.from_id == "system" else q.from_id), "from_id": q.from_id,
        "ts": q.ts, "age_s": max(0, int(now - q.ts)), "text": q.text, "kind": kind,
        "options": [{**o, "send": send_for(letter, o)} for o in parsed["options"]], "items": parsed["items"],
        "recommended": recommended(parsed), "recommended_answer": plan.get("answer", ""),
        "skip_reason": plan.get("reason", ""), "missing": plan.get("missing", []),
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


def accept_recommended(orgs: list, ids: list, fill: dict | None = None, business: str = "") -> dict:
    """Answer each question with its recommended option, as the boss (by="human"), through Org.answer.
    fill: {question id: {item number: text}} for multi-item questions' free-text items.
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
        plan = plan_answer(letter, parsed, (fill or {}).get(qid))
        if "answer" not in plan:
            skip(plan["reason"], plan["missing"])
            continue
        try:
            org.answer(qid, by="human", answer=plan["answer"])
        except Exception as e:   # noqa: BLE001  (one bad question doesn't stop the rest)
            skip(f"couldn't be answered: {e}")
            continue
        org.audit("human", "inbox_accept", qid, {"answer": plan["answer"], "kind": kind, "asked_by": q.from_id,
                                                  "question": q.text[:300]})
        answered.append({"id": qid, "business_id": biz, "answer": plan["answer"], "kind": kind})
    return {"answered": answered, "skipped": skipped}


def dismiss(org, qid: str, reason: str = "") -> None:
    """Withdraw a stale question for the asker (the normal withdraw path: the card leaves, anyone waiting carries on)."""
    reason = " ".join(str(reason or "").split())[:200] or "dismissed by the boss from the decision inbox (stale)"
    q = org.withdraw_question(qid, by="human", reason=reason)
    org.audit("human", "inbox_dismiss", qid, {"asked_by": q.from_id, "question": q.text[:300], "reason": reason})
