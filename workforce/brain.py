"""The Brain: a short set of facts about one business (brand voice, products, rules, prices, customers) that every
agent reads in its system prompt. The boss types a fact once and the whole company follows it.

A card is {id, text, category, source, ts, pinned, status, by}. status is "active" (in every prompt) or "suggested"
(a leader proposed it with add_brain_fact; it stays out of prompts until the boss approves it in the Brain tab). A
suggestion may carry `replaces`: ids of facts it makes untrue, removed when the boss approves it.

Gap filling: when the Brain has fewer than GAP_MIN_CARDS facts, the Chief of Staff asks the boss one short question
naming the three most useful missing facts, at most once a day, and never again once the boss has answered one. A
business that starts with the kickoff questions (kickoff.py) never asks it: those answers are Brain facts.
"""
from __future__ import annotations

import math
import re
import time

from . import errorlog
from .found_tools import _kind, _words
from .models import new_id
from .secrets import redact

CATEGORIES = ["brand", "product", "rules", "pricing", "customers", "other"]
MAX_TEXT = 300               # characters per card
PROMPT_CAP = 2500            # characters of facts in a prompt
FIT_CAP = 1500               # characters of facts that come with a task because they fit it
FIT_MOST = 6
FIT_MIN = 1.5                # how well a fact must fit: below this it only shares a few ordinary words
FIT_PART = 0.3               # ...unless what it shares is this much of what the fact is about ("Never use red." and red)
FIT_NEAR = 0.5               # ...and at least this much of the best one's score
ORIGIN = re.compile(r'^The boss (?:decided, on|also said)|\(for ".*?"\)(?=: )')    # says where a fact came from, not what it's about
RULE_WORDS = _words("never always must ask asks get gets use uses")       # in any rule and any brief: they match nothing
MAX_CARDS = 200
MAX_SUGGESTED = 20           # waiting for the boss; more than this and leaders are told to wait
GAP_MIN_CARDS = 5
GAP_EVERY_S = 24 * 3600
GAP_HEAD = "Brain gap:"
# The most useful facts first, with how the question names them.
GAP_ASKS = [("product", "What you sell", "the product or service, in a line"),
            ("customers", "Target customer", "who buys it"),
            ("brand", "Brand voice", "how we should sound, e.g. warm and plain, or bold and playful"),
            ("pricing", "Price range", "what things cost"),
            ("rules", "Rules", "anything we must always or never do")]


def _err(msg: str) -> Exception:
    from .org import OrgError
    return OrgError(msg)


def _cards(org) -> list[dict]:
    return getattr(org, "brain", None) or []


def _changed(org) -> None:
    org._dirty = True
    org.bus.emit("brain", {"list": list(org.brain)})


def _clean_text(text: str, *, automatic: bool = False) -> str:
    text = " ".join(str(text or "").split())
    if not text:
        raise _err("A Brain fact needs some text.")
    text = redact(text)
    if not automatic and len(text) > MAX_TEXT:
        raise _err(f"Brain fact is too long ({len(text)} characters, at most {MAX_TEXT}). Please shorten it.")
    return text


def _clean_cat(category: str | None) -> str:
    c = str(category or "other").strip().lower()
    return c if c in CATEGORIES else "other"


def get(org, card_id: str) -> dict:
    for c in _cards(org):
        if c["id"] == card_id:
            return c
    raise _err(f"No Brain fact {card_id}")


def to_replace(org, ids) -> list[dict]:
    """The facts a leader says are now untrue. Each must be in prompts, and not pinned."""
    out = []
    for i in dict.fromkeys(ids or []):
        c = next((c for c in active(org) if c["id"] == i), None)
        if c is None:
            raise _err(f"No Brain fact {i} to replace. Use the ids shown beside the facts under \"What this business is\".")
        if c.get("pinned"):
            raise _err(f"{i} is pinned, so only the boss changes it. Leave it out of replaces.")
        out.append(c)
    return out


def add(org, text: str, category: str = "other", source: str = "boss", by: str = "human",
        suggested: bool = False, pinned: bool = False, replaces=(), *, automatic: bool = False) -> dict:
    # Only internal answer savers may exceed the manual limit. Source is user-controlled.
    text = _clean_text(text, automatic=automatic)
    for c in org.brain:   # the same fact twice is one card
        if c["text"].lower() == text.lower():
            if c["status"] == "suggested" and not suggested:   # the boss typed what a leader suggested: approve it
                return update(org, c["id"], by=by, approved=True, category=category)
            return c
    if suggested and sum(1 for c in org.brain if c["status"] == "suggested") >= MAX_SUGGESTED:
        raise _err(f"{MAX_SUGGESTED} Brain facts are already waiting for the boss's approval. Suggest more later, or "
                   "take back one of yours that's out of date (withdraws).")
    if len(org.brain) >= MAX_CARDS:
        raise _err(f"The Brain is full ({MAX_CARDS} facts). Delete old ones first.")
    card = {"id": new_id("bf"), "text": text, "category": _clean_cat(category), "source": str(source or "")[:80],
            "ts": time.time(), "pinned": bool(pinned) and not suggested,
            "status": "suggested" if suggested else "active", "by": by}
    old = to_replace(org, replaces) if suggested else []
    if old:
        card["replaces"] = [c["id"] for c in old]
    org.brain.append(card)
    org.audit(by, "brain_add", card["id"], {"text": text, "category": card["category"], "status": card["status"],
                                            **({"replaces": card["replaces"]} if old else {})})
    if suggested:
        gone = "; ".join(f"\"{c['text']}\"" for c in old)
        org._feed("system", f"{org.name_of(by)} suggests a Brain fact: \"{text}\". "
                            + (f"Approving it also removes: {gone}. " if old else "")
                            + "Approve it in the Brain tab to share it with everyone.", from_id=by)
    _changed(org)
    return card


def update(org, card_id: str, *, by: str = "human", text: str | None = None, category: str | None = None,
           pinned: bool | None = None, approved: bool | None = None) -> dict:
    c = get(org, card_id)
    before = dict(c)
    if text is not None and text != c["text"]:
        c["text"] = _clean_text(text)
    if category is not None:
        c["category"] = _clean_cat(category)
    if approved:
        c["status"] = "active"
    if pinned is not None:
        c["pinned"] = bool(pinned)
    if c["status"] != "active":
        c["pinned"] = False
    if approved or text is not None:
        c["ts"] = time.time()   # an approved or rewritten fact counts as new
    org.audit(by, "brain_approve" if approved and before["status"] != "active" else "brain_edit", c["id"],
              {"before": before["text"], "after": c["text"], "category": c["category"], "pinned": c["pinned"]})
    if approved:   # what it makes untrue goes now; one already gone, or pinned since, is left as it is
        ids = c.pop("replaces", [])
        for old in [x for x in org.brain if x["id"] in ids and x is not c and x["status"] == "active" and not x.get("pinned")]:
            delete(org, old["id"], by=by)
    _changed(org)
    return c


def withdraw(org, by: str, card_id: str, text: str = "", category: str = "", source: str = "",
             replaces=()) -> dict | None:
    """A leader takes back a suggestion of their own that the boss hasn't approved yet; text: what it should have said.
    That's a new card, so the boss can't approve words that changed after they read them."""
    mine = {c["id"]: c for c in org.brain if c["status"] == "suggested" and c["by"] == by}
    old = mine.get(str(card_id).strip())
    if old is None:
        raise _err(f"{card_id} isn't a suggestion of yours that's waiting; only the boss changes an approved fact. "
                   + ("Yours: " + "; ".join(f"{i}: {c['text'][:80]}" for i, c in mine.items()) if mine else "You have none waiting."))
    text = _clean_text(text) if str(text or "").strip() else ""
    ok = {c["id"] for c in active(org) if not c.get("pinned")}
    kept = [i for i in old.get("replaces", []) if i in ok]
    new = [c["id"] for c in to_replace(org, replaces)] or kept      # checked before the old suggestion goes
    if text and text == old["text"] and (category or old["category"]) == old["category"] and set(new) == set(kept):
        return old
    delete(org, old["id"], by=by)
    return add(org, text, category or old["category"], source=source or old["source"], by=by, suggested=True,
               replaces=new) if text else None


def delete(org, card_id: str, by: str = "human") -> None:
    c = get(org, card_id)
    org.brain.remove(c)
    org.audit(by, "brain_delete", card_id, {"text": c["text"], "status": c["status"]})
    _changed(org)


def active(org) -> list[dict]:
    """Facts that reach prompts: pinned first, then newest first."""
    live = [c for c in _cards(org) if c.get("status", "active") == "active"]
    return sorted(live, key=lambda c: (not c.get("pinned"), -float(c.get("ts") or 0)))


def _line(c: dict, ids: bool, day: bool = False) -> str:
    text = c["text"]
    if len(text) > MAX_TEXT:
        suffix = f"… (full: search_company query={c['id']})"
        prefix = text[:MAX_TEXT - len(suffix)]
        text = (prefix.rpartition(" ")[0] or prefix).rstrip() + suffix
    elif ids:
        text += f" ({c['id']})"
    when = f", {time.strftime('%Y-%m-%d', time.localtime(float(c['ts'])))}" if day and c.get("ts") else ""
    return f"- [{c.get('category', 'other')}{when}] {text}"


def _split(org, cap: int, ids: bool) -> tuple[list[str], list[dict]]:
    """The lines every prompt has room for, and the facts that are left out of them."""
    lines, left, used = [], [], 0
    for c in active(org):
        line = _line(c, ids)
        if used + len(line) + 1 > cap:
            left.append(c)
            continue
        lines.append(line)
        used += len(line) + 1
    return lines, left


def prompt_block(org, cap: int = PROMPT_CAP, ids: bool = False) -> str:
    """The "What this business is" section for every agent's system prompt, at most `cap` characters of facts.
    ids: for leaders, who name the facts a new one replaces."""
    lines, left = _split(org, cap, ids)
    if not lines and not left:
        return ""
    more = f"\n({len(left)} older facts left out for space; the ones that fit a task come with it.)" if left else ""
    return ("\n## What this business is (facts)\nThe boss set these. Follow them in everything you write and decide; "
            "they override your own guesses. Newest first (pinned ones lead); where two disagree, the newer one wins.\n"
            + "\n".join(lines) + more + "\n")


def fitting_block(org, text: str, title: str = "", ids: bool = False) -> str:
    """Of the facts prompt_block has no room for, those about this work, for its message: a system prompt must stay the
    same from one task to the next (prompts._lessons_block). A word few facts have says more than one most of them have,
    and one in the task's title says twice as much. ids: as in prompt_block, so both leave out the same facts."""
    left = _split(org, PROMPT_CAP, ids)[1]
    if not left or not (text or title).strip():
        return ""
    named = _kind(title) - RULE_WORDS
    words = _kind(text) - RULE_WORDS | named
    about = {c["id"]: _kind(ORIGIN.sub(" ", c["text"])) - RULE_WORDS for c in active(org)}
    have: dict[str, int] = {}
    for ws in about.values():
        for w in ws:
            have[w] = have.get(w, 0) + 1
    worth = {w: math.log((len(about) + 1) / n) for w, n in have.items()}
    hits = []
    for c in left:
        every = about[c["id"]]
        both = words & every
        if not both:
            continue
        shared = sum(worth[w] for w in both)
        part = shared / (sum(worth[w] for w in every) or 1)
        score = (shared + sum(worth[w] for w in both & named)) / math.sqrt(min(len(every), 16))   # a long answer isn't held against it
        # A word in the title that hardly any other fact has is enough by itself.
        if part >= FIT_PART or any(have[w] <= 2 for w in both & named) or score >= FIT_MIN and (len(both) > 1 or both & named):
            hits.append((score, float(c.get("ts") or 0), c, part >= FIT_PART))
    hits.sort(key=lambda h: h[:2], reverse=True)
    best, used = [], 0
    for _, _, c, _ in [h for h in hits if h[3] or h[0] >= FIT_NEAR * hits[0][0]]:
        size = len(_line(c, ids, day=True)) + 1
        if len(best) < FIT_MOST and used + size <= FIT_CAP:
            best.append(c)
            used += size
    if not best:
        return ""
    best.sort(key=lambda c: -float(c.get("ts") or 0))
    return ("## More facts from the boss that fit this work\nFollow these too. They're older than most under \"What this "
            "business is\": where two disagree, the newer one wins.\n" + "\n".join(_line(c, ids, day=True) for c in best))


# ------------------------------------------------------------------ gap filling
def missing(org) -> list[tuple[str, str, str]]:
    have = {c.get("category") for c in active(org)}
    return [g for g in GAP_ASKS if g[0] not in have][:3]


def _gap_questions(org) -> list:
    comms = org.comms_agent()
    return [q for q in org.questions.values()
            if q.to_id == "human" and q.text.startswith(GAP_HEAD) and (not comms or q.from_id == comms.id)]


def gap_due(org, now: float | None = None) -> bool:
    now = now or time.time()
    comms = org.comms_agent()
    if not comms or not comms.alive or not org.cfg.get("brain", {}).get("gap_questions", True):
        return False
    if len(active(org)) >= GAP_MIN_CARDS or not missing(org):
        return False
    if not any(d.from_id == "human" for d in org.directives.values()):
        return False   # the boss hasn't started using this business yet
    if any(d.kickoff or d.checkin for d in org.directives.values()):
        return False   # the kickoff questions or the first check-ins cover it
    asked = _gap_questions(org)
    if any(q.status in ("open", "answered") for q in asked):
        return False   # waiting on one, or the boss already answered: never ask again
    if asked and now - max(q.ts for q in asked) < GAP_EVERY_S:
        return False
    if sum(1 for q in org.questions.values() if q.status == "open" and q.to_id == "human") >= 3:
        return False   # the boss has enough to answer already
    return True


def gap_text(org) -> str:
    lines = [f"{GAP_HEAD} 3 quick facts every agent here would use",
             "Saved to the Brain, so nobody asks again. One line each; skip any you like:"]
    lines += [f"- {label}: {hint}" for _cat, label, hint in missing(org)]
    return "\n".join(lines)


def maybe_ask_gap(org, now: float | None = None):
    """Ask the boss for the missing facts, if it's due. Returns the question, or None."""
    if not gap_due(org, now):
        return None
    return org.ask(org.comms_agent().id, gap_text(org), to_id="human")


def on_answer(org, q) -> list[dict]:
    """The boss answered: if it was a gap question, the answer becomes Brain facts (one per line, in the order asked)."""
    if not q.text.startswith(GAP_HEAD) or q.to_id != "human" or not (q.answer or "").strip():
        return []
    labels = {label.lower(): cat for cat, label, _ in GAP_ASKS}
    asked = [labels[ln[2:].split(":", 1)[0].strip().lower()] for ln in q.text.splitlines()
             if ln.startswith("- ") and ln[2:].split(":", 1)[0].strip().lower() in labels]
    parts = [p.strip(" -•\t") for p in q.answer.replace(";", "\n").splitlines() if p.strip(" -•\t")]
    out = []
    for i, p in enumerate(parts[:len(asked) or 1]):
        cat = asked[i] if len(parts) <= len(asked) and i < len(asked) else "other"
        head = p.split(":", 1)[0].strip().lower()   # "Price range: $20-40" names its own category
        if ":" in p and head in labels:
            cat = labels[head]
        try:
            out.append(add(org, p, cat, source="boss answer", by="human", automatic=True))
        except Exception as e:
            errorlog.note("saving an answer in the Brain", e)
    if len(parts) > len(asked) and asked:   # more lines than asked: keep the rest together
        try:
            out.append(add(org, " ".join(parts[len(asked):]), "other", source="boss answer", by="human", automatic=True))
        except Exception as e:
            errorlog.note("saving an answer in the Brain", e)
    return out
