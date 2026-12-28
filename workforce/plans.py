"""Plan approval: for a big directive, the leader who owns it writes a short plan and the boss approves it before any
work goes out. It stops a team spending a day on the wrong approach.

- limits.plan_approval: off | big (default) | always. "big" means a directive from the boss longer than
  limits.plan_min_chars (400), or one the boss ticked "Plan first" (plan: true). A ticked box counts even when the
  setting is off: the boss asked for it on that directive.
- A directive to the Chief of Staff gets plan_state "brief": the briefs it forwards from it need the plan, from the
  leader who gets each brief.
- The leader calls submit_plan (3-8 steps, optional risks and cost). The boss gets "Plan for ...: A) Go / B) Change it:
  <note> / C) Stop". Until Go, Org.assign refuses work for the directive, except read-only research tasks
  (research_only=true, at most MAX_RESEARCH open at once) that help write the plan.
- A) Go unlocks the directive and keeps the plan on it (shown in its task tree). B) sends the boss's note back; the
  leader revises and submits again. C) closes the directive as stopped.

The state lives on the Directive (plan_state, plan) and the question (plan_for), so it survives a restart.
"""
from __future__ import annotations

import json
import re
import time

from .decisions import ADDED
from .secrets import redact

MODES = ("off", "big", "always")
PLAN_HEAD = "Plan for"
MIN_STEPS, MAX_STEPS = 3, 8
MAX_STEP, MAX_RISKS, MAX_COST = 480, 900, 480       # longer is sent back to be shortened: the boss never gets half a sentence
MAX_RESEARCH = 3                 # research tasks open at once for a directive whose plan isn't approved yet
WAITING = ("needed", "pending", "changes")   # no work goes out in these states
NOTE_MAX = 2000                              # characters of the boss's note on a plan
ADDED_LATER = "The boss added later, in their own words"
EARLIER = "Earlier in this chat (may be about something else):"
OPTIONS = ["A) Go", "B) Change it: <your note>", "C) Stop"]


def _err(msg: str) -> Exception:
    from .org import OrgError
    return OrgError(msg)


def fits(words: str) -> str:
    """The boss's words from a chat, for a card: refused, never cut, when a card can't take them whole."""
    words = words.strip()
    if len(words) > NOTE_MAX:
        raise _err(f"That's {len(words):,} characters, and a card takes {NOTE_MAX:,}. Nothing was cut or sent: say it in "
                   "shorter parts, a few sentences at a time.")
    return words


def full_text(words: str, before=()) -> str:
    """The boss's new words, then what they wrote earlier in the chat under its own heading (never as the request)."""
    return words + (f"\n\n{EARLIER}\n" + "\n".join(before) if before else "")


def judged(words: str, before=(), asked: bool = False) -> str:
    """What decides whether a chat line approves, changes or answers: the new words alone, unless staff had just asked
    something (asked): then the earlier words that say something count too, since a "yes" answers them."""
    return "\n".join([*(b for b in before if asked and not b.rstrip().endswith("?")), words])


def clip_text(text: str, n: int, clip=None) -> str:
    """A directive's text cut to n characters, except the words the boss added later: those always follow whole, since
    they sit at the end where a cut would take them first."""
    head, sep, added = (text or "").partition("\n\n" + ADDED_LATER)
    return (clip(head, n) if clip else head[:n]) + sep + added


def norm_mode(value) -> str | None:
    """off | big | always, or None when it's none of them. YAML reads a bare `off` as False."""
    if value is False or value is None:
        return "off"
    if value is True:
        return "big"
    m = str(value).strip().lower()
    return m if m in MODES else None


def mode(org) -> str:
    return norm_mode(org.cfg["limits"].get("plan_approval", "big")) or "big"


def min_chars(org) -> int:
    return int(org.cfg["limits"].get("plan_min_chars", 400) or 400)


def initial_state(org, text: str, by: str, plan_first: bool, origin=None, to_comms: bool = False,
                  first: bool = False) -> str:
    """The plan_state a new directive starts in. first: it starts a new business (kickoff.py), so it counts as big."""
    if by == "human":
        m = mode(org)
        need = plan_first or m == "always" or (m == "big" and (first or len((text or "").strip()) > min_chars(org)))
    else:   # a brief the Chief of Staff wrote from a boss directive that needs a plan
        need = bool(origin is not None and origin.plan_state in ("brief", *WAITING))
    if not need:
        return ""
    return "brief" if to_comms else "needed"


def state(org, d) -> str:
    """The directive's plan state, with a pending plan whose question is gone (withdrawn, expired) back to needed."""
    st = getattr(d, "plan_state", "") or ""
    if st == "pending":
        q = org.questions.get((d.plan or {}).get("qid") or "")
        if not q or q.status != "open":
            return "needed"
    return st


def offered(org, a) -> bool:
    """Show the leader submit_plan? Not when plan approval is off and none of its open directives asked for a plan."""
    if mode(org) != "off":
        return True
    return any(d.to_id == a.id and d.status == "open" and (d.plan_first or state(org, d) in WAITING)
               for d in org.directives.values())


def waiting(org, d) -> bool:
    return d is not None and d.status == "open" and state(org, d) in WAITING


def pending(org, d) -> bool:
    return d is not None and d.status == "open" and state(org, d) == "pending"


def above(org, aid: str) -> list:
    """Directives of the leaders above this agent that wait on a plan."""
    up, a = set(), org.agents.get(aid)
    while a is not None and a.parent_id and a.parent_id not in up:
        up.add(a.parent_id)
        a = org.agents.get(a.parent_id)
    return [x for x in org.directives.values() if x.to_id in up and waiting(org, x)]


def gate_assign(org, by: str, d, research_only: bool, parent=None) -> None:
    """Org.assign's check for work from an agent: no build work goes out for a big directive before the boss's Go.
    Besides the directive the work is for (gate), work that names no directive, or another one, is refused while one
    of the assigner's own directives waits on a plan, unless it's for a directive they own or an assignment they hold.
    The same goes for a leader below the owner whose work is for no open directive or assignment of theirs (parent): a
    team lead refused for the directive would otherwise get the same work out by leaving the directive off."""
    if by in ("human", "system"):
        return
    gate(org, d, research_only)
    mine = [x for x in org.directives.values() if x.to_id == by and waiting(org, x)]
    if not mine:
        known = d is not None and d.status == "open" or parent is not None and parent.open and parent.assignee_id == by
        if not known and not research_only and (theirs := above(org, by)):
            x = theirs[0]
            raise _err(f"Which directive is this for? {org.name_of(x.to_id)}'s plan for {x.id} isn't approved by the boss "
                       f"yet, and its work goes out only after their Go. If this is for something else, give that "
                       f"directive_id, or your assignment as for_task_id. Otherwise end your turn: "
                       f"{org.name_of(x.to_id)} hands the work out after the Go. research_only=true can go now.")
        return
    ids = ", ".join(x.id for x in mine)
    if research_only:   # research for a waiting plan must say which directive, so its cap and preamble apply
        if d is None:
            raise _err(f"Which directive is this research for? Your directive(s) {ids} wait on a plan the boss "
                       f"approves, so give directive_id.")
        return
    if d is None:
        ok = [x for x in org.directives.values() if x.to_id == by and x.status == "open" and not waiting(org, x)]
        raise _err(f"Which directive is this for? Your directive(s) {ids} wait on a plan the boss approves, so give "
                   f"directive_id. Work for them goes out only after the boss's Go; research_only=true can go now."
                   + "".join(f" Only if this work is really for {x.id} (\"{x.text[:60]}\"), give that directive_id." for x in ok)
                   + (f" Otherwise submit the plan for {ids}." if ok else ""))
    allowed = {x.id for x in org.directives.values() if x.to_id == by and x.status == "open"}
    allowed |= {t.directive_id for t in org.tasks.values() if t.open and t.assignee_id == by and t.directive_id}
    if d.id not in allowed:
        raise _err(f"Directive {d.id} isn't one of your open directives or assignments, and {ids} still wait on a "
                   f"plan. Give the directive_id this work is really for; work for {ids} goes out after the boss's Go.")


def gate(org, d, research_only: bool) -> None:
    """Org.assign calls this before work goes out for directive d. Raises when the plan isn't approved yet."""
    if not waiting(org, d):
        return
    st = state(org, d)
    if research_only:
        open_research = sum(1 for t in org.tasks.values() if t.open and not t.waiting_for and t.directive_id == d.id and t.research_only)
        if open_research >= MAX_RESEARCH:
            raise _err(f"{open_research} research tasks for {d.id} are already open. Wait for their results first.")
        return
    from . import checkins
    tail = " Only read-only research (research_only=true) can go out meanwhile."
    if checkins.first_due(org, d):
        if checkins.with_boss(org, d):
            raise _err(f"The boss is choosing the direction for {d.id}. Wait for their answer: it arrives as an event.{tail}")
        raise _err(f"The boss chooses the direction for {d.id} before anything is built. {checkins.HOW}{tail}")
    if st == "pending":
        raise _err(f"Your plan for {d.id} is waiting for the boss ({d.plan.get('qid')}). Wait for their Go before "
                   f"handing out work: you'll get their answer as an event.{tail}")
    if st == "changes":
        raise _err(f"The boss asked for changes to your plan for {d.id}: {d.plan.get('note') or '(no note)'}. "
                   f"Revise it and call submit_plan again; work goes out after their Go.{tail}")
    raise _err(f"Directive {d.id} needs a plan the boss approves first. Call submit_plan (3-8 short steps: who does "
               f"what, what gets built), then wait for the boss's Go.{tail}")


# ------------------------------------------------------------------ prompt lines (kept short: local models)
def directive_note(org, d) -> str:
    """One line for a leader's briefing under an open directive, or ""."""
    from . import checkins, kickoff
    if line := kickoff.note(org, d) or checkins.note(org, d):
        return line
    st = state(org, d)
    if st == "needed":
        return "  Plan first: submit_plan, then wait for the boss's Go."
    if st == "pending":
        return f"  Plan sent ({d.plan.get('qid')}): wait for the boss's Go before assigning work."
    if st == "changes":
        return f"  Boss wants plan changes: {(d.plan.get('note') or '')[:NOTE_MAX]}. Revise, then submit_plan again."
    if st == "approved" and d.plan.get("steps"):
        return "  Approved plan: " + clip_text("; ".join(d.plan["steps"]), 1600)
    return ""


def stall_note(org, a, d) -> str:
    st = state(org, d)
    if st not in ("needed", "changes"):
        return ""
    why = f" The boss's note: {(d.plan.get('note') or '')[:NOTE_MAX]}." if st == "changes" else ""
    return (f"SYSTEM CHECK: directive {d.id} needs a plan the boss approves before work goes out.{why} Call "
            f"submit_plan now (3-8 short steps). Don't end your turn without it.\nDirective {d.id}: {clip_text(d.text, 600)}")


# ------------------------------------------------------------------ submitting
def _whole(text, most: int, what: str) -> str:
    t = redact(" ".join(str(text or "").split()))
    if len(t) > most:
        raise _err(f"{what} is too long for a phone ({len(t)} characters, at most {most}): \"{t[:60]}…\". Shorten it, "
                   "and keep what the boss needs to decide.")
    return t


def clean_steps(steps) -> list[str]:
    if isinstance(steps, str):
        try:                             # local models often send the list as JSON text
            parsed = json.loads(steps)
        except ValueError:
            parsed = None
        steps = parsed if isinstance(parsed, list) else steps.splitlines()
    out = []
    for s in steps or []:
        s = re.sub(r"^\s*(?:[-*•]|\d+[.)]|step\s*\d+\s*[:.)-])\s*", "", " ".join(str(s or "").split()), flags=re.I)
        if s:
            out.append(_whole(s, MAX_STEP, f"Step {len(out) + 1}"))
    if not MIN_STEPS <= len(out) <= MAX_STEPS:
        raise _err(f"A plan is {MIN_STEPS}-{MAX_STEPS} short steps (you gave {len(out)}). Each: who does what, and "
                   "what gets built, e.g. 'Designer: 3 cover mockups in art/covers/'.")
    return out


def _pick(org, by: str, directive_id: str):
    did = str(directive_id or "").strip()
    if did:
        d = org.directives.get(did)
        if not d:
            raise _err(f"No directive {did}")
        return d
    mine = [d for d in org.directives.values() if d.to_id == by and d.status == "open" and state(org, d) in WAITING]
    if len(mine) == 1:
        return mine[0]
    raise _err("Give directive_id: the directive this plan is for." if mine else
               "None of your open directives needs a plan.")


def _short(text: str, n: int = 90) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n - 1].rsplit(" ", 1)[0] + "…"


def submit(org, by: str, directive_id: str = "", steps=None, risks: str = "", cost_estimate: str = ""):
    """A leader's plan for a directive: asks the boss A) Go / B) Change it / C) Stop. Returns the question."""
    d = _pick(org, by, directive_id)
    if d.to_id != by:
        raise _err(f"Directive {d.id} isn't yours to plan; {org.name_of(d.to_id)} owns it.")
    if d.status != "open":
        raise _err(f"Directive {d.id} is already {d.status}.")
    from . import kickoff
    kickoff.gate(org, by, d)
    st = state(org, d)
    if st == "approved":
        raise _err(f"The boss already approved your plan for {d.id}. Go ahead and assign the work.")
    if st not in WAITING:
        raise _err(f"Directive {d.id} doesn't need a plan. Go ahead and assign the work.")
    from . import checkins
    if checkins.first_due(org, d) and not d.plan_first:
        raise _err(f"The boss chooses the direction of a new business first. {checkins.HOW}")
    clean = clean_steps(steps)
    risks = _whole(risks, MAX_RISKS, "The risks line")
    cost = _whole(cost_estimate, MAX_COST, "The cost line")
    old = org.questions.get((d.plan or {}).get("qid") or "")
    if old and old.status == "open":   # a revision before the boss answered: one card, the newest
        org.withdraw_question(old.id, by="system", reason="replaced by a revised plan")
    origin = org.directives.get(d.origin_id or "")
    lines = [f"{PLAN_HEAD} \"{_short(origin.text if origin else d.text)}\" ({d.id}):"]
    lines += [f"- {s}" for s in clean]
    if risks:
        lines.append(f"Risks: {risks}")
    if cost:
        lines.append(f"Cost: {cost}")
    from . import roadmaps
    with_it, diffs = roadmaps.for_plan(org, d)      # a roadmap they haven't approved yet: one card, one Go
    lines += with_it + OPTIONS
    q = org.ask(by, "\n".join(lines), to_id="human", plan_for=d.id, roadmap_changes=diffs)
    roadmaps.plan_sent(org, d, q.id)
    version = int((d.plan or {}).get("version") or 0) + 1
    d.plan = {"steps": clean, "roadmap": with_it, "risks": risks, "cost_estimate": cost, "by": by, "ts": time.time(),
              "version": version, "qid": q.id, "note": (d.plan or {}).get("note", "") if st == "changes" else ""}
    d.plan_state = "pending"
    org.audit(by, "plan_submit", d.id, {"question_id": q.id, "version": version, "steps": clean, "risks": risks,
                                        "cost_estimate": cost})
    if by in org.agents:
        org.log(org.agents[by], "system", f"Submitted plan v{version} for {d.id}; waiting for the boss ({q.id}).")
    _changed(org, d)
    return q


def _changed(org, d) -> None:
    org.bus.emit("directive", d.to_dict())
    org._dirty = True


# ------------------------------------------------------------------ the boss's answer
_OPT = re.compile(r"^\s*(?:option\s+)?\(?([abc])\s*(?:[).:,\-\u2013\u2014]\s*|$)", re.I)
_CHANGE_PREFIX = re.compile(r"^\s*change(?: it)?\s*(?:[:\-\u2013\u2014]\s*|$)|^\s*change it\s+", re.I)
# Words that mean "not as it is": any of them makes an answer a change request (unless it leads with Stop).
CHANGE_WORDS = {"change", "changes", "changed", "instead", "but", "except", "revise", "add", "remove", "swap", "replace",
                "don't", "dont", "rather", "first", "without", "only", "not", "less", "more", "fewer", "skip"}
GO_WORDS = {"go", "yes", "yep", "yeah", "ok", "okay", "approve", "approved", "lgtm", "sure", "good", "great", "cool",
            "fine", "perfect", "proceed", "ahead", "looks", "look", "sounds", "do", "it", "for", "please", "a",
            "option", "let's", "lets", "thanks", "thank", "you", "alright", "yup", "plan", "the", "this", "that",
            "all", "right", "nice", "now", "with"}
STOP_WORDS = {"stop", "cancel", "abort", "drop", "halt", "kill"}
STOP_LEAD = {"no", "nope", "please", "just", "ok", "okay", "nah"}               # may come before the stop word
STOP_REST = {"it", "this", "that", "please", "now", "all", "the", "plan", "directive", "thanks", "everything", "for",
             "whole", "thing", "work", "project"}                              # may come after it
# An explicit A with a remark is still a Go, unless the remark has one of these (or a change or stop word, or a "?").
WAIT_WORDS = {"hold", "wait", "until", "before", "after", "unless", "if", "later", "pause", "once", "when",
              "pending", "provided", "providing", "assuming", "subject", "depending", "depends", "contingent", "yet", "till",
              "scratch", "nevermind", "never", "actually", "undo", "revert", "forget", "ignore", "should", "need", "needs", "must"}
# The Go must end there: "A) go over step 2 again" is a request, not a Go.
_A_GO = re.compile(r"^\s*(?:option\s+)?\(?a(?:\s*[).:,\-\u2013\u2014]\s*|\s+)(?:go(?:\s+ahead)?|approved?|yes)"
                   r"\s*(?:[.:,;!\u2013\u2014\n]|\s-\s|$)[\s.:,;!\-\u2013\u2014]*", re.I)
_A_LINE = re.compile(r"(?:option\s+)?\(?a\)?[.:]?(?:\s*go[.!]?)?", re.I)      # just the pick: "A", "A) Go"


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z]+(?:['\u2019][a-z]+)?", (text or "").lower().replace("\u2019", "'"))


def _leads_with_stop(words: list[str]) -> bool:
    i = 0
    while i < len(words) and words[i] in STOP_LEAD:
        i += 1
    return i < len(words) and words[i] in STOP_WORDS and all(w in STOP_REST for w in words[i + 1:])


def _go_remark(a: str) -> str | None:
    """What the boss added to an explicit A ("A) Go, ...", or "A" with their words on the line below), when it asks for
    no change. None for anything else."""
    first, _, more = a.partition("\n")
    mark = ADDED + ":"
    below = [x.strip() for x in more.splitlines() if x.strip()]
    if below and all(x.startswith(mark) for x in below) and _A_LINE.fullmatch(first.strip()):
        remark = " / ".join(x[len(mark):].strip() for x in below)
    elif m := _A_GO.match(a):
        remark = a[m.end():].replace(mark, "").strip()
    else:
        return None
    words = _words(remark)
    if "?" in remark or set(words) & (CHANGE_WORDS | WAIT_WORDS | STOP_WORDS):
        return None
    return "" if all(w in GO_WORDS for w in words) else remark[:NOTE_MAX]


def remark_line(note: str, what: str) -> str:
    """What the leader hears after a Go the boss put words on."""
    return (f"\nWith their Go the boss remarked, in their own words: \"{note}\"\nFollow it in the work and the briefs; "
            f"don't rewrite or resend the {what} for it. If it sets a condition or takes the Go back, hold and ask them.")


def verdict(answer: str) -> tuple[str, str]:
    """(go | change | stop, note).
    - B (or "Change it:") first, or any change word ("but", "instead", "add", ...), is a change request.
    - C, or a stop word leading the answer ("No, stop", "Cancel that"), stops.
    - A, "Option A", or only approving words ("Yes, go ahead", "Looks good", "lgtm") is Go.
    - "A) Go" with a remark that asks for no change (_go_remark) is Go, and the remark is the note.
    - Anything else is a change request too, with the boss's words as the note."""
    a = (answer or "").strip()
    m = _OPT.match(a)
    letter = m.group(1).lower() if m else ""
    rest = a[m.end():].strip() if m else a
    if letter == "c":
        return "stop", ""
    if (remark := _go_remark(a)) is not None:
        return "go", remark
    words = _words(rest)
    note = _CHANGE_PREFIX.sub("", rest, count=1).strip()
    if note.lower().strip("<>") in ("your note",):
        note = ""
    if letter == "b":
        return "change", note[:NOTE_MAX]
    if not letter and _leads_with_stop(words):
        return "stop", ""
    if any(w in CHANGE_WORDS for w in words):
        return "change", note[:NOTE_MAX]
    if letter == "a":                    # "A, hold off until Monday" is not a Go: after the letter only approving words are
        return ("go", "") if all(w in GO_WORDS for w in words) else ("change", note[:NOTE_MAX])
    if (words and all(w in GO_WORDS for w in words) and any(w not in ("a", "it", "the", "this", "that",
                                                                                         "for", "please", "plan", "with",
                                                                                         "you", "all", "now") for w in words)):
        return "go", ""
    return "change", note[:NOTE_MAX]


def on_answer(org, q) -> bool:
    """The boss answered a plan question. Returns True when it was one (handled here)."""
    did = getattr(q, "plan_for", "") or ""
    d = org.directives.get(did) if did else None
    if d is None or (d.plan or {}).get("qid") != q.id:
        return False
    kind, note = verdict(q.answer)
    leader = d.plan.get("by") or d.to_id
    d.plan["answered_ts"] = time.time()
    if d.status == "open":
        q.outcome = kind
    from . import roadmaps
    roadmaps.plan_answered(org, q.id, kind)      # also when the directive closed meanwhile: they did answer
    if d.status != "open":
        org.audit("human", "plan_answer", d.id, {"question_id": q.id, "verdict": kind, "note": note,
                                                 "skipped": f"directive already {d.status}"})
        return True
    if kind == "go":
        d.plan_state, d.plan["note"] = "approved", ""
        text = (f"The boss approved your plan for {d.id} (Go). Hand out the work now, following it:\n"
                + "\n".join(f"- {s}" for s in d.plan.get("steps") or []))
        if note:
            text += remark_line(note, "plan")
    elif kind == "change":
        d.plan_state, d.plan["note"] = "changes", note
        text = (f"The boss wants changes to your plan for {d.id}: {note or '(no note given: simplify it)'}\n"
                "Revise it and call submit_plan again. No work goes out until the boss says Go.")
    else:
        d.plan_state = "stopped"
        text = f"The boss stopped directive {d.id} at the plan stage. Drop it: no work or report is needed."
    org.audit("human", "plan_answer", d.id, {"question_id": q.id, "verdict": kind, "note": note,
                                             "version": d.plan.get("version")})
    if kind == "stop":
        _stop(org, d)
    if leader in org.agents:
        org.notify(leader, {"kind": "plan", "ref": d.id, "text": text})
        if kind == "go" and note:
            org._feed("system", f"Plan approved. Your remark was passed to {org.name_of(leader)}: \"{note}\"",
                      from_id="system", directive_id=d.id)
    _changed(org, d)
    return True


def said_in_chat(org, d, words: str, before=(), asked: bool = False) -> str:
    """The boss said something in a chat that belongs with directive d, whose plan they haven't approved. It goes into
    that plan: no second plan to approve, and nothing to say again on the card. Returns what happened, for the chat.
    Raises when the words read as a Go or a Stop on a waiting plan (only its card does that), or are more than a card
    takes (they are never cut)."""
    st, words = state(org, d), words.strip()
    said = fits(full_text(words, list(before)))
    to = (d.plan or {}).get("by") if st in ("pending", "changes") else ""       # whoever wrote the plan revises it
    to = to if to in org.agents else d.to_id
    name, last = org.name_of(to), "You'll get the new plan to approve before anything starts."
    if st == "pending":
        kind, seen = verdict(words)[0], _words(judged(words, before, asked))
        if kind != "stop":                   # only plain approving words approve ("Looks good to me"); anything more is a change
            kind = "go" if seen and set(seen) <= GO_WORDS | {"to", "me", "start", "begin", "ship"} else "change"
        if kind != "change":
            raise _err(f"{name}'s plan is waiting for your answer, and a chat can't approve or stop it. Press "
                       f"\"{'Go' if kind == 'go' else 'Stop'}\" on its card.")
        org.answer(d.plan["qid"], by="human", answer="B) Change it: " + said)
        return f"Sent to {name} as a change to the plan that was waiting for your answer. {last}"
    words = said                            # what goes into the plan: the new words first, the earlier ones under their heading
    org.audit("human", "plan_words", d.id, {"state": st, "text": said})
    if st == "changes":
        more = ((d.plan.get("note") or "") + "\n" + words).strip()
        if len(more) > NOTE_MAX:
            raise _err(f"The changes you've asked for already come to {len(more) - len(words) - 1:,} characters, and a plan's "
                       f"note takes {NOTE_MAX:,}. Nothing was cut or sent: put the rest on the plan's card once it's back.")
        d.plan["note"] = more
        text = (f"The boss added this to the changes they want to your plan for {d.id}, in their own words:\n{words}\n"
                "Put it in the revised plan (submit_plan).")
        line = f"Added to the changes you asked {name} to make to their plan. {last}"
    else:           # needed, or a brief still to be written: the plan is yet to come
        d.text = f"{d.text.rstrip()}\n\n{ADDED_LATER}: {words}"
        text = (f"The boss added this to directive {d.id}, in their own words:\n{words}\n"
                + ("Put it in the brief you write from it." if st == "brief" else "Put it in your plan (submit_plan)."))
        line = f"Added to what {name} is planning now. You'll get one plan to approve that covers it, before anything starts."
    if to in org.agents:
        org.notify(to, {"kind": "plan", "ref": d.id, "text": text})
    _changed(org, d)
    return line


def _stop(org, d) -> None:
    for t in [t for t in org.tasks.values() if t.open and t.directive_id == d.id]:
        if not t.open:
            continue   # already cancelled with its parent
        org.cancel_task(t.id, by="human", reason="The boss stopped this directive at the plan stage")
    org._close_directive(d, "human")
    origin = org.directives.get(d.origin_id or "")
    if origin and origin.status == "open":
        others = [b for b in org.directives.values() if b.origin_id == origin.id and b.id != d.id and b.status == "open"]
        if not others:
            origin.plan_state = "stopped"
            org._close_directive(origin, "human")
        comms = org.agents.get(origin.to_id)
        if comms and comms.alive:
            org.notify(comms.id, {"kind": "fyi", "ref": origin.id, "text":
                f"FYI: the boss stopped brief {d.id} (from {origin.id}) at the plan stage. "
                + ("The request is closed; nothing to report." if not others else "Its other briefs carry on.")},
                       wake=False)


# ------------------------------------------------------------------ dashboard
def view(org, did: str) -> dict | None:
    """The plan to show for a directive: its own, or else its newest brief's (a boss directive the Chief of Staff
    passed on). None when no plan is involved."""
    d = org.directives.get(did)
    if not d:
        return None
    cands = [d] + sorted((b for b in org.directives.values() if b.origin_id == did), key=lambda b: b.ts, reverse=True)
    for x in cands:
        st = state(org, x)
        if st and st != "brief":
            p = dict(x.plan or {})
            return {"directive_id": x.id, "state": st, "steps": p.get("steps") or [], "risks": p.get("risks", ""),
                    "cost_estimate": p.get("cost_estimate", ""), "note": p.get("note", ""),
                    "roadmap": p.get("roadmap") or [],
                    "version": p.get("version", 0), "question_id": p.get("qid", ""),
                    "by": p.get("by") or x.to_id, "by_name": org.name_of(p.get("by") or x.to_id),
                    "ts": p.get("ts"), "answered_ts": p.get("answered_ts")}
    return None
