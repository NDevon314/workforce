"""The Brain: a short set of facts about one business (brand voice, products, rules, prices, customers) that every
agent reads in its system prompt. The boss types a fact once and the whole company follows it.

A card is {id, text, category, source, ts, pinned, status, by}. status is "active" (in every prompt) or "suggested"
(a leader proposed it with add_brain_fact; it stays out of prompts until the boss approves it in the Brain tab). A
suggestion may carry `replaces`: ids of facts it makes untrue, removed when the boss approves it.

How it fills: the boss's choices on check-ins and kickoff questions are saved by themselves. A leader may also save, without
asking, a short request or answer the boss really wrote (add_words; boss_words.py checks it), and, for what the business makes and who it's for
only, the team's own best reading (assume). That one says so in its text, is never the boss's decision, and gives way:
there's one per topic, leaders correct it freely, and editing it makes it the boss's own fact. While either is missing, the
Chief of Staff's next briefing asks for it (ask_leader), so it costs no extra turn. What the boss deletes isn't saved again.
"""
from __future__ import annotations

import re
import time

from .fitting import fits, kind
from .models import new_id
from .secrets import redact

CATEGORIES = ["brand", "product", "rules", "pricing", "customers", "other"]
MAX_TEXT = 300               # characters per card
PROMPT_CAP = 2500            # characters of facts in a prompt
FIT_CAP = 1500               # characters of facts that come with a task because they fit it
FIT_MOST = 6
FIT_NEAR = 0.5               # a fact must fit at least this much as well as the best one
ORIGIN = re.compile(r'^The boss (?:decided, on|also said|said)|^The team\'s assumption|\(for ".*?"\)(?=: )')    # says where a fact came from, not what it's about
MAX_CARDS = 200
MAX_SUGGESTED = 20           # waiting for the boss; more than this and leaders are told to wait
OLD_GAP = "Brain gap: 3 quick facts every agent here would use"     # the card Workforce put to the boss up to 0.2.46
WORDS = "the boss's words"          # source of a line the boss wrote
ASSUMED = "The team's assumption (the boss hasn't said this): "
ABOUT = {"product": "what this business makes or sells", "customers": "who it's for"}     # all a leader may assume
DECLINED_KEPT = 200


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
        suggested: bool = False, pinned: bool = False, replaces=(), *, automatic: bool = False, ts: float = 0,
        assumed: bool = False, at_once: bool = False) -> dict:
    # Only internal answer savers may exceed the manual limit. Source is user-controlled.
    # at_once: a leader saves it without the boss (add_words, assume), so it never counts as their Yes to a suggestion.
    text = _clean_text(text, automatic=automatic)
    for c in org.brain:   # the same fact twice is one card
        if c["text"].lower() == text.lower() and not (at_once and c["status"] == "suggested"):
            if at_once and ts > float(c.get("ts") or 0) and c.get("source") == WORDS:     # the boss said it again since
                c["ts"] = ts
                _changed(org)
            if c["status"] == "suggested" and not suggested:   # the boss typed what a leader suggested: approve it
                return update(org, c["id"], by=by, approved=True, category=category)
            return c
    if suggested and sum(1 for c in org.brain if c["status"] == "suggested") >= MAX_SUGGESTED:
        raise _err(f"{MAX_SUGGESTED} Brain facts are already waiting for the boss's approval. Suggest more later, or "
                   "take back one of yours that's out of date (withdraws).")
    if len(org.brain) >= MAX_CARDS:
        raise _err(f"The Brain is full ({MAX_CARDS} facts). Delete old ones first.")
    card = {"id": new_id("bf"), "text": text, "category": _clean_cat(category), "source": str(source or "")[:80],
            "ts": ts or time.time(), "pinned": bool(pinned) and not suggested,
            "status": "suggested" if suggested else "active", "by": by, **({"assumed": True} if assumed else {})}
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
        c["text"] = _clean_text(text[len(ASSUMED):] if c.get("assumed") and text.startswith(ASSUMED) else text)
        if by == "human" and (c.get("assumed") or c.get("source") == WORDS):      # the boss's own now
            _decline(org, before)
            c.pop("assumed", None)
            c["source"], c["by"] = "boss", by
    if category is not None:
        c["category"] = _clean_cat(category)
        if by == "human" and c.get("assumed") and c["category"] != before["category"]:
            _decline(org, before)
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


def _decline(org, c: dict) -> None:
    """The boss deleted or changed what a leader saved by itself: no leader saves it again."""
    org.brain_declined = [*org.brain_declined, *([c["category"]] if c.get("assumed") else []), c["text"]][-DECLINED_KEPT:]


def delete(org, card_id: str, by: str = "human") -> None:
    c = get(org, card_id)
    org.brain.remove(c)
    if by == "human" and (c.get("assumed") or c.get("source") == WORDS):
        _decline(org, c)
    org.audit(by, "brain_delete", card_id, {"text": c["text"], "status": c["status"]})
    _changed(org)


def active(org) -> list[dict]:
    """Facts that reach prompts: pinned first, then newest first. What the team only assumes comes last."""
    live = [c for c in _cards(org) if c.get("status", "active") == "active"]
    return sorted(live, key=lambda c: (bool(c.get("assumed")), not c.get("pinned"), -float(c.get("ts") or 0)))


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
            + _assumed_note(org, ids) + "\n".join(lines) + more + "\n")


def _assumed_note(org, ids: bool) -> str:
    """How far to trust what the team assumed. ids: for leaders, who keep it right."""
    mine = [c for c in active(org) if c.get("assumed")]
    if not mine:
        return ""
    note = "\"The team's assumption\" isn't the boss's word: anything the boss said wins over it, whatever its date.\n"
    if ids:
        since = [c["id"] for c in mine if _said_since(org, c)]
        note = note[:-1] + (" Correct it with add_brain_fact as soon as the boss says otherwise"
                            + (f"; they've said more on that topic since: check {', '.join(since)}" if since else "") + ".\n")
    return note


def _said_since(org, c: dict) -> bool:
    return any(x["category"] == c["category"] and not x.get("assumed") and float(x.get("ts") or 0) > float(c.get("ts") or 0)
               for x in active(org))


def fitting_block(org, text: str, title: str = "", ids: bool = False) -> str:
    """Of the facts prompt_block has no room for, those about this work, for its message: a system prompt must stay the
    same from one task to the next (prompts._lessons_block). A word few facts have says more than one most of them have,
    and one in the task's title says twice as much. ids: as in prompt_block, so both leave out the same facts."""
    left = _split(org, PROMPT_CAP, ids)[1]
    if not left or not (text or title).strip():
        return ""
    fit = fits({c["id"]: kind(ORIGIN.sub(" ", c["text"])) for c in active(org)}, kind(text), kind(title))
    hits = [(fit[c["id"]][0], float(c.get("ts") or 0), c, fit[c["id"]][1]) for c in left if c["id"] in fit]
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
            "business is\": where two disagree, the newer one wins.\n"
            + ("\"The team's assumption\" isn't the boss's word: anything the boss said wins over it.\n"
               if any(c.get("assumed") for c in best) else "") + "\n".join(_line(c, ids, day=True) for c in best))


# ------------------------------------------------------------------ filling by itself
def add_words(org, by: str, words: str, category: str = "other", replaces=()) -> dict:
    """A leader saves something the boss wrote, word for word. It's dated when the boss said it, so older words never win
    over a newer decision."""
    from .boss_words import find
    got = find(org, words)
    if got is None:
        raise _err("That can't be saved as the boss's words: only a short request of theirs as a whole (up to about 280 "
                   "characters, no question, no login) or their own answer to a question without options. Leave boss_words out "
                   "and suggest it, or, for what the business makes or who it's for, use assumption.")
    text, when = got
    if _clean_text(text, automatic=True) in org.brain_declined:
        raise _err("The boss deleted or changed that in the Brain. Leave it out.")
    old = to_replace(org, replaces)
    if bad := [c["id"] for c in old if not c.get("assumed")]:
        raise _err(f"{', '.join(bad)}: with boss_words only the team's own assumption is replaced at once, and the boss's newer "
                   "words win anyway. Leave it out of replaces, or suggest the fact without boss_words.")
    card = add(org, text, category, source=WORDS, by=by, automatic=True, ts=when, at_once=True)
    for c in old:
        delete(org, c["id"], by=by)
    return card


def assume(org, by: str, text: str, category: str) -> dict:
    """A leader writes down what the boss hasn't said: one line per topic, marked as the team's own, in place of the last."""
    cat = _clean_cat(category)
    if cat not in ABOUT:
        raise _err("Only these may be assumed: " + "; ".join(f"{k} ({v})" for k, v in ABOUT.items()) + ".")
    if cat in org.brain_declined:
        raise _err(f"The boss deleted or changed what was assumed on {ABOUT[cat]}. Don't assume it again: wait for their own words.")
    text = _clean_text(text)
    text = _clean_text(ASSUMED + text.removeprefix(ASSUMED.strip()).strip())
    old = next((c for c in active(org) if c.get("assumed") and c["category"] == cat), None)
    if old and old.get("pinned"):
        raise _err(f"{old['id']} is pinned, so only the boss changes it.")
    if old and old["text"] == text:
        return old
    if old:
        delete(org, old["id"], by=by)
    return add(org, text, cat, source="assumption", by=by, assumed=True, at_once=True)


def missing(org) -> list[str]:
    """Which of ABOUT no fact says yet. A check-in or the first questions decide a product's details, not what it is."""
    have = {c["category"] for c in active(org) if c["category"] != "product" or c.get("source") not in ("check-in", "kickoff answer")}
    return [k for k in ABOUT if k not in have and k not in org.brain_declined]


def ask_leader(org, a) -> str:
    """A line for the briefing of the one leader who fills it in: the Chief of Staff, or the first leader without one.
    Not before the boss has asked for something, nor while the first choices are still with them: those say it."""
    from . import checkins, kickoff
    if a is not (org.comms_agent() or next(iter(sorted(org.top_leaders(), key=lambda x: x.hired_ts)), None)):
        return ""
    asked = [d for d in org.directives.values() if d.from_id == "human"]
    gaps = missing(org) if asked else []
    if not gaps or kickoff.open_one(org) or any(checkins.first_due(org, d) for d in asked):
        return ""
    first = min(asked, key=lambda d: d.ts)
    words = " ".join(first.text.split())
    return ("## Missing from the Brain\nNothing there says " + " or ".join(f"{ABOUT[k]} (category {k})" for k in gaps) + ". Save it this "
            "turn with add_brain_fact, one call each: a short request of the boss's that says it, copied exactly (boss_words=true), or "
            "else your best reading in one line (assumption=true). Don't ask the boss about it."
            + ("" if first.status == "open" and first.to_id == a.id else
               f"\nThe boss's first request ({first.id}): \"{words[:500]}{'…' if len(words) > 500 else ''}\""))


def retire_gap_cards(org) -> int:
    """As the business opens: the "Brain gap" card Workforce used to put to the boss goes, with no message to anyone. It
    isn't counted as answered; cards the boss answered stay as they are, and so do the facts from them."""
    old = [q for q in org.questions.values() if q.status == "open" and q.to_id == "human" and q.text.startswith(OLD_GAP)]
    for q in old:
        q.status, q.closed_ts, q.answered_by = "cancelled", time.time(), "system"
        q.withdraw_reason = "Workforce doesn't ask this any more"
        org._drop_ask_back(q)
        org._dirty = True
    return len(old)
