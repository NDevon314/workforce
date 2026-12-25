"""Check-ins: staff bring the boss real options, from research, at the choices that shape the product, and the boss steers.

- check_in (a leader's tool) sends one card with 1-4 choices. Each has 2-4 options that differ, what the research found,
  what each option leads to and the recommended one first. based_on names the finished research (tasks or files) behind
  it: a check-in without any is sent back.
- The first request of a new business always gets one (directive.checkin["first"]): only research goes out in that business
  before the boss has chosen. The answer is the go-ahead, so no separate plan is asked for, unless the boss ticked "Plan first" or
  limits.plan_approval is "always".
- After that, one is due each time limits.check_in_every tasks were finished for a request since the boss last chose.
  Its leader hears it's coming at two thirds of the way, so the research can be done while the work goes on. Once it's
  due, new building work for that request waits until the check-in is SENT. It doesn't wait for the answer: what doesn't
  depend on it carries on.
- Workforce acts by itself only on plain picks ("1B 2A", a tap, "go with your picks"). Anything in the boss's own words is
  read by the leader who asked, who writes down what was decided (settle_check_in, shown to the boss) or brings other
  options. Until then nothing counts as chosen, so "no", "wait" or "something else" never starts work.
- What was decided goes to the Brain (every agent reads it), to whoever asked, and to the other leaders working on the
  request. An item left open means the recommended choice for now.
- limits.check_in_every: 0 turns all of it off.

State: Directive.checkin ({first, ts, told, qid, decided, refused}) and Question.checkin ({directive, items, settled, reading}).
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import errorlog, parked
from .secrets import redact

MAX_CHOICES = 4
MAX_QUESTION, MAX_CHOICE, MAX_LEADS, MAX_FOUND, MAX_NEWS = 110, 60, 140, 260, 260
FIRST_RESEARCH = 3      # research tasks before a new business's boss gets options; more can go out once they have them
MIN_FOUND, MIN_FILE = 20, 200           # characters; less isn't a finding
# topic: (its name in the Brain, the Brain category)
TOPICS = {"direction": "product", "audience": "customers", "look": "brand", "scope": "product", "next": "product",
          "money": "rules", "other": "other"}
# Options that leave the boss nothing to choose between.
EMPTY = {"yes", "no", "go", "go ahead", "approve", "approved", "ok", "okay", "stop", "change", "change it", "continue",
         "keep going", "wait", "reject", "do it", "dont", "don't", "not yet", "agree", "disagree"}
UNDECIDED = {"no", "none", "nothing", "not yet", "not now", "wait", "stop", "hold", "on hold", "later", "undecided", "unsure", "not sure", "unclear",
             "tbd", "maybe", "no decision", "nothing yet", "none of them", "none of these", "other options", "n/a"}
# What a card with options may be about before the first choice, besides that choice: said in its separate_reason.
OTHER_KINDS = re.compile(r"\b(?:money|spend\w*|pay\w*|buy\w*|purchas\w*|budget|account|log-?in|sign-?in|password|access|permission|permit\w*|"
                         r"licen[cs]\w*|legal|law|safety|security|privacy)\b", re.I)
SOURCE = "check-in"


def _err(msg: str) -> Exception:
    from .org import OrgError
    return OrgError(msg)


def every(org) -> int:
    try:
        return max(0, int(org.cfg["limits"].get("check_in_every", 12) or 0))
    except (TypeError, ValueError):       # "off"
        return 0


def on(org) -> bool:
    return every(org) > 0


def _root(org, d):
    from .roadmaps import _root as root
    return root(org, d) if d is not None else None


def _question(org, root):
    q = org.questions.get((root.checkin or {}).get("qid") or "") if root is not None else None
    return q if q is not None and q.status == "open" else None


def first_due(org, d) -> bool:
    """Is this the first request of a new business, whose options the boss hasn't chosen from yet?"""
    root = _root(org, d)
    return bool(on(org) and root is not None and root.status == "open" and root.checkin.get("first")
                and not root.checkin.get("decided"))


def with_boss(org, d) -> bool:
    return _question(org, _root(org, d)) is not None


def reading(org, by: str = "") -> list:
    """Check-ins the boss answered in their own words, and the leader hasn't written down what was decided."""
    return [q for q in org.questions.values() if q.checkin and q.checkin.get("reading") and (not by or _reader(org, q) == by)]


def _reader(org, q) -> str:
    """Who works out what the boss's own words decided: whoever asked, or whoever took over from them."""
    a, seen = org.agents.get(q.checkin.get("reading") or ""), set()
    while a is not None and not a.alive and a.id not in seen:
        seen.add(a.id)
        a = org.agents.get(a.replaced_by or a.parent_id or "")
    if a is None or not a.alive or a.kind != "leader" or a.status == "paused":
        root = org.directives.get(q.checkin.get("directive") or "")
        a = (_asker(org, root) if root is not None else None) or next((x for x in org.top_leaders() if x.role_tag != "comms"), a)
    return a.id if a is not None else ""


def can_settle(org, by: str) -> list:
    """The check-ins this leader may write a decision down for: those it's reading, and the newest one of a request it read
    already, so a misreading can be put right."""
    return reading(org, by) + [q for q in org.questions.values() if q.checkin and q.checkin.get("read_by") == by and not q.checkin.get("reading")
                               and (d := org.directives.get(q.checkin.get("directive") or "")) is not None and d.status == "open"
                               and d.checkin.get("qid") == q.id]


def on_hold(org, root) -> bool:
    q = _unread(org, root)
    return q is not None and bool(q.checkin.get("hold"))


def _unread(org, root):
    return next((q for q in reading(org) if root is not None and q.checkin.get("directive") == root.id), None)


def held(org, d) -> bool:
    """The next move on this request isn't this leader's (it's the boss's, or whoever reads their answer): no stalling."""
    root = _root(org, d)
    q = _unread(org, root)
    return on_hold(org, root) or q is not None and _reader(org, q) != d.to_id or with_boss(org, d) and first_due(org, d)


# ------------------------------------------------------------------ when one is due
def finished(org, root) -> int:
    """Pieces of work finished for this request since the boss last chose something for it."""
    since = float(root.checkin.get("ts") or root.ts)
    n = 0
    for t in org.tasks.values():
        a = org.agents.get(t.assignee_id or "")
        if (t.status == "done" and t.updated_ts > since and not t.research_only and not t.fanout and not t.fanout_of
                and not (a is not None and a.kind == "leader") and _root(org, org.directives.get(t.directive_id or "")) is root):
            n += 1
    return n


def due(org, root) -> bool:
    return bool(on(org) and root is not None and root.from_id == "human" and root.status == "open"
                and not _question(org, root) and finished(org, root) >= every(org))


def _holds(org, root) -> list:
    """The leaders with an open brief for a request who can act on it now, newest brief first."""
    ds = sorted((d for d in org.directives.values() if d.status == "open" and _root(org, d) is root), key=lambda d: d.ts, reverse=True)
    found = [org.agents.get(d.to_id) for d in ds]
    return [a for a in found if a is not None and a.alive and a.role_tag != "comms" and a.status != "paused"]


def _asker(org, root):
    """Who brings the options for a request."""
    return next(iter(_holds(org, root)), None)


HOW = ("Get the facts first (one or two short research_only tasks, or the results you already have; enough to tell the options apart, "
       "not a full study: the boss is waiting to choose), then call check_in once: "
       "the choices that shape what comes next, each with 2-4 options that really differ, what was found, and your pick "
       "first. Show the boss something to look at when that helps.")


def _enough(org, by: str, d) -> None:
    """Research before the first options is short: a leader could go on looking things up while the boss sees nothing."""
    root = _root(org, d) or next((_root(org, x) for x in org.directives.values() if x.to_id == by and x.status == "open" and first_due(org, x)), None)
    if root is None or not first_due(org, root) or with_boss(org, root) or _unread(org, root):
        return
    last = org.questions.get(root.checkin.get("qid") or "")       # they turned the last options down: new research is fine
    ts = [t for t in org.tasks.values() if t.research_only and not t.fanout_of and t.created_ts > (last.ts if last else 0)
          and (t.status == "done" or t.open and (not t.waiting_for or parked.report(t)))     # parked with nothing: no research
          and _root(org, org.directives.get(t.directive_id or "")) is root]
    if len(ts) < FIRST_RESEARCH:
        return
    left = [t.id for t in ts if t.open and not t.waiting_for and t.assignee_id != by]
    if by not in [a.id for a in _holds(org, root)]:
        raise _err(f"There's enough research for the boss's first choice ({len(ts)} tasks). Report what you have now: "
                   f"{org.name_of(getattr(_asker(org, root), 'id', ''))} brings the boss the options.")
    raise _err(f"That's enough research for the boss's first choice ({len(ts)} tasks); they've seen nothing yet. "
               + (f"Wait for {', '.join(left)}, then call check_in" if left else "Call check_in now")
               + " with what you have, and say in 'found' what isn't known yet. After sending, assign only research useful whichever option the boss picks.")


def check_card(org, by: str, text: str, directive_id: str = "", reason="") -> None:
    """The first options go to the boss as a check-in, not as an ordinary card: Workforce couldn't tell from that what they
    chose, so the work would stay held after their answer."""
    from .decisions import parse
    a = org.agents.get(by)
    if not on(org) or a is None or a.kind != "leader" or isinstance(reason, str) and OTHER_KINDS.search(reason):
        return
    other = (" Only if it isn't about the product at all but about spending money, an account, a permission, the law or safety: "
             "send it again with a separate_reason that says which.")
    d = org.directives.get(directive_id or "")
    roots = [_root(org, d)] if d is not None else list(org.directives.values())
    root = next((x for x in roots if x is not None and first_due(org, x) and _root(org, x) is x), None)
    if root is None or on_hold(org, root) or (lead := _asker(org, root)) is None or a.role_tag != "comms" and a not in _holds(org, root):
        return
    got = parse(text)
    if not (got["multi"] or len(got["options"]) >= 2):
        return
    if with_boss(org, root):
        raise _err(f"The boss has the options for {root.id} already. Wait for their answer.{other}")
    if a.role_tag == "comms":
        raise _err(f"The boss's first choices for {root.id} reach them as a check-in, which only {lead.name} ({lead.title}, id {lead.id}) can "
                   "send. If they think it's out, it isn't: send_message them to call check_in now, and give them anything you'd add. "
                   "If you only need to know what the boss means, ask that in one plain question without options." + other)
    raise _err(f"Bring the boss these options with check_in: it's how their choice for {root.id} gets recorded and the work released.{other}")


def _tell(org, root, stage: int) -> None:
    if int(root.checkin.get("told") or 0) >= stage or (a := _asker(org, root)) is None:
        return
    root.checkin["told"] = stage
    n = finished(org, root)
    if stage == 1:
        text = (f"A check-in with the boss is coming up for {root.id}: {n} pieces of work are finished since they last chose "
                f"something, and it's due at {every(org)}. Start finding out what they should decide next, and carry on "
                f"meanwhile. {HOW}")
    else:
        text = (f"CHECK-IN DUE for {root.id}: {n} pieces of work are finished since the boss last chose something. New building "
                f"work for it goes out again once you've sent the check-in (you don't have to wait for the answer). {HOW}")
    org.notify(a.id, {"kind": "checkin", "ref": root.id, "text": text})
    org._dirty = True


def after_task(org, t) -> None:
    """A task was finished: is it time to bring the boss the next choices?"""
    root = _root(org, org.directives.get(t.directive_id or ""))
    if not on(org) or root is None or root.from_id != "human" or root.status != "open" or _question(org, root) or first_due(org, root):
        return
    n = finished(org, root)
    if n >= every(org):
        _tell(org, root, 2)
    elif n >= max(1, every(org) * 2 // 3):
        _tell(org, root, 1)


def gate(org, by: str, d, research_only: bool, parent=None) -> None:
    """Org.assign: no building in a new business before the boss chose its direction, and none for a request whose check-in is
    due until it has been sent."""
    if by in ("human", "system") or not on(org):
        return
    if research_only:
        return _enough(org, by, d)
    root = _root(org, d)
    if (q := _unread(org, root)) is not None:       # they hear it when it's settled
        root.checkin["refused"] = sorted({*root.checkin.get("refused", []), by})
    if q is not None and q.checkin.get("hold"):
        raise _err(f"The boss said no or wait on {root.id} ({q.id}: \"{q.checkin.get('words', '')[:300]}\"), so nothing new starts on it. "
                   "When they come back to it, settle_check_in or check_in again.")
    for x in org.directives.values():
        if first_due(org, x) and _root(org, x) is x and not on_hold(org, x):     # on hold: the business can do something else
            x.checkin["refused"] = sorted({*x.checkin.get("refused", []), by})
            raise _err((f"The boss is choosing the direction of this new business ({x.id}). Wait for their answer: it arrives as an event. "
                        if with_boss(org, x) else f"The boss chooses the direction of this new business ({x.id}) before anything is built. {HOW} ")
                       + "Only assign research (research_only=true) useful whichever option the boss picks. Wait on anything that depends on their answer.")
    if root is None and parent is None:
        mine = [x for x in org.directives.values() if x.to_id == by and x.status == "open" and due(org, _root(org, x))]
        if mine:
            raise _err(f"Which directive is this for? A check-in is due for {', '.join(x.id for x in mine)}. Give directive_id.")
    if (q := _unread(org, root)) is not None:
        raise _err(f"The boss answered {q.id} in their own words. " + ("Work out what they decided first: settle_check_in, or check_in again."
                   if _reader(org, q) == by else f"{org.name_of(_reader(org, q))} is working out what they decided; wait for that."))
    if root is None or not due(org, root):
        return
    holders = _holds(org, root)
    if not holders:            # nobody could send it: holding the work would only stop it for good
        return
    _tell(org, root, 2)
    n = finished(org, root)
    if by not in [a.id for a in holders]:
        root.checkin["refused"] = sorted({*root.checkin.get("refused", []), by})
        raise _err(f"The boss gets to choose first: {n} pieces of work are finished for {root.id} since they last did. {holders[0].name} "
                   f"({holders[0].title}) brings them the options and has been told; you'll hear when you can go on. "
                   "research_only=true can go now. Work already given out carries on.")
    raise _err(f"The boss gets to choose first: {n} pieces of work are finished for {root.id} since they last did. "
               f"{HOW} New work can go out right after you send it; research_only=true can go now.")


def check_close(org, by: str, d) -> None:
    """Staff can't finish a request the boss is still choosing for."""
    if by in ("human", "system"):
        return
    d = _root(org, d)
    if (q := _unread(org, d)) is not None:
        raise _err(f"The boss answered {q.id} in their own words. Write down what they decided first (settle_check_in).")
    if with_boss(org, d):
        raise _err(f"The boss is still choosing from your options for {d.id}. Don't close it: their answer decides what's next.")
    if first_due(org, d):
        raise _err(f"The boss hasn't chosen a direction for {d.id} yet, so it isn't delivered. {HOW}")


def on_close(org, d) -> None:
    """The boss closed a request: its open options go too, and a first request nobody built anything for leaves the business new."""
    if (q := _question(org, d)) is not None:
        org.withdraw_question(q.id, by="system", reason="its request was closed")
    if (q := _unread(org, d)) is not None:
        q.checkin["reading"] = ""
    if on(org) and d.checkin.get("first") and not d.checkin.get("decided") and all(t.research_only for t in org.tasks.values()):
        org.kickoff_next = not any(x.checkin.get("first") and x.status == "open" for x in org.directives.values())


def _said(org, root) -> str:
    """What the boss wrote on a card that was then taken back (its asker left): it still counts."""
    q = org.questions.get((root.checkin or {}).get("qid") or "")
    words = [m["text"] for m in q.thread if m.get("by") == "human" and m["text"] != org.EXPLAIN] if q is not None and q.status == "cancelled" else []
    return f" The boss wrote on the earlier card, so take it along: {' / '.join(words)[:1500]}" if words else ""


def note(org, d) -> str:
    """One line under an open directive in its leader's briefing, or ""."""
    root = _root(org, d)
    if not on(org) or root is None or root.from_id != "human":
        return ""
    if (q := _unread(org, root)) is not None:
        who = _reader(org, q)
        if q.checkin.get("hold"):
            return (f"  ON HOLD: the boss answered check-in {q.id}: \"{q.checkin.get('words', '')[:1500]}\". Nothing new starts on this until "
                    "they come back to it. When they do: settle_check_in, or check_in again.")
        return (f"  The boss answered check-in {q.id} in their own words: \"{q.checkin.get('words', '')[:1500]}\". " + (
            "Write down what they decided (settle_check_in), or bring other options (check_in)." if who == d.to_id else
            f"{org.name_of(who)} is working out what they decided."))
    if (q := _question(org, root)) is not None:
        return (f"  Check-in with the boss ({q.id}): " + ("only research goes out until they answer." if first_due(org, root) else
                "carry on with what doesn't depend on it, hold what does."))
    if first_due(org, root):
        return "  Research first, then check_in with real options. Only research_only work goes out before the boss chooses." + _said(org, root)
    if due(org, root):
        return "  CHECK-IN DUE: call check_in before more building work goes out." + _said(org, root)
    return ""


def stall_note(org, d) -> str:
    from .plans import clip_text
    root = _root(org, d)
    if (q := _unread(org, root)) is not None:
        return "" if held(org, d) else f"SYSTEM CHECK: {_read_this(org, q)}"
    if with_boss(org, d):
        return ""
    if first_due(org, d):
        return (f"SYSTEM CHECK: directive {d.id} starts a new business, and the boss chooses its direction first. {HOW} Nothing is "
                f"moving now, so do one of those this turn.{_said(org, root)}\nDirective {d.id}: {clip_text(d.text, 600)}")
    if due(org, root):
        return (f"SYSTEM CHECK: your team has nothing open for {d.id}, and a check-in with the boss is due. If it's delivered, report "
                f"it (report_to_boss, close_directive=true). If there's more to do: {HOW}\nDirective {d.id}: {clip_text(d.text, 600)}")
    return ""


# ------------------------------------------------------------------ asking
def _line(text, most: int, what: str) -> str:
    """One plain line, without its own number, letter or "recommended" remark: Workforce writes those."""
    t = " ".join(str(text or "").split()).replace("**", "")
    t = re.sub(r"\(\s*(?:recommended|rec)\b[^)]*\)|\brecommended\b:?", "", t, flags=re.I).strip()
    t = redact(re.sub(r"^\(?(?:\d{1,2}|[A-Ha-h])[).:]\s+", "", t).strip(" -:;,"))
    if len(t) > 2 * most:       # a little over isn't worth sending the whole card back
        raise _err(f"{what} is too long for a phone ({len(t)} characters, aim for {most}): \"{t[:60]}…\". Shorten it.")
    return t


def _option(o) -> tuple[str, str, str]:
    if not isinstance(o, dict):
        o = dict(zip(("choice", "leads_to"), str(o or "").split(":", 1)))
    return (_line(o.get("choice"), MAX_CHOICE, "An option").rstrip("."), _line(o.get("leads_to"), MAX_LEADS, "What an option leads to"),
            str(o.get("image") or "").strip())


# What a sketch may hold: how many numbers each shape takes (poly: 3 to 8 points) and the only colour words.
MAX_SHAPES = 24
SHAPES = {"rect": 4, "circle": 3, "line": 4, "arrow": 4, "text": 2, "poly": 0}
TONES = ("main", "soft", "accent", "warn", "ground", "sky")


def _sketch(raw) -> list:
    """Parse a small drawing language. Never accept SVG or arbitrary attributes."""
    if not isinstance(raw, str) or len(raw) > 1200:
        raise ValueError("expected a short drawing string")
    parts = raw.split("|")
    if len(parts) > MAX_SHAPES:
        raise ValueError(f"at most {MAX_SHAPES} shapes")
    shapes = []
    for part in parts:
        kind, *fields = part.split() or [""]
        label, tone = "", []
        if kind == "text":
            fields, label = fields[:2], " ".join(fields[2:])
        elif fields and (fields[-1] in TONES or fields[-1] == "dash" and kind in ("line", "arrow")):
            tone = [fields.pop()]
        count = len(fields)
        fits = 6 <= count <= 16 and not count % 2 if kind == "poly" else count == SHAPES.get(kind)
        if not fits or any(not re.fullmatch("[0-9]{1,3}", v) for v in fields):
            raise ValueError("use rect, circle, poly, line, arrow or text with whole numbers, then at most one tone word")
        nums = list(map(int, fields))
        x, y, *rest = nums
        if kind == "text" and not 0 < len(label) <= 24:
            raise ValueError("text takes a label, up to 24 characters")
        ends = nums if kind in ("line", "arrow", "poly") else [x, y]
        if (any(v > 100 for v in ends[::2]) or any(v > 60 for v in ends[1::2]) or
                kind == "rect" and (0 in rest or x + rest[0] > 100 or y + rest[1] > 60) or
                kind == "circle" and not 0 < rest[0] <= min(x, 100 - x, y, 60 - y) or
                kind in ("line", "arrow") and rest == [x, y] or
                kind == "poly" and len(set(zip(nums[::2], nums[1::2]))) < 3):
            raise ValueError("keep nonempty shapes inside 100 by 60")
        shapes.append([kind, *nums, label] if label else [kind, *nums, *tone])
    return shapes


def clean(choices, warnings=None) -> tuple[list[dict], list[str]]:
    """([{topic, question, found, options}], pictures)."""
    out, images = [], []
    for x in choices if isinstance(choices, list) else []:
        if not isinstance(x, dict):
            raise _err("Each choice is {topic, question, found, options}.")
        q = _line(x.get("question"), MAX_QUESTION, "A question")
        found = _line(x.get("found"), MAX_FOUND, "What you found")
        raw = x.get("options") if isinstance(x.get("options"), list) else []
        pairs = [(item, opt) for item in raw if (opt := _option(item))[0]]
        opts = [opt for _, opt in pairs]
        if not q or not 2 <= len(opts) <= 4 or len({o[0].lower() for o in opts}) < len(opts):
            raise _err(f"Each choice needs a question and 2-4 different options, your pick first (\"{q[:60]}\" has {len(opts)}).")
        if empty := next((o[0] for o in opts if o[0].lower().strip(" .!") in EMPTY), ""):
            raise _err(f"\"{empty}\" isn't an option the boss can steer with. Give 2-4 real ways to go on \"{q[:60]}\", or leave "
                       "it out and decide it yourself.")
        if bare := next((o[0] for o in opts if not o[1]), ""):
            raise _err(f"Say what \"{bare}\" leads to (leads_to): what the boss gets, and what it costs or gives up.")
        if len(found) < MIN_FOUND:
            raise _err(f"Say what the research found for \"{q[:60]}\" (found): one or two facts that separate the options.")
        topic = str(x.get("topic") or "").strip().lower()
        labels = [f"{c}{f' ({Path(i).name})' if i else ''}: {leads}" for c, leads, i in opts]
        images += [i for _, _, i in opts if i]
        out.append({"topic": topic if topic in TOPICS else "other", "question": q, "found": found, "options": labels,
                    "cards": [{"choice": c, "leads_to": leads, "image": i} for c, leads, i in opts]})
        cards = out[-1]["cards"]
        for n, ((item, _), card) in enumerate(zip(pairs, cards)):
            if not isinstance(item, dict) or "sketch" not in item or card["image"]:
                continue
            try:
                if topic == "money":
                    raise ValueError("skip sketches for prices")
                card["sketch"] = _sketch(item["sketch"])
            except ValueError as exc:
                if warnings is not None:
                    warnings.append(f"Skipped sketch {len(out)}{'ABCD'[n]}: {exc}.")
        if warnings is not None and any("sketch" in c for c in cards) and any(not c["image"] and "sketch" not in c for c in cards):
            warnings.append(f"Next time sketch each option in choice {len(out)} at the same scale.")
    if not 1 <= len(out) <= MAX_CHOICES:
        raise _err(f"You gave {len(out)} choices. Bring 1 to {MAX_CHOICES}: the ones that shape the product. Decide the rest yourself.")
    return out, images


def _evidence(org, based_on, by: str) -> list[str]:
    """The finished tasks and written files the options come from. Files are named on the card."""
    files, tasks = [], []
    base = Path(org.root).resolve()
    for x in [based_on] if isinstance(based_on, str) else based_on or []:
        x = str(x or "").strip()
        t = org.tasks.get(x)
        if t is not None:
            if t.status != "done" and not (t.research_only and parked.report(t)):
                raise _err(f"{t.id} isn't finished ({t.status}), so its findings can't be used yet.")
            tasks.append(t.id)
            continue
        p = (base / x).resolve() if x else base
        if not p.is_relative_to(base) or not p.is_file() or p.stat().st_size < MIN_FILE:
            raise _err(f"based_on: \"{x[:80]}\" is no finished task and no written file in the workspace.")
        files.append(p.relative_to(base).as_posix())
    if not files and not tasks:
        raise _err("Options come from research, not from a guess. Give based_on: the ids of the finished tasks, or the files, "
                   "where the facts are. Nothing yet? Hand out research_only tasks (or research_many) first, and check in "
                   "when they're back.")
    return files


def _names(options: list[str]) -> set:
    return {o.split(":")[0].strip().casefold() for o in options}


def _asked_before(org, item: dict, root):
    """What the boss already decided on this question for this request, or "". The same words with new options is a new choice."""
    key = re.findall(r"\w+", item["question"].casefold())
    for q in org.questions.values():
        if not q.checkin or q.checkin.get("directive", "") != (root.id if root is not None else ""):
            continue
        for n, said in (q.checkin.get("settled") or {}).items():
            it = q.checkin["items"][int(n) - 1]
            if re.findall(r"\w+", it["question"].casefold()) == key and 2 * len(_names(it["options"]) & _names(item["options"])) >= len(item["options"]):
                return said
    return ""


def ask(org, by: str, choices, news: str = "", based_on=None, meanwhile: str = "", directive_id: str = "", images=None, stands=None):
    """A check-in, as one card. Returns the question."""
    from .decisions import parse
    from . import kickoff
    if not on(org):
        raise _err("Check-ins are switched off here (limits.check_in_every). Use ask_boss.")
    a = org.live(by)
    mine = [d for d in org.directives.values() if d.to_id == by and d.status == "open"]
    did = str(directive_id or "").strip()
    d = next((x for x in mine if x.id == did or getattr(_root(org, x), "id", "") == did), None) if did else (
        next((x for x in mine if first_due(org, x)), None) or next((x for x in mine if due(org, _root(org, x))), None)
        or (max(mine, key=lambda x: x.ts) if mine else None))
    if did and d is None:
        raise _err(f"{did} isn't one of your open directives" + (f" ({', '.join(x.id for x in mine)})." if mine else "."))
    if d is None and a.parent_id:
        raise _err("Only the leader who holds the boss's request checks in with them. Bring these options to your own boss "
                   "(ask_boss): they put related choices together on one card.")
    kickoff.gate(org, by, d)
    root = _root(org, d)
    old = _question(org, root) if root is not None else next((q for q in org.open_questions_from(by) if q.checkin and not q.checkin.get("directive")), None)
    if root is not None and (q := _unread(org, root)) is not None and _reader(org, q) != by:
        raise _err(f"The boss answered {q.id} in their own words, and {org.name_of(_reader(org, q))} is working out what they decided. Wait for that.")
    if old is not None:
        raise _err(f"{org.name_of(old.from_id)}'s check-in {old.id} on this is still with the boss. Carry on with work that doesn't "
                   "depend on it" + (" (only research, until they choose)" if root is not None and first_due(org, root) else "") + "."
                   + (" If it's out of date, withdraw_question first and send one that covers all of it." if old.from_id == by else ""))
    warnings = []
    items, pictures = clean(choices, warnings)
    kept = {}
    if root is not None and (q := _unread(org, root)) is not None and (picked := q.checkin.get("picked")):
        # Other options after a mixed answer: only the leader can tell whether what they tapped still counts.
        if not isinstance(stands, list):
            raise _err("They also picked: " + "; ".join(f"{n}) {q.checkin['items'][int(n) - 1]['question']} {c}" for n, c in sorted(picked.items()))
                       + f". Their words: \"{q.checkin.get('words', '')[:300]}\". Give stands: the numbers of those picks that still count, "
                         "or [] if their words take them back.")
        kept = {int(n): c for n, c in picked.items() if str(n) in {str(x).strip() for x in stands}}
    for it in items:
        if said := _asked_before(org, it, root):
            raise _err(f"The boss already decided \"{it['question']}\": {said[:400]}\nBuild on that. If something changed, ask "
                       "about what changed.")
    files = _evidence(org, based_on, by)
    head = _line(news, MAX_NEWS, "The news") or "Here's what we found, and what we need from you"
    tail = [f"The research: {', '.join(files[:3])}"] if files else []
    if meanwhile := _line(meanwhile, MAX_LEADS, "What carries on meanwhile"):
        tail.insert(0, f"Meanwhile: {meanwhile}")
    body = [f"Your call, {len(items)} choice{'s' if len(items) > 1 else ''}: {head}", *tail,
            "Your own words, or a mix, work too. Short on time? Reply \"go with your picks\"."]
    for n, it in enumerate(items, 1):
        body += [f"{n}) {it['question']}" if len(items) > 1 else it["question"], f"What we found: {it['found']}"]
        body += [f"{'ABCD'[i]}) {o}{' (recommended)' if not i else ''}" for i, o in enumerate(it["options"])]
    text = "\n".join(body)
    got = parse(text)
    sizes = [len(x["options"]) for x in got["items"]] if len(items) > 1 else [len(got["options"])]
    if got["ambiguous"] or sizes != [len(x["options"]) for x in items]:
        raise _err("These don't read as one clear form. Write each part as a few plain words, with no lists, numbers or letters "
                   "in front of them.")
    q = org.ask(by, text, to_id="human", images=[*pictures, *(images or [])] or None,
                checkin={"directive": root.id if root else "", "items": items})
    for x in reading(org):                   # other options instead of what they turned down
        if x.checkin.get("directive") == q.checkin["directive"]:
            x.checkin.update(reading="", hold=False, replaced=True, settled={str(n): c for n, c in kept.items()})
            _remember(org, root, x, kept, "human")
    if root is not None:
        q.request_id = root.id
        free = [] if first_due(org, root) else root.checkin.pop("refused", [])      # first options: they wait for the answer
        root.checkin.update(qid=q.id, told=0)
        org.bus.emit("directive", root.to_dict())
        for i in free:
            if i != by:
                org.notify(i, {"kind": "checkin", "ref": root.id, "text": f"The check-in for {root.id} is with the boss, so you can hand out "
                               "work again. Hold what depends on these choices:\n" + "\n".join(f"- {it['question']}" for it in items)})
    org.audit(by, "check_in", q.id, {"directive": root.id if root else "", "items": items, "based_on": list(based_on or [])})
    org._dirty = True
    if warnings:
        q.checkin["sketch_notes"] = warnings
    return q


# ------------------------------------------------------------------ the boss's answer
def _picks(q, answer: str) -> tuple[dict[int, str], list[str]]:
    """({item number: the option picked}, the lines that aren't a plain pick)."""
    from . import decisions
    items, got, words = q.checkin["items"], {}, []
    for ln in filter(None, (x.strip() for x in answer.splitlines())):
        m = re.match(r"(\d?)\s?([A-Da-d])(?:[).: ]\s*(.*))?$" if len(items) == 1 else r"(\d)([A-D])( .*)$", ln)
        n, i = (int(m[1] or 1), "ABCD".index(m[2].upper())) if m else (0, 9)
        if not 1 <= n <= len(items) or i >= len(items[n - 1]["options"]):
            if not (len(items) > 1 and re.fullmatch(r"Not answered: [\d, ]+", ln)):
                words.append(ln)
            continue
        label, rest = items[n - 1]["options"][i], (m[3] or "").strip()
        plain = {label, decisions.plain_label(label)}
        if len(items) > 1:
            same = decisions.explain(q.text, f"{n}{'ABCD'[i]}").splitlines()[0] == ln
        else:
            same = not rest or rest.replace(" (recommended)", "") in plain
        if same and n not in got:
            got[n] = label
        else:
            words.append(ln)
    return got, words


def _remember(org, root, q, facts: dict[int, str], by: str) -> None:
    """What was decided becomes a Brain fact, which every agent reads. A newer decision on the same question replaces the older."""
    from . import brain
    several = root is not None and not root.checkin.get("first")
    about = f" (for \"{' '.join(root.text.split())[:50]}\")" if several else ""
    for i in q.checkin.pop("facts", []):        # an earlier reading of the same answer
        if any(c["id"] == i for c in org.brain):
            brain.delete(org, i, by="system")
    ids = []
    for n, said in facts.items():
        it = q.checkin["items"][n - 1] if n else {"question": "", "topic": "money"}
        head = f"The boss decided, on \"{it['question']}\"{about}: " if n else f"The boss also said{about}: "
        text = head + said
        try:
            for old in [c for c in org.brain if n and c.get("source") == SOURCE and c["text"].startswith(head)]:
                brain.delete(org, old["id"], by="system")
            ids.append(brain.add(org, text if len(text) <= brain.MAX_TEXT else text[:brain.MAX_TEXT - 1].rsplit(" ", 1)[0] + "…",
                      TOPICS[it["topic"]], source=SOURCE, by=by)["id"])
        except Exception as e:  # noqa: BLE001 - a full Brain never holds up the work
            errorlog.note("saving a check-in answer", e)
            break
    q.checkin["facts"] = ids


def _release(org, root) -> list:
    """The boss chose: the briefs of this request need no separate plan. Returns those that do (the boss asked for one)."""
    from . import plans
    still = []
    for d in [x for x in org.directives.values() if _root(org, x) is root and x.status == "open"]:
        if d.plan_state not in ("brief", "needed"):
            continue
        if root.plan_first or d.plan_first or plans.mode(org) == "always":
            still += [d] if d.plan_state == "needed" else []
            continue
        d.plan_state = ""
        org.bus.emit("directive", d.to_dict())
    return still


def _read_this(org, q) -> str:
    root = org.directives.get(q.checkin.get("directive") or "")
    picked = [f"- {q.checkin['items'][int(n) - 1]['question']} {c}" for n, c in sorted((q.checkin.get("picked") or {}).items())]
    return (f"The boss answered your check-in {q.id}{f' for {root.id}' if root else ''} in their own words"
            f"{' (they set the card aside)' if q.status == 'cancelled' else ''}:\n\"{q.checkin.get('words', '')}\"\n"
            + ("They also picked:\n" + "\n".join(picked) + "\n" if picked else "")
            + "The choices were:\n" + "\n".join(f"{n}) {it['question']} " + " / ".join(o.split(":")[0] for o in it["options"])
                                                 for n, it in enumerate(q.checkin["items"], 1))
            + f"\nTheir words win over any option, and a mix is an answer too. Do one of these now:\n- They decided something: "
              f"settle_check_in with question_id={q.id} and each thing they decided. The boss sees how you understood it.\n"
              "- They want other options, or asked something: "
              + (f"tell them now with explain_question (question_id={q.id}), in one to three plain sentences, what you take from it "
                 "and what you'll bring. Then " if q.status == "answered" else "")
              + "look into it and call check_in again with what answers them"
              + (" (stands: the picks that still count)" if picked else "") + ".\n"
              "- They said no, stop or wait: settle_check_in with hold=true. Start nothing on it; they'll come back to it."
            + ("\nOnly research goes out until this is settled." if root is not None and first_due(org, root) else ""))


def _decided(org, q, facts: dict[int, str], by: str, read: str = "") -> None:
    """The boss's choice is known. facts: {item number: what they chose}, 0 for anything else they said. read: who worked it
    out from their words ("" when it was a plain pick)."""
    items, root = q.checkin["items"], org.directives.get(q.checkin.get("directive") or "")
    opening = root is not None and first_due(org, root)
    again = bool(q.checkin.get("read_by"))        # putting a misreading right: the count to the next check-in goes on
    q.checkin.update(reading="", hold=False, at=time.time(), read_by=read, settled={str(n): said for n, said in facts.items() if n}, also=facts.get(0, ""))
    plan_too = []
    if root is not None:
        if not again:
            root.checkin.update(ts=time.time(), told=0, decided=int(root.checkin.get("decided") or 0) + 1)
        plan_too = _release(org, root) if root.status == "open" else []
        org.bus.emit("directive", root.to_dict())
    _remember(org, root, q, facts, by if read else "human")
    said = [f"- {items[n - 1]['question'] if n else 'Also:'} {t}" for n, t in sorted(facts.items(), key=lambda x: x[0] or 99)]
    rest = [f"- {it['question']} {it['options'][0]}" for n, it in enumerate(items, 1) if n not in facts]
    ref = f" for {root.id}" if root else ""
    asker = org.agents.get(q.from_id)
    a = asker if asker is not None and asker.alive else (_asker(org, root) if root is not None else None) or next(iter(org.top_leaders()), None)
    text = (f"The boss chose{ref}. This is settled, don't ask it again:\n" + "\n".join(said) if said else
            f"The boss set your check-in{ref} aside, so go with your own picks for now:")
    if rest:
        text += ("\nLeft open, so go with your own picks for now:\n" if said else "\n") + "\n".join(rest)
    text += ("\nWhat they chose is in the Brain, so new work follows it. Now change or cancel work that goes against it, and "
             + (f"call submit_plan for {', '.join(d.id for d in plan_too)} (the boss asked to see a plan too)." if plan_too else
                "hand out the next work."))
    if a is not None and a.id != read:
        org.notify(a.id, {"kind": "checkin", "ref": q.id, "text": text + org.reply_due(q, a)})
    # Everyone else it concerns. When it opens the business, they were waiting for it too.
    teams = {d.to_id for d in org.directives.values() if d.status == "open" and (opening or root is not None and _root(org, d) is root)}
    refused = root.checkin.pop("refused", []) if root is not None else []
    teams |= {*refused}
    teams |= {t.assigned_by for t in org.tasks.values() if t.open and root is not None and _root(org, org.directives.get(t.directive_id or "")) is root}
    for x in (org.agents.get(i) for i in teams):
        if x is not None and x.alive and x is not a and x.id != read and (said or opening):
            org.notify(x.id, {"kind": "checkin", "ref": q.id, "text":
                              f"The boss chose{ref} (settled, build on it):\n" + "\n".join(said or rest)
                              + ("\nThe direction is set, so your own work can go out now." if (opening or x.id in refused) and x.role_tag != "comms"
                                 else "")}, wake=(opening or x.id in refused) and x.role_tag != "comms")
    org._dirty = True


def on_answer(org, q, dismissed: bool = False, notes=()) -> bool:
    """The boss answered (or dismissed) a check-in. True when it was one, handled here."""
    from .decisions import ADDED
    if not q.checkin:
        return False
    mark = ADDED + ":"
    lines = [] if dismissed else (q.answer or "").splitlines()
    notes = [*(x.strip()[len(mark):].strip() for x in lines if x.strip().startswith(mark)), *notes]
    got, words = _picks(q, "\n".join(x for x in lines if not x.strip().startswith(mark)))
    if not words and not notes:
        _decided(org, q, got, "human")
        return True
    root = org.directives.get(q.checkin.get("directive") or "")
    asker = org.agents.get(q.from_id)
    a = asker if asker is not None and asker.alive else (_asker(org, root) if root is not None else None) or next(iter(org.top_leaders()), None)
    q.checkin.update(reading=a.id if a else "", words="\n".join([*words, *notes]), picked={str(n): c for n, c in got.items()})
    if root is not None:
        root.checkin.update(ts=time.time(), told=0)
    if a is not None:
        org.notify(a.id, {"kind": "checkin", "ref": q.id, "text": _read_this(org, q)})
    org._dirty = True
    return True


def _outdated(org, ids) -> list[dict]:
    """The facts a decision makes untrue that can go at once: what check-ins recorded or a leader suggested. What the
    boss typed, and anything pinned, only they remove."""
    from . import brain
    old = brain.to_replace(org, ids)
    for c in old:
        if c.get("source") != SOURCE and c.get("by") in ("human", "system"):
            raise _err(f"{c['id']} is in the boss's own words, so only they remove it. Leave it out of replaces.")
    return old


def settle(org, by: str, qid: str, decided, hold: bool = False, replaces=()) -> str:
    """The leader writes down what the boss's own words decided. hold: they said no or wait, so nothing is decided yet.
    replaces: ids of Brain facts the decision makes untrue."""
    mine, qid = can_settle(org, by), str(qid or "").strip()
    q = next((x for x in mine if x.id == qid), None) if qid else mine[0] if len(mine) == 1 else None
    if q is None:
        raise _err("Give question_id: " + ", ".join(x.id for x in mine) if mine else
                   "No check-in is waiting for you to write down what the boss decided.")
    if hold:
        if not q.checkin.get("reading"):
            raise _err("That one is decided already. To put it right, say what they decided.")
        q.checkin["hold"] = True
        org._dirty = True
        d = org.directives.get(q.checkin.get("directive") or "")
        org._feed("report", "On hold, as you said: nothing new starts on this until you tell us what you'd like."
                  + (f" It's about: {' '.join(d.text.split())[:120]}" if d else ""), from_id=by, directive_id=d.id if d else None)
        org.audit(by, "check_in_hold", q.id, {"words": q.checkin.get("words", "")[:1000]})
        return ""
    if not isinstance(decided, list) or not decided:
        raise _err("Say what they decided. If they decided nothing, don't call this: bring other options, or wait.")
    before = q.checkin.get("settled") if q.checkin.get("read_by") else q.checkin.get("picked")     # a correction keeps the rest
    facts: dict[int, str] = {int(n): c for n, c in (before or {}).items()}
    if q.checkin.get("also") and not any(isinstance(x, dict) and str(x.get("choice") or 0) == "0" for x in decided):
        facts[0] = q.checkin["also"]
    for x in decided:
        if not isinstance(x, dict):
            raise _err("Each thing decided is {choice, decided}.")
        try:
            n = int(x.get("choice") or 0)
        except (TypeError, ValueError, OverflowError):
            n = -1
        said = _line(x.get("decided"), 240, "What they decided")
        if not said or not 0 <= n <= len(q.checkin["items"]):
            raise _err(f"choice is the number of the question (1 to {len(q.checkin['items'])}), or 0 for anything else they said.")
        if said.casefold().strip(" .!") in UNDECIDED:
            raise _err(f"\"{said}\" isn't a decision. If they said no or wait, use hold=true. If they want other options, check_in again.")
        facts[n] = f"{facts[n]}; {said}" if n == 0 and 0 in facts else said
    old = _outdated(org, replaces)         # all checked before anything changes
    from . import brain
    for c in old:                          # first, so a full Brain has room for what was decided
        brain.delete(org, c["id"], by=by)
    _decided(org, q, facts, by, read=by)
    said = "\n".join(f"- {q.checkin['items'][n - 1]['question'] if n else 'Also:'} {t}" for n, t in sorted(facts.items(), key=lambda x: x[0] or 99))
    dropped = "".join(f"\n- {c['text']}" for c in old)
    org._feed("report", f"This is how we understood your answer. If it's not what you meant, tell us:\n{said}"
              + (f"\nRemoved from the Brain, as this makes them untrue:{dropped}" if old else ""), from_id=by,
              directive_id=q.checkin.get("directive") or None)
    org.audit(by, "check_in_settled", q.id, {"words": q.checkin.get("words", "")[:1000], "decided": {str(n): t for n, t in facts.items()},
                                             **({"replaced": [c["id"] for c in old]} if old else {})})
    return said
