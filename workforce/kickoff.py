"""The kickoff questions: before a new business does any work on the boss's first request, the Chief of Staff asks the
boss one short set of multiple-choice questions (what comes first, how big, what it may spend, for whom, look and tone).

- A business made with "New business" has org.kickoff_next set, so the boss's first directive there becomes the kickoff
  directive, whether it came with the form or was sent later. Templates and imported sessions don't set it, and
  businesses saved before this never had it.
- Until the boss answers, no agent can brief any directive onward or assign work for one (gate): what the boss sends
  meanwhile waits too, and needs a plan as well. Work the boss hands out themself goes ahead.
- ask_kickoff writes the question, so it always reads as one form with a recommended choice for every item
  (decisions.parse). An answer in codes, in the boss's own words or "go with your picks" all end the questions, and so
  does dismissing the card. A question that was withdrawn, expired or lost has to be asked again.
- The answers go into the Brain and onto every brief written from the directive. Then the usual plan approval follows,
  however short the directive was (plans.initial_state), unless limits.plan_approval is off.
- Off unless limits.kickoff_questions is true: staff research first and then bring real options (checkins.py).

The state lives on the Directive (kickoff: {state, qid, items, answer}), so it survives a restart.
"""
from __future__ import annotations

import re

MIN_ITEMS, MAX_ITEMS = 3, 6
MAX_QUESTION, MAX_OPTION = 110, 90
MAX_ANSWER = 1800                # characters of the answers on a brief
PIN_CARDS = 4                    # Brain cards the boss's own words may take (about half of what a prompt shows)
REQUEST_SHOWN = 600              # characters of the boss's request the Chief of Staff's briefing shows once briefs exist
MAX_NOTES = 2400                 # ...and of what the boss wrote next to them: its own room, so it never pushes a choice out
# topic: (its name in the Brain, the Brain category)
TOPICS = {"first_result": ("First finished thing", "product"), "size": ("Size and scope", "product"),
          "money": ("Spending", "rules"), "customers": ("Who it's for", "customers"),
          "look": ("Look and tone", "brand"), "contact": ("When to ask the boss", "rules"), "other": ("", "other")}
ASK = ("This is a new business and this is its first request. Before any work goes out, call ask_kickoff once: 4-6 "
       "quick questions for the boss, your recommended choice first in each. Skip what they already said. Nothing can "
       "be briefed or assigned until they answer.")


def _err(msg: str) -> Exception:
    from .org import OrgError
    return OrgError(msg)


def starts(org, by: str) -> bool:
    """Is this new directive the business's kickoff? Only the boss's first one is."""
    if by != "human" or not org.kickoff_next:
        return False
    org.kickoff_next = False
    return bool(org.cfg["limits"].get("kickoff_questions", False))


def state(org, d) -> str:
    """"" (no kickoff, or it's over) | ask | asked. A question that's gone without an answer is back to ask."""
    k = getattr(d, "kickoff", None) or {}
    if k.get("state") not in ("ask", "asked"):
        return ""
    q = org.questions.get(k.get("qid") or "")
    return "asked" if k["state"] == "asked" and q and q.status == "open" else "ask"


def waiting(org, d) -> bool:
    return d is not None and bool(state(org, d))


def open_one(org):
    """The directive whose questions the boss hasn't answered yet, or None. It holds the whole business."""
    return next((x for x in org.directives.values() if x.status == "open" and waiting(org, x)), None)


def said_in_chat(org, d, words: str, before=(), asked: bool = False) -> str:
    """The boss said something in a chat while the first questions hold the business. It goes with those questions, so
    they don't have to say it again there. Returns what happened, for the chat. Raises when the words are only an answer
    ("1B 2A", "go with your picks": it takes the card to answer) or more than a card takes (they are never cut)."""
    from .plans import fits, full_text, judged
    name, said = org.name_of(d.to_id), fits(full_text(words.strip(), list(before)))
    if state(org, d) == "asked":
        if (got := _codes(org.questions[d.kickoff["qid"]], judged(words.strip(), before, asked))) and (got[0] or got[1]):
            raise _err("Those words answer the first questions, and a chat can't answer them: tap your choices on their "
                       "card, or reply \"go with your picks\" there.")
        org.add_boss_note(d.kickoff["qid"], said)
        return (f"Added to the questions {name} is waiting for you to answer. It goes with your answers, and your own "
                "words win over the choices. Nothing starts until you answer them.")
    from .plans import ADDED_LATER
    d.text = f"{d.text.rstrip()}\n\n{ADDED_LATER}: {said}"
    org.audit("human", "kickoff_words", d.id, {"text": said})
    org.notify(d.to_id, {"kind": "kickoff", "ref": d.id, "text":
        f"The boss added this to directive {d.id}, in their own words, before your first questions:\n{said}\n"
        "Take it as said: don't ask about what it already answers."})
    org.bus.emit("directive", d.to_dict())
    org._dirty = True
    return (f"Added to your first request. {name} will ask you a few questions before anything starts, and won't ask "
            "about what this already says.")


def held(org, d) -> bool:
    """Nothing can happen for this directive now, so its owner isn't stalling: the questions are with the boss, or it's
    another one that waits for them to be asked."""
    x = open_one(org)
    return x is not None and (x.id != d.id or state(org, x) == "asked")


def begun(org) -> set:
    """The ids of directives with a brief, a task or a plan."""
    return ({b.origin_id for b in org.directives.values()} | {t.directive_id for t in org.tasks.values()}
            | {x.id for x in org.directives.values() if x.plan})


def _release(org) -> None:
    """The questions are over: whoever got something else from the boss meanwhile can go on with it."""
    from . import plans
    if open_one(org):
        return
    going = begun(org)
    for d in list(org.directives.values()):
        owner = org.agents.get(d.to_id)
        if d.status != "open" or d.from_id != "human" or d.id in going or d.kickoff or not owner or not owner.alive:
            continue
        st = plans.state(org, d)
        then = ("Call submit_plan now, then wait for the boss's Go." if st == "needed" else
                f"Send the brief now with forward_directive (origin_directive_id={d.id}), or close it if it went into another brief."
                if owner.role_tag == "comms" else "Hand out the work now.")
        org.notify(owner.id, {"kind": "kickoff", "ref": d.id, "text":
                              f"The kickoff questions are done, so directive {d.id} can go on:\n{plans.clip_text(d.text, 600)}\n{then}"})


def gate(org, by: str, d) -> None:
    """Refuse an agent's brief, plan or task until the boss has answered the kickoff questions."""
    if by in ("human", "system"):
        return
    from . import checkins
    if not waiting(org, org.directives.get(getattr(d, "origin_id", "") or "") or d):
        none, d = d is None, open_one(org)
        if none and d is None and org.kickoff_next and (org.cfg["limits"].get("kickoff_questions", False) or checkins.on(org)):
            raise _err("This is a new business and the boss hasn't said what to do yet. Nothing goes out before their "
                       "first directive. End your turn.")
    root = org.directives.get(getattr(d, "origin_id", "") or "") or d
    st = state(org, root) if root else ""
    if st == "asked":
        raise _err(f"The boss hasn't answered the kickoff questions for {root.id} yet ({root.kickoff['qid']}). Nothing "
                   "goes out before that; their answer arrives as an event. End your turn.")
    if st:
        raise _err(f"Directive {root.id} starts a new business: {org.name_of(root.to_id)} asks the boss the kickoff "
                   "questions first (ask_kickoff). Nothing goes out before the boss answers.")


def offered(org, a) -> bool:
    return any(d.to_id == a.id and d.status == "open" and state(org, d) == "ask" for d in org.directives.values())


def note(org, d) -> str:
    """One line for a briefing under an open directive, or ""."""
    return {"ask": "  Kickoff first: ask_kickoff. No brief, plan or work before the boss answers.",
            "asked": "  Kickoff questions sent: wait for the boss's answer before anything else."}.get(state(org, d), "")


def stall_note(org, d) -> str:
    from .plans import clip_text
    return (f"SYSTEM CHECK: directive {d.id} is waiting for you. {ASK} Don't end your turn without it.\n"
            f"Directive {d.id}: {clip_text(d.text, 600)}") if state(org, d) == "ask" else ""


# ------------------------------------------------------------------ asking
def _line(text, most: int) -> str:
    """One plain line, without its own number, letter or "recommended" remark: Workforce writes those."""
    t = " ".join(str(text or "").split()).replace("**", "")
    t = re.sub(r"\(\s*recommended\b[^)]*\)|\brecommended\b:?", "", t, flags=re.I).strip()
    t = re.sub(r"^\(?(?:\d{1,2}|[A-Ha-h])[).:]\s+", "", t).strip(" -:;,")
    if len(t) > most:
        raise _err(f"Too long for a phone ({len(t)} characters, at most {most}): \"{t[:60]}…\". Shorten it.")
    return t


def clean(questions) -> list[dict]:
    out = []
    for x in questions if isinstance(questions, list) else []:
        if not isinstance(x, dict):
            raise _err("Each question is {topic, question, options}.")
        opts = x.get("options")
        opts = [_line(o, MAX_OPTION) for o in (opts.splitlines() if isinstance(opts, str) else opts or [])]
        opts = list(dict.fromkeys(o for o in opts if o))
        q = _line(x.get("question"), MAX_QUESTION)
        if not q or not 2 <= len(opts) <= 4:
            raise _err(f"Each question needs 2-4 options, your recommended one first (\"{q[:60]}\" has {len(opts)}).")
        topic = str(x.get("topic") or "").strip().lower()
        out.append({"topic": topic if topic in TOPICS else "other", "question": q, "options": opts})
    if not MIN_ITEMS <= len(out) <= MAX_ITEMS:
        raise _err(f"You gave {len(out)} questions. Ask 4 to 6, or 3 when the request already answers the rest.")
    return out


# What Workforce asks itself when the leader can't (a small local model that never gets ask_kickoff right).
DEFAULT = [
    {"topic": "first_result", "question": "What should we finish first?",
     "options": ["A small first version you can look at", "The whole thing in one go"]},
    {"topic": "money", "question": "What may we spend?",
     "options": ["Nothing without asking you first", "Small costs are fine"]},
    {"topic": "customers", "question": "Who is it for?",
     "options": ["Whoever fits your request best", "Everyday customers", "Other businesses"]},
    {"topic": "contact", "question": "When should we ask you?",
     "options": ["Only about money, anything public, and taste", "At every step"]}]


def ask_default(org, d) -> bool:
    """The leader ended turn after turn without asking: Workforce sends a plain set, so the business isn't stuck."""
    if state(org, d) != "ask":
        return False
    try:
        ask(org, d.to_id, DEFAULT, d.id)
    except Exception as e:  # noqa: BLE001 - the usual stall alert goes out instead
        org.log(org.agents[d.to_id], "error", f"Couldn't send the usual kickoff questions for {d.id}: {e}")
        return False
    org.log(org.agents[d.to_id], "system", f"Workforce sent the boss the usual kickoff questions for {d.id}.")
    return True


def _carry(org, d) -> None:
    """The card that was open for d has gone without an answer (its asker withdrew it or was replaced): what the boss
    added to it from a chat goes on to the directive's text, so asking again doesn't lose it."""
    from .plans import ADDED_LATER
    old = org.questions.get((d.kickoff or {}).get("qid") or "")
    for m in old.thread if old is not None and old.status != "open" else ():
        if m.get("note") and m["text"] not in d.text:
            d.text = f"{d.text.rstrip()}\n\n{ADDED_LATER}: {m['text']}"
            org.audit("human", "kickoff_words", d.id, {"text": m["text"], "from_card": old.id})


def ask(org, by: str, questions, directive_id: str = ""):
    """The kickoff questions, as one card. Returns the question."""
    from .decisions import parse
    from .plans import _short
    mine = [d for d in org.directives.values() if d.to_id == by and d.status == "open" and waiting(org, d)]
    d = next((x for x in mine if not directive_id or x.id == str(directive_id).strip()), None)
    if d is None:
        raise _err("None of your open directives needs kickoff questions.")
    if state(org, d) == "asked":
        raise _err(f"The boss already has your kickoff questions ({d.kickoff['qid']}). Wait for their answer.")
    items = clean(questions)
    _carry(org, d)
    lines = [f"Before we start on \"{_short(d.text, 70)}\", {len(items)} quick questions",
             "Short on time? Reply \"go with your picks\". Your own words work too."]
    for n, it in enumerate(items, 1):
        lines.append(f"{n}) {it['question']}")
        lines += [f"{'ABCD'[i]}) {o}{' (recommended)' if not i else ''}" for i, o in enumerate(it["options"])]

    def reads(text: str) -> bool:
        got = parse(text)
        return not got["ambiguous"] and [len(x["options"]) for x in got["items"]] == [len(x["options"]) for x in items]
    if not reads("\n".join(lines)):       # the boss's request may have choices of its own in it
        lines[0] = f"Before we start, {len(items)} quick questions"
    text = "\n".join(lines)
    if not reads(text):
        raise _err("These don't read as one clear form. Write each question and option as a few plain words, with no "
                   "lists or letters inside them.")
    q = org.ask(by, text, to_id="human", kickoff_for=d.id)
    d.kickoff = {"state": "asked", "qid": q.id, "items": items}
    org.audit(by, "kickoff_ask", d.id, {"question_id": q.id, "items": items})
    _changed(org, d)
    return q


def _changed(org, d) -> None:
    org.bus.emit("directive", d.to_dict())
    org._dirty = True


# ------------------------------------------------------------------ the boss's answer
# "Go with your picks", "yes", "just start": at least one of GO, and nothing outside both.
GO = {"go", "picks", "pick", "choices", "recommended", "recommendation", "recommendations", "defaults", "suggestions",
      "yes", "yeah", "yep", "ok", "okay", "sure", "start", "begin", "skip", "fine", "good", "great", "accept"}
FILLER = {"with", "your", "the", "just", "all", "of", "them", "those", "these", "please", "looks", "sounds", "do", "it",
          "that", "questions", "ones", "use", "take", "ahead", "thanks", "you", "for", "i'll", "let's", "and",
          "to", "but", "rest", "others"}
CODE = re.compile(r"\b(\d{1,2})(\s?[A-D]|[a-d])\b")       # "1B": question 1, choice B; not "2 a week"


def _codes(q, text: str) -> tuple[dict[int, str], bool] | None:
    """({question number: letter}, whether it says "your picks") for a kickoff reply that is nothing but codes and "go
    with your picks" words. None for anything else."""
    from .plans import _words
    chosen = {int(n): c.strip().upper() for n, c in CODE.findall(text or "")}
    if getattr(q, "checkin", None):            # real choices: only words that surely mean "your picks" count
        said = set(_words(CODE.sub(" ", text or "")))
        if "?" in (text or "") or said & {"skip", "but"} or said & {"others", "rest"} and not (chosen and said & {"pick", "picks"}):
            return None
    rest, count, size = CODE.sub(" ", text or ""), q.text.count("\nA) "), _sizes(q.text)
    words = set(_words(rest))
    if words & {"pick", "picks"}:
        words -= {"everything", "else"}         # "go with your picks for everything": still that answer; "start everything" isn't
    if re.search(r"\d", rest) or not words <= GO | FILLER or not all(1 <= n <= count for n in chosen):
        return None
    if any("ABCD".index(c) >= size.get(n, 4) for n, c in chosen.items()):      # "3C" on a question with only A and B
        return None
    if re.search(r"[^\W\d_]", re.sub(r"[a-z']+", " ", rest.lower())):          # words in another script: a wish, not "ok"
        return None
    return chosen, bool(words & GO)


def _sizes(text: str) -> dict[int, int]:
    """{question number: how many options it has} from the card's text."""
    out, n = {}, 0
    for ln in text.splitlines():
        if m := re.match(r"(\d{1,2})\) ", ln):
            n = int(m[1])
            out[n] = 0
        elif n and re.match(r"[A-D]\) ", ln):
            out[n] += 1
    return out


def fill(q, answer: str) -> str:
    """"Go with your picks" on a kickoff question, or "1B, your picks for the rest": a choice for every question, as
    codes, the recommended one where the boss named none. Anything else is unchanged."""
    got = _codes(q, answer) if q.kickoff_for or getattr(q, "checkin", None) else None
    if got and got[1]:
        return " ".join(f"{i}{got[0].get(i, 'A')}" for i in range(1, q.text.count("\nA) ") + 1))
    return answer


def note_as_answer(q, answer: str, note: str) -> tuple[str, str]:
    """(answer, note) for a kickoff card. Its one text box is the note box, and the card says you can reply "go with
    your picks" or type codes: a note that is only that is an answer, not words that override one. Its codes replace
    the same-numbered ones in the answer, the rest of the answer stays, and the note is gone. A note with any other
    words in it stays a note."""
    got = _codes(q, note) if (q.kickoff_for or getattr(q, "checkin", None)) and (note or "").strip() else None
    if not got or not (got[0] or got[1]):
        return answer, note
    chosen, mine = got[0], _codes(q, answer)
    if mine:
        both = " ".join(f"{n}{c}" for n, c in sorted({**mine[0], **chosen}.items()))
        return (fill(q, both + " picks") if got[1] or mine[1] else both), ""
    had = {int(n) for n, _ in CODE.findall(answer)}        # an answer with words of its own: only the codes change
    answer = CODE.sub(lambda m: m[1] + chosen.get(int(m[1]), m[2].strip().upper()), answer)
    first, nl, more = answer.partition("\n")
    return " ".join([first, *(f"{n}{c}" for n, c in sorted(chosen.items()) if n not in had)]).strip() + nl + more, ""


def _spell_out(items: list[dict], answer: str) -> str:
    """The boss's own words with any code in them ("1B, and at most $50") written out, since a code means nothing later."""
    def full(m):
        it = items[int(m[1]) - 1] if 1 <= int(m[1]) <= len(items) else None
        i = "ABCD".index(m[2].strip().upper())
        return f"{it['question']} {it['options'][i]}" if it and i < len(it["options"]) else m[0]
    return CODE.sub(full, answer).strip()


def _by_item(items: list[dict], answer: str) -> dict[int, str]:
    """{item number: what the boss chose} from an answer decisions.settle spelled out ("1B What first?: A demo"), or
    {} for one in the boss's own words."""
    got = {}
    codes = CODE.findall(answer)
    if len(answer.splitlines()) == 1 and len(codes) > 1 and any(
            not 1 <= int(n) <= len(items) or "ABCD".index(c.strip().upper()) >= len(items[int(n) - 1]["options"]) for n, c in codes):
        return {}               # one line of codes that doesn't all fit the questions: it's their own words, not a pick of the first
    for ln in answer.splitlines():
        m = re.match(r"(\d{1,2})([A-D]?) (.*)$", ln)
        it = items[int(m[1]) - 1] if m and 1 <= int(m[1]) <= len(items) else None
        if it and m[2] and "ABCD".index(m[2]) < len(it["options"]):
            got[int(m[1])] = it["options"]["ABCD".index(m[2])]
        elif it and m[3].startswith(it["question"] + ":"):
            got[int(m[1])] = m[3][len(it["question"]) + 1:].strip()
    return got


def _chunks(text: str, size: int, most: int = 10) -> list[str]:
    """A note cut on word boundaries into at most `most` pieces of `size` characters (10: the longest note a card takes,
    whole)."""
    out, cur = [], ""
    for w in text.split():
        w = w[:size]
        if cur and len(cur) + 1 + len(w) > size:
            out.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    return (out + ([cur] if cur else []))[:most]


def _finish(org, d, answer: str, said: bool) -> None:
    """The questions are over. said: the boss answered, rather than dismissing the card."""
    from . import brain, checkins, decisions
    mark = decisions.ADDED + ":"
    notes = [ln.strip()[len(mark):].strip() for ln in answer.splitlines() if ln.strip().startswith(mark)]
    notes = [n for n in notes if n]
    answer = "\n".join(ln for ln in answer.splitlines() if not ln.strip().startswith(mark))
    items = d.kickoff.get("items") or []
    got = _by_item(items, answer) if said else {}
    own_words = said and not got
    if own_words:
        answer = _spell_out(items, answer)
    lines = [f"- {it['question']} {got[n]}" for n, it in enumerate(items, 1) if n in got]
    rest = [f"- {it['question']} {it['options'][0]}" for n, it in enumerate(items, 1) if n not in got]
    if own_words:
        lines = [f"In the boss's words: {answer}"]
    if rest:
        lines += ["Where that doesn't say, your own recommended choices:" if own_words else
                  "Not answered, so your own recommended choices:", *rest]
    head = [f"In the boss's own words (these win wherever they differ from a choice below): {n}" for n in notes]
    where = f" … (all of it: docs/boss-decisions/{d.kickoff.get('qid')}.md)" if said else " … (cut here)"
    if sum(len(x) + 1 for x in head) > MAX_NOTES:      # more than their room: short notes keep theirs, the long ones share the rest
        room, left = [0] * len(head), MAX_NOTES - len(head)
        for k, i in enumerate(sorted(range(len(head)), key=lambda i: len(head[i]))):
            room[i] = min(len(head[i]), left // (len(head) - k))
            left -= room[i]
        head = [x if len(x) <= room[i] else x[:max(room[i] - len(where), 0)].rstrip() + where for i, x in enumerate(head)]
    d.kickoff.update(state="done", answer="\n".join(head + ["\n".join(lines)[:MAX_ANSWER]]))
    own, more = "The boss's own words (they win over any other fact that differs): ", where
    parts = [p for n in notes for p in _chunks(n, brain.MAX_TEXT - len(own) - len("(9/9) "))]
    kept = parts[:PIN_CARDS]        # pinned cards come first in every prompt: more would leave no room for any other fact
    if len(parts) > len(kept):
        kept[-1] = kept[-1][:brain.MAX_TEXT - len(own) - len("(9/9) ") - len(more)].rstrip() + more
    for i, part in enumerate(kept, 1):   # first, so a full Brain never loses them; numbered, since cards aren't kept in order
        try:
            brain.add(org, own + (f"({i}/{len(kept)}) " if len(kept) > 1 else "") + part, "rules", source="kickoff answer",
                      by="human", pinned=True, automatic=True)
        except Exception:  # noqa: BLE001
            break
    facts = [((TOPICS[it["topic"]][0] or it["question"]) + ": " + got[n], TOPICS[it["topic"]][1])
             for n, it in enumerate(items, 1) if n in got]
    if own_words:
        facts = [(ln, "other") for ln in answer.splitlines() if ln.strip()][:MAX_ITEMS]
    for text, cat in facts:
        try:
            brain.add(org, text, cat, source="kickoff answer", by="human", automatic=True)
        except Exception:  # noqa: BLE001 - a full Brain never holds up the start
            break
    _changed(org, d)
    leader = org.agents.get(d.to_id)
    if not leader:
        return _release(org)
    then = (f"Now write the brief and send it with forward_directive (origin_directive_id={d.id}); Workforce adds these "
            "answers to it." if leader.role_tag == "comms" else
            f"The boss chooses the direction next. {checkins.HOW}" if checkins.first_due(org, d) else
            "Now submit_plan, then wait for the boss's Go." if d.plan_state == "needed" else "Now hand out the work.")
    org.notify(leader.id, {"kind": "kickoff", "ref": d.id, "text":
        (f"The boss answered the kickoff questions for {d.id}. " if said else
         f"The boss dismissed the kickoff questions for {d.id}, so go with your own choices. ")
        + ("Their answers are in the Brain already: don't suggest those facts again. " if facts else "")
        + ("Where the boss's own words differ from a choice, their words win: write it that way, and don't pass on the "
           "choice they overrode. " if notes else "")
        + f"Don't ask about any of this again. {then}\nTheir answers:\n{d.kickoff['answer'][:MAX_ANSWER + MAX_NOTES]}"
        + (f"\nTheir request, whole, since the briefings cut it:\n{d.text.strip()}" if len(d.text.strip()) > REQUEST_SHOWN else "")})
    _release(org)


def on_answer(org, q, dismissed: bool = False, notes=()) -> bool:
    """The boss answered (or dismissed) a kickoff question. True when it was one, handled here. notes: what they wrote
    on a card they dismissed; with an answer, the notes are on it already."""
    from .decisions import ADDED
    d = org.directives.get(getattr(q, "kickoff_for", "") or "")
    if d is None or d.status != "open" or (d.kickoff or {}).get("qid") != q.id or d.kickoff.get("state") != "asked":
        return False
    _finish(org, d, "\n".join([q.answer or "", *(f"{ADDED}: {n}" for n in notes)]), said=not dismissed)
    org.audit("human", "kickoff_answer", d.id, {"question_id": q.id, "dismissed": dismissed,
                                                "answer": d.kickoff["answer"][:MAX_ANSWER + MAX_NOTES]})
    return True


def with_answers(org, origin, brief: str) -> str:
    """A brief written from the kickoff directive, with the boss's answers on it."""
    said = (getattr(origin, "kickoff", None) or {}).get("answer") or ""
    if not said:
        return brief
    ask = origin.text.strip()
    whole = f"\n\nThe boss's own request, whole (what the brief above leaves out of it is theirs too):\n{ask}" \
        if len(ask) > REQUEST_SHOWN and ask not in brief else ""        # a long request is cut in the briefings: it goes along
    return f"{brief}{whole}\n\nThe boss's kickoff answers (settled, don't ask again):\n{said[:MAX_ANSWER + MAX_NOTES]}"


HELLO = {"hi", "hello", "hey", "yo", "howdy", "greetings", "morning", "afternoon", "evening", "good", "there", "anyone", "anybody",
         "someone", "here", "test", "testing", "ping", "thanks", "thank", "you", "ok", "okay", "cool", "nice", "is", "are", "how",
         "doing", "going", "it", "working", "this", "does", "work", "online", "ready", "everyone", "all", "team", "up", "what's",
         "can", "hear", "see", "me", "awake", "on", "the", "a", "just", "to", "say", "folks", "guys"}


WORK = {"make", "build", "create", "write", "start", "design", "draw", "find", "set", "launch", "sell", "open", "add", "fix", "help",
        "get", "plan", "research", "grow", "run", "publish", "develop", "compare", "turn", "want", "need"}


def _small_talk(text: str) -> bool:
    """A greeting (only HELLO words) or a short question that asks for no work ("What can you do?"), not a request."""
    words = re.findall(r"[^\W_]+(?:'[^\W_]+)?", (text or "").lower().replace("\u2019", "'"))
    return len(words) <= 8 and (all(w in HELLO for w in words) or text.strip().endswith("?") and not WORK & set(words))


def check_close(org, by: str, d) -> None:
    """Staff can't close a kickoff directive to get past the questions. A "hi" can be answered and closed."""
    if by not in ("human", "system") and waiting(org, d) and not _small_talk(d.text):
        gate(org, by, d)


def hand_to(org, d, leader) -> None:
    """This leader gets the kickoff directive now (its owner was fired, or the one before it was only a "hi")."""
    from .plans import initial_state
    _carry(org, d)
    d.to_id = leader.id
    d.kickoff = {"state": "ask"}
    d.plan_state = initial_state(org, d.text, "human", d.plan_first, to_comms=leader.role_tag == "comms", first=True)
    org.notify(leader.id, {"kind": "directive", "ref": d.id, "text": f"Directive {d.id} from the boss:\n{d.text}\n{ASK}"})
    _changed(org, d)


def on_close(org, d) -> None:
    """Closed before the questions were answered ("hi", or the boss dropped it): the boss's next directive starts the
    business, or the one they sent meanwhile if nobody has begun on it. Once other work is going, it has started."""
    if (d.kickoff or {}).get("state") not in ("ask", "asked"):
        return
    q = org.questions.get(d.kickoff.get("qid") or "")
    if q and q.status == "open":
        org.withdraw_question(q.id, by="system", reason="its directive was closed")
    going = begun(org)
    later = [x for x in org.directives.values() if x.from_id == "human" and x.id != d.id and x.ts >= d.ts
             and not (x.status != "open" and x.id not in going)]      # answered and closed: another "hi"
    if not later:
        org.kickoff_next = not org.tasks
    elif all(x.status == "open" and x.id not in going for x in later):
        x = min(later, key=lambda x: x.ts)
        if (owner := org.agents.get(x.to_id)) and owner.alive:
            hand_to(org, x, owner)
    _release(org)
