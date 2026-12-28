"""Roadmap approval: when the team writes a business roadmap, or changes one in substance, the boss approves it first.

The rule: no new building work goes out while a roadmap waits for the boss's Go; research and drafting can. Work that
was already under way carries on.

- A roadmap is a text file at most two folders deep whose name ends in "roadmap" or "business plan" (versions, dates
  and "draft" in the name don't count), or any file a leader marked with send_roadmap. A plan for one task isn't one.
- Found by reading the files, never by watching a tool, because Claude Code, Codex, OpenClaw and Hermes write files
  themselves: when a task finishes, before an agent hands out work, and every SCAN_S (tick).
- Whose it is (_wrote, _owner): the directive of the task that wrote it, only sure when nothing else was running. Otherwise
  it holds by time: every request the boss made before it was found.
- The leader who owns the work describes it with send_roadmap. If their turn ends without that, or SEND_AFTER_S goes by,
  Workforce sends the card with a summary taken from the file. While the directive's plan still waits for the boss,
  the roadmap goes on the plan's own card (for_plan) and one Go covers both.
- What counts as a change (changed): the words, compared with the version the boss approved, never with a later one, so
  small edits can't add up. Dates, times, ticks, status words, small spelling fixes, a "done" note with its date
  and link at the end of a line, a dated line of status words, anything under a Progress, Status, Changelog or Sources
  heading, and a "Where we are" section of status words only don't. Neither does a new line that says, word for word, a
  sentence the boss has said since they approved it (_said).
  After "Change it", any difference is the new version.
- Approved under another name in the same folder (a draft) and then copied into the main file: that approval counts for the
  main file too (_catch_up).
- A file is the same roadmap when the approved one moved, or it's a newer version in the same folder (_start). A rewrite of
  one that waits replaces it, and so does another file for the same directive once the boss says Go to it (_go).
- Held: new work from agents for the same boss directive, or that names the file, unless it's research_only. For a roadmap
  that has no approved version that includes work already queued but never started. A routine waits when it names it. The
  boss's own assignments, also handed down by a leader, and their other directives go through.
- While a change to an approved roadmap waits, work the boss already approved goes on: the assignment quotes its line, from
  a section that's the same in the approved version and the one on the card (_agreed).
- A) Go approves the version on the card. B) sends the note back; the new version goes to the boss by itself. C) stops the
  work (a first roadmap: queued tasks that name the file, and its directive when it's surely its own; after that nothing
  that names the file goes out), or puts the approved version back in the file with its ticks and progress (a change).
- A card that was withdrawn, expired or lost with its author is sent again; a dismissed one comes back after an hour.
  Deleting or emptying a roadmap nobody approved ends the wait. The boss's own edits to an approved roadmap are approved.
- limits.roadmap_approval: false turns all of it off. When it's first on, the roadmaps a business has are taken as
  approved; the boss can still ask for the card of one (review: the Files tab's "Ask me to approve").

State: org.roadmaps, saved with the business, plus copies of the approved and the sent version in .workforce/roadmaps/.
"""
from __future__ import annotations

import difflib
import hashlib
import os
import re
import time
from collections import Counter
from pathlib import Path

from .guardrails import SKIP_DIRS
from .secrets import redact

SCAN_S = 30
SEND_AFTER_S = 600        # the leader hasn't described it by then: the card goes out without them
REASK_S = 3600            # after the boss dismissed the card
NUDGE_S, NUDGES = 1800, 3  # the boss asked for changes and nobody is making them
MAX_LINES = 6000          # both versions together; longer ones count as changed when any word differs
MAX_LINE = 170
MAX_ROWS, MAX_CARD_CHARS = 40, 48000     # budget whole rows, never fragments
MIN_TEXT = 40             # characters; less is an empty start
# A file's time comes from a clock that moves in steps (16 ms on Windows, up to 10 ms behind time.time() on Linux), so it and
# a task's or a card's time this close together happened at once: neither one is known to be first.
TICK = 0.02
EXTS = {".md", ".markdown", ".txt", ".rst", ".html", ".htm"}
DIRS_OFF = SKIP_DIRS | {"archive", "archived", "old", "backup", "backups", "templates", "examples", "vendor",
                        "third_party", "addons", "site-packages"}
WAITING = ("new", "pending", "changes")
_QUOTED = r"(?im)^\W*approved roadmap:(.+)$"
STILL = ("Work the boss approved before, from a section this change doesn't touch, can go out now: put a line in its instructions that says "
         "'Approved roadmap: ' and then quotes the roadmap's line for it, word for word, and don't mention what the change adds.")


def _err(msg: str) -> Exception:
    from .org import OrgError
    return OrgError(msg)


def on(org) -> bool:
    return bool(org.cfg["limits"].get("roadmap_approval", True) and org.roadmaps.get("on"))


def _files(org) -> dict[str, dict]:
    return org.roadmaps.setdefault("files", {})


def load(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    files = {str(k): dict(v) for k, v in (raw.get("files") or {}).items() if isinstance(v, dict) and v.get("state")}
    return {"on": bool(raw.get("on")), "files": files, "marked": [str(x) for x in raw.get("marked") or []]}


def begin(org) -> None:
    """The business starts. The first time with this on, the roadmaps it already has are taken as they are."""
    if not org.cfg["limits"].get("roadmap_approval", True):
        org.roadmaps = {}
        for q in [q for q in org.questions.values() if q.roadmap_for and q.status == "open"]:
            org.withdraw_question(q.id, by="system", reason="roadmap approval was switched off")
    elif not org.roadmaps.get("on"):
        org.roadmaps = {"on": True, "files": {}, "marked": []}
        for rel, p in _find(org):
            if _read(p):
                _approve(org, rel, _new(org, rel), _bytes(p))
    for rel, rec in _files(org).items() if on(org) else ():     # cards from before they showed the changes one by one
        q = org.questions.get(rec.get("qid") or "")
        if rec["state"] == "pending" and rec["ok"] and q and q.status == "open" and q.roadmap_for == rel and not q.roadmap_changes:
            q.roadmap_changes = [_diff(org, rel, rec, _kept(org, rel, "sent"))]


# ------------------------------------------------------------------ which files
_NAME_DROP = {"v", "q", "version", "draft", "final", "new", "updated", "revised", "rev", "copy", "current", "latest"}


def _name_key(rel: str) -> str:
    """The name without its version, date and draft words: "Roadmap_v2 (draft).md" -> "roadmap"."""
    words = re.findall(r"[a-z]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", Path(rel).stem).lower())
    return " ".join(w for w in words if w not in _NAME_DROP).replace("road map", "roadmap")


def _same_name(a: str, b: str) -> bool:
    """Versions of one file: the same folder, and names that differ only in a version, a date or a word like draft. Any
    other number counts: game1_roadmap isn't game2_roadmap, and another quarter or year is another roadmap."""
    def key(rel: str) -> list[str]:
        name = re.sub(r"[^a-z0-9]+", " ", Path(rel).stem.lower())
        name = re.sub(r"\b20\d\d \d\d(?: \d\d)?\b|\bv(?:ersion)? ?\d+(?: \d+)?\b", " ", name)
        return re.sub(r"(?: \d{1,2})+$", "", " ".join(w for w in name.split() if w not in _NAME_DROP)).split()
    return Path(a).parent == Path(b).parent and key(a) == key(b)


def is_roadmap(org, rel: str) -> bool:
    if rel in (org.roadmaps.get("marked") or []):
        return True
    return (Path(rel).suffix.lower() in EXTS and rel.count("/") <= 2
            and _name_key(rel).endswith(("roadmap", "business plan"))
            and not any(x.lower() in DIRS_OFF or x.startswith(".") for x in Path(rel).parts[:-1]))


def _find(org) -> list[tuple[str, Path]]:
    base, out = str(Path(org.root).resolve()), {}
    for d, dirs, names in os.walk(base):
        here = d[len(base):].replace(os.sep, "/").strip("/")
        dirs[:] = [] if here.count("/") >= 1 else [n for n in dirs if n.lower() not in DIRS_OFF and not n.startswith(".")]
        for n in names:
            if os.path.splitext(n)[1].lower() not in EXTS:      # the plain name first: there can be thousands
                continue
            rel = f"{here}/{n}" if here else n
            if is_roadmap(org, rel) and not os.path.islink(os.path.join(d, n)):
                out[rel] = Path(d) / n
    for rel in [r for r in out if _main(Path(base), r) != r]:
        out.pop(rel)
    for rel in org.roadmaps.get("marked") or []:
        if os.path.isfile(os.path.join(base, rel)):
            out[rel] = Path(base) / rel
    return sorted(out.items())


def _main(base: Path, rel: str) -> str:
    """An .html next to a written .md (or .txt) of the same name is its export: the .md is the roadmap."""
    if Path(rel).suffix.lower() in (".html", ".htm"):
        for ext in (".md", ".markdown", ".txt", ".rst"):
            p = (base / rel).with_suffix(ext)
            if p.is_file() and p.stat().st_size >= MIN_TEXT:
                return p.relative_to(base).as_posix()
    return rel


def _bytes(p: Path) -> bytes | None:
    """None: it can't be read right now."""
    try:
        return p.read_bytes()
    except OSError:
        return None


def _text(raw: bytes | None) -> str:
    raw = raw or b""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def _read(p: Path) -> str:
    """The text, or "" for a file that's gone, or hardly begun."""
    text = _text(_bytes(p))
    return text if len(text.strip()) >= MIN_TEXT else ""


def _copy(org, rel: str, kind: str) -> Path:
    return Path(org.meta) / "roadmaps" / f"{hashlib.sha1(rel.encode()).hexdigest()[:16]}.{kind}.txt"


def _keep(org, rel: str, kind: str, raw: bytes) -> None:
    """kind: ok (what the boss approved, to compare with) | good (the newest version that still says that, to put back)
    | sent (what's on the card, or was turned down) | refused. The file's own bytes, whole."""
    p = _copy(org, rel, kind)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, p)


def _kept(org, rel: str, kind: str) -> str:
    return _text(_bytes(_copy(org, rel, kind)))


# ------------------------------------------------------------------ what counts as a change
_MONTHS = (r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|june?|july?|aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?"
           r"|nov(?:ember)?|dec(?:ember)?")
_MONTH, _YEAR = rf"(?:{_MONTHS}|may)\b\.?", r"(?:19|20)\d\d\b"
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_D31 = r"(?:3[01]|[12]\d|0?[1-9])"
_TIME = r"(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?"
_ZONE = r"(?:\s*[ap]\.?m\b\.?)?(?:z\b|\s*(?:utc|gmt)\b|[+-]\d\d:?\d\d\b)?"
_DATE = re.compile(rf"(?:\b\d{{4}}-\d{{1,2}}-\d{{1,2}}(?=\b|t)|\b{_D31}/{_D31}/(?:(?:19|20)\d\d|2\d)\b"       # not "packs of 10/20/50"
                   rf"|\b{_MONTH}\s+(?:{_DAY}\b,?\s+{_YEAR}|{_YEAR})"
                   rf"|(?<!\bin )\b{_MONTH}\s+{_DAY}\b(?![.,]\d|\s*(?:%|k\b))"
                   rf"|\b{_MONTH}\s+{_DAY}\b(?![.,]\d)(?=\s*(?:$|[^\w\s%]|(?:at|on|and|to)\b|t\d))"       # not "in March 20 copies"
                   rf"|\b{_DAY}\s+(?:(?:{_MONTHS})\b\.?|may\b(?=\s*(?:{_YEAR}|[,.;:)]|$)))(?:,?\s+{_YEAR})?)"     # not "Phase 1 may"
                   rf"(?:(?:t|,?\s+(?:at\s+)?)(?:{_TIME}|\d{{1,2}}(?=\s*[ap]m)){_ZONE})?", re.I)      # a time only after a date
_STATUS = re.compile(r"\b\d{1,3}\s*%\s*(?:done|completed?|finished)\b|\b(?:not started|in progress|to ?do)\b", re.I)
_STATUS_LINE = re.compile(r"^\W*(?:last )?(?:updated|status|progress)\W*:", re.I)
_ON_TRACK = set("planned in progress waiting on track for review blocked testing tested ready started next active last status "
                "pending upcoming queued".split())
# Words that never change what gets built: ticks and status, and small joining words.
IGNORE = {"done", "complete", "completed", "finished", "started", "ongoing", "underway", "confirmed", "verified",
          "updated", "approved", "a", "an", "the", "of", "to", "and", "is", "are", "that", "this", "x"}
# A heading made of nothing but these, and at least one of the first, starts a log. Numbers and dates in it don't matter.
_LOG = set("progress status changelog history update updates source sources reference references".split())
_LOG_TOO = set("log note notes report so far current overall weekly project last updated as of to date tracker week".split())
# A heading that may sum up where things are. It can just as well hold plans, so it's skipped only when every line is status.
_SUM = re.compile(r"(?i)^(#+).*\b(?:where (?:we are|things are|things stand|it stands|we stand)|done so far|current state)\b")
_STATUS_WORDS = _ON_TRACK | set("built passed shipped delivered not yet nothing today update result results see".split())
# A progress note written onto a line: "(done 3 June, see notes/x.md)", "- passed". Only the word, a date and links: with
# anything more, it's read like any other words.
_MARK = r"(?:done|completed|finished|shipped|delivered|passed)\b"
_LINK = (r"(?:\[(?:see|the|test|build|report|notes?|results?|proof|evidence|log|screenshot| )*\]\([^()\s]+\)"
         r"|https?://[^\s()]+|[\w./\\-]+\.(?:md|txt|html?|pdf|png|jpe?g|csv|json|log)\b)")
_SEE = r"(?:see|report|results?|proof|evidence)\b"
_WHEN = rf"(?:[\s,;:]*(?:on\s+)?(?:{_DATE.pattern}))?"
_LINKS = rf"(?:[\s,;:]*(?:{_SEE}[\s:]*)?{_LINK})"
_NOTE = re.compile(rf"\s*\(\s*(?:\u2705\s*)?(?:{_MARK}{_WHEN}{_LINKS}*|(?:{_SEE}[\s:]*)?{_LINK})\s*\)"
                   rf"|\s+(?:-|\u2013|\u2014|\u2192|\u2705|\u2714\ufe0f?|\u2713)\s*(?:\u2705\s*)?{_MARK}{_WHEN}{_LINKS}*"
                   rf"[\s.]*$", re.I)
_DATED = re.compile(r"^\W*(?:not )?(?:done|completed|shipped|status|progress|results?|update)\b[^:\n]{0,40}:", re.I)
_QUESTION = re.compile(r"(?i)\?\W*$|^\W*(?:should|shall|could|can|would|will|may|might|does|is|are|what|why|how|when|which)\b")
_TICK = re.compile(r"[\u2713\u2714\u2705\u2611]|^\s*(?:\[x\]|x)\s*$", re.I)
_SAYS_DONE = re.compile(r"\b(?:done|completed?|finished)\b", re.I)     # a tick in words
_WORD = re.compile(r"\d+(?:[.,]\d+)*%?|[$€£¥]|[|\u2713\u2714]|[<>≤≥]=?(?=\s*[$€£¥]?\d)|[^\W\d_]+(?:'[^\W\d_]+)?(?:\+\+|#|\+(?![^\W_]))?")


def _plain(text: str) -> str:
    """HTML as plain text, with what's struck out or commented out said as ~~text~~."""
    text = re.sub(r"(?is)<!--(.*?)-->|<(?:del|s|strike)\b[^>]*>(.*?)</(?:del|s|strike)>",
                  lambda m: "\n".join(f"~~{x.strip()}~~" for x in (m[1] or m[2] or "").splitlines() if x.strip()), text)
    if re.search(r"<(?:html|body|p|h\d|li)\b", text, re.I):
        text = re.sub(r"(?is)<(script|style)\b.*?</\1>|<[^>]+>", "\n", text)
    return text


def _log_head(ln: str) -> int:
    """How deep a heading this is when it only starts a log (## 5. Progress), else 0."""
    m = re.match(r"#+", ln)
    words = {w for w in _WORD.findall(re.sub(r"change log", "changelog", ln.lower())) if not w.isdigit()} - {"and"}
    return len(m[0]) if m and words & _LOG and words <= _LOG | _LOG_TOO else 0


def _on_track(cell: str) -> bool:
    words = _WORD.findall(_STATUS.sub(" ", cell).lower())
    return all(w in _ON_TRACK or w in IGNORE for w in words)


def _pure(ln: str) -> bool:
    """Nothing but status words, dates and links."""
    ln = _STATUS.sub(" ", _DATE.sub(" ", re.sub(_LINK, " ", ln)).lower())
    return all(w in _STATUS_WORDS or w in IGNORE for w in _WORD.findall(ln))


def _unnoted(ln: str) -> str:
    """The line without the progress written onto it. "" when all of it is a dated progress note."""
    ln = _NOTE.sub("", ln)
    return "" if _DATED.match(ln) and _DATE.search(ln) and _pure(ln) else ln


def _unsummed(lines: list[str]) -> list[str]:
    """Without the "Where we are" sections that only hold status."""
    out, i = [], 0
    while i < len(lines):
        head, j = _SUM.match(lines[i]), i + 1
        if head:
            while j < len(lines) and not ((m := re.match(r"#+", lines[j])) and len(m[0]) <= len(head[1])):
                j += 1
        if not head or not all(_pure(_unnoted(x)) for x in lines[i + 1:j]):
            out += lines[i:j]
        i = j
    return out


def _lines(text: str) -> list[list[str]]:
    """The words that matter, line by line."""
    text = re.sub(r"~~(?=\S)(.+?)~~", r" struckout \1 ", _plain(text))
    text = re.sub("[\u2717\u2718\u274c\u2716\u2612\U0001f6ab]", " crossedout ", text)
    out, skip, count = [], 0, {}      # count: the last number at each indent of a numbered list
    for ln in _unsummed(text.splitlines()):
        ln, head = _DATE.sub(" ", _unnoted(ln).replace("[-]", " struckout ")), re.match(r"#+", ln)
        if skip and head and len(head[0]) <= skip:
            skip = 0
        skip = skip or _log_head(ln)
        if skip:
            continue
        num, back = re.match(r"(\s*)(\d+)[.)]\s", ln), False
        if num:
            at, n = len(num[1]), int(num[2])
            back = n < count.get(at, 0)       # numbered against the order they're written in
            count = {**{k: v for k, v in count.items() if k < at}, at: n}
        elif re.match(r"(?![-*+]\s)\S", ln):
            count = {}
        if ln.lstrip().startswith("|"):      # a table: which column a word or tick is in counts, how far it is doesn't
            cells = [c if not _on_track(c) else "\u2713" if _TICK.search(c) else "\u2714" if _SAYS_DONE.search(c) else ""
                     for c in ln.strip().strip("|").split("|")]
            ln = " | ".join(cells)
        ln = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+(?:\[[ xX]\]\s*)?", "", ln)
        words = [w for w in _WORD.findall(_STATUS.sub(" ", ln).lower().replace("\u2019", "'")) if w not in IGNORE]
        if ln.count("|") and set(words) <= {"|"}:
            continue
        while words[-1:] == ["|"]:
            words.pop()
        words += ["outoforder"] * back
        if words and not (_STATUS_LINE.match(ln) and set(words) <= _ON_TRACK):
            out.append(words)
    return out


def _typo(a: str, b: str) -> bool:
    """One slip of the keyboard inside a word: two letters swapped, the wrong vowel, a vowel missing, a letter doubled or
    undoubled, or a plural. A missing consonant often makes another word (county, country), so that counts."""
    a, b = sorted((a, b), key=len)
    if len(a) < 6 or not (a + b).isalpha() or a[0] != b[0] or len(b) - len(a) > 1:
        return False
    if len(b) > len(a):
        return b == a + "s" or any(b == a[:i + 1] + a[i:] for i in range(len(a))) or \
            a not in b and any(b[i] in "aeiouy" and b[:i] + b[i + 1:] == a for i in range(len(b)))
    off = [i for i in range(len(a)) if a[i] != b[i]]
    if len(off) == 1:
        return {a[off[0]], b[off[0]]} <= set("aeiouy") and not {a[:5], b[:5]} == {"macro", "micro"}
    return len(off) == 2 and off[1] - off[0] == 1 and a[off[0]] == b[off[1]] and a[off[1]] == b[off[0]]


def _ticked(old: list[str], new: list[str]) -> bool:
    """The same table row, but for progress: a tick or "done" in a cell that was empty, one written as the other, or a
    "done" that's gone again. A tick that's gone or moved counts."""
    if "|" not in old + new:
        return False
    x, y = ([c.split() for c in " ".join(row).split("|")] for row in (old, new))
    wide = max(len(x), len(y))
    x, y = (r + [[]] * (wide - len(r)) for r in (x, y))
    tick, done = ["\u2713"], ["\u2714"]
    return all(c == d or not c and d in (tick, done) or c == done and d in (tick, []) or c == tick and d == done
               for c, d in zip(x, y))


def changed(old: str, new: str, said: list[list[str]] = ()) -> bool:
    """Is the new text a change in substance? When unsure, it is. said: what the boss has said, which may be added."""
    a, b = _lines(old), _lines(new)
    if a == b:
        return False
    if len(a) + len(b) > MAX_LINES:     # too long to compare closely
        return True
    ka, kb = [" ".join(x) for x in a], [" ".join(x) for x in b]
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ka, kb, autojunk=False).get_opcodes():
        wa, wb = [w for x in a[i1:i2] for w in x], [w for x in b[j1:j2] for w in x]
        if op == "insert" and all(x in said for x in b[j1:j2]):
            continue
        if op == "replace" and i2 - i1 == j2 - j1 and all(map(_ticked, a[i1:i2], b[j1:j2])):
            continue
        if op != "equal" and (len(wa) != len(wb) or not all(x == y or _typo(x, y) for x, y in zip(wa, wb))):
            return True
    return False


def _same(a: str, b: str) -> bool:
    return a.split() == b.split()


def _alike(a: str, b: str) -> bool:
    """Mostly the same text."""
    x, y = (Counter(w for ln in _lines(t) for w in ln) for t in (a, b))
    del x["|"], y["|"], x["\u2714"], y["\u2714"]
    return 2 * sum((x & y).values()) >= 0.6 * (sum(x.values()) + sum(y.values()))


_GENERIC = {"roadmap", "business", "plan", "milestone", "phase", "step", "stage", "first", "next", "then", "in", "for", "on",
            "with", "at", "by", "our", "we", "|", "\u2713", "\u2714"}
_NOT = {"not", "no", "never", "without", "don't", "skip", "except", "only", "struckout", "crossedout"}


def _covered(org, d, text: str) -> bool:
    """Does the plan the boss already approved for this directive say the same? Every line has to be in one of its steps
    (or its cost), to the word. Not its risks or the boss's own text: what's ruled out is named there too."""
    root = _root(org, d)
    plan = next((x for x in org.directives.values() if root is not None and x.plan_state == "approved"
                 and (x.plan or {}).get("steps") and _root(org, x) is root), None)
    if plan is None:
        return False
    known = [set(ln) for ln in _lines("\n".join([*plan.plan["steps"], plan.plan.get("cost_estimate") or ""]))]
    lines = [set(ln) - _GENERIC for ln in _lines(re.sub(r"(?i)\b(?:phase|milestone|step|stage)\s+\d+\b", " ", text))]
    return any(lines) and all(any(ln <= k and not (k - ln) & _NOT for k in known) for ln in lines if ln)


# ------------------------------------------------------------------ state
def _root(org, d):
    """The boss directive a directive comes from (itself, when it's the boss's own)."""
    for _ in range(5):
        up = org.directives.get(getattr(d, "origin_id", "") or "") if d is not None else None
        if up is None:
            break
        d = up
    return d


def _new(org, rel: str) -> dict:
    """ok: the boss has approved a version of it. settled: it's finished, not half written. sure: its directive is known,
    not guessed (_tie). back: the boss asked for this version, so it goes to them whatever changed. review: the boss asked
    for the card of a roadmap that was approved. wrote: the file's time at its last real change; left: at the first one that
    wasn't approved. was: the directive it had when it was approved."""
    rec = {"state": "new", "ok": False, "since": time.time(), "directive": "", "by": "", "qid": "", "settled": False, "words": {}}
    _files(org)[rel] = rec
    return rec


def _link(org, rec: dict):
    """Its directive, while that's open. None: not known, and it holds by time instead."""
    d = org.directives.get(rec.get("directive") or "")
    return d if d is not None and "open" in (d.status, _root(org, d).status) else None


def state(org, rec: dict) -> str:
    """approved | new (the boss has no card yet) | pending | changes | stopped | replaced (by a newer file: by_file) |
    restoring (the approved version still has to go back in the file). A card that's gone is new again."""
    if rec["state"] == "pending":
        q = org.questions.get(rec.get("qid") or "")
        if not q or q.status != "open":
            return "new"
    return rec["state"]


def waiting(org) -> list[tuple[str, dict]]:
    return [(rel, r) for rel, r in _files(org).items() if state(org, r) in WAITING] if on(org) else []


def leader_of(org, rec: dict):
    """Who answers for it: the owner of its directive, else who was in charge of the task, else the top leader."""
    d = _link(org, rec)
    for aid in (d.to_id if d is not None and d.status == "open" else "", rec.get("by") or ""):
        a = org.agents.get(aid)
        if a is not None and a.alive and a.kind == "leader" and a.role_tag != "comms":
            return a
    tops = [a for a in org.top_leaders() if a.alive and a.role_tag != "comms"]
    return min(tops, key=lambda a: a.hired_ts) if tops else org.comms_agent()


def _on_plan(org, rec: dict) -> bool:
    """Its directive's plan waits for the boss too: they go together, on the plan's card."""
    from . import plans
    root = _root(org, _link(org, rec))
    return root is not None and any(plans.waiting(org, x) and _root(org, x) is root for x in org.directives.values())


def _approve(org, rel: str, rec: dict, raw: bytes) -> None:
    _keep(org, rel, "ok", raw)
    _keep(org, rel, "good", raw)
    rec.update(state="approved", ok=True, words={}, note="", after=0, back=False, review=False)
    org._dirty = True
    _release(org)


def _release(org) -> None:
    """Something stopped waiting: whoever has held work in their queue looks again."""
    for a in org.agents.values():
        rt = org.runtimes.get(a.id)
        if rt and a.kind == "worker" and a.queue:
            rt.wake()


def _drop_card(org, rec: dict, why: str) -> None:
    q = org.questions.get(rec.get("qid") or "")
    if q and q.status == "open" and q.roadmap_for:       # never the plan's own card
        org.withdraw_question(q.id, by="system", reason=why)


def _said(org, rel: str) -> list[list[str]]:
    """What the boss has said since they approved this file, sentence by sentence: their answers and requests. Never a
    question, and nothing too short to mean much by itself."""
    try:
        since = _copy(org, rel, "ok").stat().st_mtime - TICK
    except OSError:
        return []
    texts = [f"{q.answer}\n{q.owner_note}" for q in org.questions.values()
             if q.answered_by == "human" and (q.closed_ts or 0) >= since]
    texts += [d.text for d in org.directives.values() if d.from_id == "human" and d.ts >= since]
    said = [x for t in texts for x in re.split(r"(?<=[.!?;])\s+|\n", t) if not _QUESTION.search(x.strip())]
    return [ln for x in said for ln in _lines(x) if len(ln) >= 3]


# ------------------------------------------------------------------ whose work it is
def _names(org, text: str, rel: str, word: bool = False) -> bool:
    """Does this text name the file? word: saying "the roadmap" is enough."""
    text = text.lower().replace("\\", "/").replace(Path(org.root).as_posix().lower() + "/", "")
    path, name = rel.lower(), Path(rel).name.lower()
    stem = re.escape(path.rsplit(".", 1)[0])
    if "/" in path and re.search(rf"(?<![\w-]){stem}(?:{re.escape(Path(path).suffix)})?(?![\w-])", text):
        return True
    text = re.sub(r"(?<![\w.])\./", "", text)
    if re.search(rf"/{re.escape(name)}", text):      # a file of that name in another folder
        return False
    key = next((k for k in ("roadmap", "business plan") if _name_key(rel).endswith(k)), _name_key(rel))
    return bool(re.search(rf"(?<![\w-]){re.escape(name)}(?!\w)", text) or word and key
                and re.search(rf"\b{re.escape(key)}s?\b", re.sub(r"road[ -]map", "roadmap", text)))


def _says(t) -> str:
    return f"{t.title}\n{t.instructions}"


def _began(t) -> float:
    return t.first_started_ts or (t.created_ts if t.status == "in_progress" or not t.open else 0)


def _running(org, at: float, root, but=None) -> list:
    """The tasks that were under way at that moment for anything other than this boss directive."""
    return [x for x in org.tasks.values() if x is not but and _began(x) and _began(x) <= at + TICK and (x.open or x.updated_ts >= at)
            and _root(org, org.directives.get(x.directive_id or "")) is not root]


def _wrote(org, t, rel: str, at: float) -> str:
    """Did this finishing task write the file? "sure": it was written during the task, with no work for anything else
    running then. "maybe": something else was, but only this task is about the roadmap. "" when that can't be told."""
    if not _began(t) - TICK <= at <= time.time() + 0.5:
        return ""
    others = _running(org, at, _root(org, org.directives.get(t.directive_id or "")), t)
    if not others:
        return "sure"
    about = [x for x in (t, *others) if _names(org, _says(x), rel, word=True)]
    return "maybe" if about == [t] else ""


def _tie(org, rec: dict, t, how: str) -> None:
    """The roadmap is this task's. Its directive is only sure when no other one had it before."""
    rec["settled"] = True
    if how == "sure":
        rec["writer"] = t.id
    d = org.directives.get(t.directive_id or "")
    had = [_root(org, x) for x in (_link(org, rec), org.directives.get(rec.get("was") or "")) if x is not None and x.status == "open"]
    same = all(x is _root(org, d) for x in had)
    if how == "maybe" and rec.get("sure") and same:
        return
    rec["sure"] = how == "sure" and d is not None and same
    if d is not None:
        rec.update(directive=d.id, by=t.assigned_by or "", tied=True, task=rec.get("task") or t.id)


def _owner(org, rec: dict):
    """The boss directive it surely belongs to: the one it's tied to while that's open, or the only one open that's old
    enough, if nothing else was being worked on when it was written. Else None."""
    if rec.get("sure"):
        return _root(org, _link(org, rec))
    old = [x for x in org.directives.values() if x.status == "open" and _root(org, x) is x and x.ts <= rec.get("left", rec["since"]) + TICK]
    return old[0] if len(old) == 1 and not _running(org, rec.get("wrote") or rec["since"], old[0]) else None


def _likely(org, rec: dict):
    """_owner, or else the directive of the task that wrote it. Enough to settle queued work, not to close anything."""
    return _owner(org, rec) or (_root(org, _link(org, rec)) if rec.get("tied") else None)


def _guess_directive(org, rec: dict, by: str) -> None:
    """A roadmap nobody linked to a directive: its leader's one open directive. Good enough to hold work for it and to go
    with its plan; C) Stop never closes it."""
    mine = [d for d in org.directives.values() if d.to_id == by and d.status == "open"]
    if _link(org, rec) is None and len(mine) == 1:
        rec.update(directive=mine[0].id, sure=False, tied=False)


# ------------------------------------------------------------------ finding changes
def scan(org, task=None) -> list[str]:
    """Look at every roadmap. task: it just finished; a roadmap it wrote is ready to be sent. Returns those."""
    if not on(org):
        return []
    files, seen, found, fresh = _files(org), org.__dict__.setdefault("_roadmap_seen", {}), {}, []
    for rel, p in _find(org):
        try:
            st = p.stat()
        except OSError:
            found[rel] = 0.0      # can't be read right now: next time
            continue
        mark = (st.st_mtime_ns, st.st_size)
        raw = None if seen.get(rel) == mark else _bytes(p)
        if raw is not None and len(_text(raw).strip()) < MIN_TEXT:
            continue              # emptied, or a stub: as good as deleted
        found[rel] = st.st_mtime
        if raw is not None:
            fresh.append((st.st_mtime, rel, raw, mark))
    for rel in [r for r in files if r not in found]:
        seen.pop(rel, None)
        _gone(org, rel, files[rel])
    for at, rel, raw, mark in sorted(fresh, key=lambda x: x[:2]):
        try:
            _judge(org, rel, raw, at, task)
            seen[rel] = mark
        except OSError as e:      # the copy couldn't be kept: next time
            org.log_watchdog_error("roadmap", e)
    done = []
    for rel, at in found.items() if task else ():
        rec = files.get(rel)
        # Once it's sure who wrote it, no other task takes it over. A "maybe" still gives way to better evidence.
        if (rec and rec["state"] in ("new", "pending") and rec.get("writer", "") in ("", task.id)
                and (how := _wrote(org, task, rel, rec.get("wrote", at)))):
            _tie(org, rec, task, how)
            done += [rel] if state(org, rec) == "new" else []
    return done


def _gone(org, rel: str, rec: dict) -> None:
    """Runs at every scan while the file is away: only a real change may wake anyone."""
    back = [x for x in _files(org).values() if x["state"] == "replaced" and x.get("by_file") == rel]
    if rec["state"] == "approved" and not back:
        return
    if rec["state"] != "approved":
        _drop_card(org, rec, f"{rel} isn't there any more")
        if rec["ok"]:
            rec["state"] = "approved"
        else:
            _files(org).pop(rel)
    for x in back:       # the older file it stood for counts again
        x.update(state="new", since=time.time())
    org._dirty = True
    _release(org)


def _start(org, rel: str, raw: bytes) -> dict:
    """A new file. One that was moved, or a new version of one, carries on from it."""
    files, text, root = _files(org), _text(raw), Path(org.root)
    ok = {r: _kept(org, r, "ok") for r, x in files.items() if x["ok"]}
    older = [(r, x) for r, x in files.items() if state(org, x) in WAITING and _same_name(r, rel)
             and (x["state"] == "changes" or _alike(_read(root / r), text))]
    rec = _new(org, rel)
    for r, x in older:     # rewritten under a new name: the boss gets the new one only
        rec.update({k: x[k] for k in ("directive", "by", "left", "was", "tied") if k in x}, back=bool(x.get("back") or x["state"] == "changes"))
        _drop_card(org, x, f"replaced by {rel}")
        _keep(org, r, "sent", _bytes(root / r) or b"")
        x.update(state="replaced", by_file=rel)
    like = next((r for r, t in ok.items() if not changed(t, text)), None)
    if like and not rec.get("back"):     # says what they approved: so is this
        _keep(org, rel, "ok", raw)
    else:
        like = next((r for r, t in ok.items() if (_same_name(r, rel) or not (root / r).is_file()) and _alike(t, text)
                     and Path(r).suffix == Path(rel).suffix), None)
        for kind in ("ok", "good") if like else ():
            _keep(org, rel, kind, _bytes(_copy(org, like, kind)) or _bytes(_copy(org, like, "ok")) or b"")
    if like:
        rec["ok"] = True
        if not (root / like).is_file():
            files.pop(like)
    return rec


def _catch_up(org, rel: str, rec: dict, text: str) -> None:
    """The boss approved a newer version of this roadmap under another name, such as its draft, and that text is now in this
    file: what they approved there is what this one is compared with, so they aren't asked about the same changes again."""
    def at(r: str) -> float:
        p = _copy(org, r, "ok")
        return p.stat().st_mtime if p.is_file() else 0.0
    since = max(at(rel), rec.get("asked_ts", 0) if rec.get("back") or rec["state"] == "changes" else 0)
    newer = [r for r, x in _files(org).items() if r != rel and x["ok"] and x["state"] in ("approved", "replaced") and _same_name(r, rel)
             and at(r) > since and _alike(_kept(org, r, "ok"), text)]
    if not newer or not changed(_kept(org, rel, "ok"), text):
        return
    best = max(newer, key=at)
    when = at(best)
    for kind in ("ok", "good"):
        _keep(org, rel, kind, _bytes(_copy(org, best, kind)) or _bytes(_copy(org, best, "ok")) or b"")
    os.utime(_copy(org, rel, "ok"), (when, when))       # approved then, not now (_said)
    rec["back"] = False
    org.audit("system", "roadmap_catch_up", rel, {"approved_as": best})


def _judge(org, rel: str, raw: bytes, at: float, task=None) -> None:
    text, how = _text(raw), _wrote(org, task, rel, at) if task else ""
    rec = _files(org).get(rel) or _start(org, rel, raw)
    if rec["ok"]:
        _catch_up(org, rel, rec, text)
    st, ok = rec["state"], _kept(org, rel, "ok") if rec["ok"] else ""
    asked = rec.get("back") or st == "changes"
    if rec["ok"] and (_same(ok, text) or (_same(_kept(org, rel, "good"), text) if asked else not changed(ok, text))):
        _keep(org, rel, "good", raw)     # ticks and progress since then: what "Keep the old one" puts back
        if st != "approved":
            _drop_card(org, rec, f"{rel} is back to the version you approved")
            rec.update(state="approved", back=False)
            org._dirty = True
            _release(org)
        return
    if rec["ok"] and not asked and not changed(ok, text, _said(org, rel)):     # only adds what the boss has said
        _drop_card(org, rec, f"{rel} only adds what you said")
        _approve(org, rel, rec, raw)
        return
    sent = _kept(org, rel, "sent") if st not in ("new", "approved") else ""
    if sent and (_same(sent, text) if st == "changes" else not changed(sent, text)):
        return           # still the version the boss has, or turned down
    rec.update(state="new", since=time.time(), wrote=at, settled=False, words={}, back=asked, task="", writer="")
    if st == "approved" or "left" not in rec:
        rec["left"] = at
    if st == "approved":       # whoever changed it may work for another directive than the one it came from
        rec["was"] = rec["directive"]
    if st == "approved" or _link(org, rec) is None:
        rec.update(directive="", sure=False, tied=False)
    if how:
        _tie(org, rec, task, how)
    org._dirty = True
    if not rec["ok"] and not asked and _covered(org, _link(org, rec), text):
        _approve(org, rel, rec, raw)
        org._feed("system", f"The team wrote {rel}. It says what the plan you approved says, so it counts as approved.",
                  from_id="system")


def after_task(org, t) -> str:
    """A task finished: a line for its leader when it left a roadmap that the boss has to approve."""
    return "".join("\n" + _todo(org, rel, _files(org)[rel]) for rel in scan(org, t))


def _todo(org, rel: str, rec: dict) -> str:
    what = "has changed since the boss approved it" if rec["ok"] else "is a roadmap the boss hasn't approved"
    if _on_plan(org, rec):
        return f"{rel} {what}. It goes to the boss with your plan: call submit_plan."
    return (f"{rel} {what}. Call send_roadmap now with a plain summary (Workforce sends it without one otherwise)."
            + (_undo(_kept(org, rel, "ok"), _read(Path(org.root) / rel)) if rec["ok"] else ""))


def _outside_log(text: str) -> list[str]:
    out, skip = [], 0
    for ln in text.splitlines():
        head = re.match(r"#+", ln)
        if skip and head and len(head[0]) <= skip:
            skip = 0
        skip = skip or _log_head(ln)
        if not skip and ln.strip():
            out.append(ln.strip())
    return out


def _undo(old: str, new: str) -> str:
    """How to do without the boss when a few approved lines only had their facts brought up to date: the lines as approved."""
    now = set(_outside_log(new))
    was = [ln for ln in _outside_log(old) if ln not in now]
    if not was or len(was) > 4 or sum(map(len, was)) > 2500:
        return ""
    return (" But if only facts or progress changed, and no step, order, scope, cost or choice, spare the boss the card: have these "
            "lines put back word for word (research_only=true) and the news written under '## Progress'. Then it needs no Go.\n"
            + "\n".join(f"  As approved: {ln}" for ln in was))


# ------------------------------------------------------------------ holding work
def _holds(org, rel: str, rec: dict, d, text: str = "") -> bool:
    """Is work for directive d (None: not said) held by this roadmap? Yes when it names the file. Not when it's for another
    request of the boss's; while the roadmap's own isn't known for sure, only newer requests count as another."""
    root, mine = _root(org, d), _root(org, _link(org, rec))
    if root is None or root is mine or text and _names(org, text, rel):
        return True
    return not (rec.get("sure") and mine is not None) and root.ts <= rec["since"]


def _parts(text: str) -> dict[tuple, list[str]]:
    """The roadmap by section: {the headings above it: its lines, the heading first}."""
    out, path, rows = {}, [], []
    def end():
        lines = [" ".join(ws) for ws in _lines("\n".join(rows))]
        out[tuple(h for _, h in path)] = out.get(tuple(h for _, h in path), []) + lines
    for ln in text.splitlines():
        if head := re.match(r"(#+)\s", ln):
            end()
            path = [x for x in path if x[0] < len(head[1])] + [(len(head[1]), " ".join(sum(_lines(ln), [])))]
            rows = []
        rows.append(ln)
    end()
    return out


def _agreed(org, rel: str, rec: dict, text: str) -> tuple[bool, str]:
    """(may it go out, why not). A change waits for the boss, and each line this work quotes is from a section that the change
    leaves exactly as they approved it, with what stands right under each heading above it (under the file's title, a
    "Written …" or "Revised …" line may name another document version, like v2.6 for v2.5). Not when it also uses words only the change has: then it's about the change."""
    quotes = re.findall(_QUOTED, text)
    if not quotes or not rec["ok"] or state(org, rec) != "pending":
        return False, ""
    ok, sent = (_kept(org, rel, kind) for kind in ("ok", "sent"))
    old, new = _parts(ok), _parts(sent)
    if [k for k in old if k in new] != [k for k in new if k in old]:      # sections swapped places: what comes first changed
        return False, "The change moves whole sections, so nothing on it can go out yet. "
    words = lambda t: {w for ws in _lines(t) for w in ws}
    if fresh := (words(sent) - words(ok)) & words(re.sub(_QUOTED, "", text)):
        return False, f"This assignment mentions what only the change has ({', '.join(sorted(fresh)[:5])}): leave that out, also as a don't. "
    title = len({k[0] for k in old if k}) == 1
    body = lambda rows, k: [re.sub(r"\b(v|version) [\d.]+", r"\1", x) if title and len(k) == 1 and x.startswith(("written ", "revised "))
                            else x for x in rows.get(k, [])]
    same = lambda k: all(body(new, k[:n]) == body(old, k[:n]) for n in range(min(1, len(k)), len(k) + 1))
    for quote in quotes:
        line = " ".join(next(iter(_lines(quote.strip().strip("\"'\u201c\u201d"))), []))
        if len(line.split()) < 3 or not any(line in rows[1 if k else 0:] and same(k) for k, rows in old.items()):
            return False, f"The line it quotes isn't one from an unchanged section, word for word: {quote.strip()[:120]} "
    return True, ""


def gate(org, by: str, d, research_only: bool, parent=None, text: str = "") -> None:
    """Org.assign's check for work from an agent. parent: the assignment it's part of."""
    if by in ("human", "system") or not on(org):
        return
    scan(org)
    if research_only or d is None and org._from_boss(parent):      # the boss's own task, handed down
        return
    root = _root(org, d)
    part_of = parent.created_ts if parent and _root(org, org.directives.get(parent.directive_id or "")) is root else time.time()
    for rel, rec in waiting(org):
        if not _holds(org, rel, rec, d, text) or rec["ok"] and part_of < rec.get("left", rec["since"]):
            continue
        fine, but = _agreed(org, rel, rec, text)
        if fine:
            continue
        st = state(org, rec)
        why = (f"{rel} is a roadmap that waits for the boss's Go ({rec['qid']})." if st == "pending" else
               f"The boss wants changes to the roadmap {rel}: {rec.get('note') or '(no note)'}." if st == "changes" else
               _todo(org, rel, rec))
        raise _err(f"{why} New building work for it can't go out before their Go. "
                   + but + (STILL + " " if rec["ok"] and st == "pending" else "") + "Research, and drafting or fixing the "
                   "roadmap itself, can go out now with research_only=true. If this is for another directive, give its "
                   "directive_id; if it's for a task the boss gave you, give its for_task_id.")
    for rel, rec in _files(org).items():
        if rec["state"] == "stopped" and _names(org, text, rel) and not (
                root is not None and root.ts >= rec.get("stopped_ts", 0)      # the boss asked for it again
                and (_names(org, root.text, rel) or re.search(r"(?i)\bthe (?:roadmap|business plan)\b", root.text))):
            raise _err(f"The boss stopped the roadmap {rel}: no building work for it goes out. If they want it after all, have "
                       "it changed (research_only=true) and it goes to them again.")


def holds_start(org, t) -> bool:
    """A queued task that nobody started yet waits with a roadmap that has no approved version. A routine's task never went
    past the gate: it waits with any roadmap it names, unless it's older than the change. Only looks: a worker asks this in
    its own loop, so nothing here may scan or wake anyone."""
    if not on(org) or t.assigned_by not in org.agents or t.research_only or t.fanout_of or t.first_started_ts:
        return False
    d = org.directives.get(t.directive_id or "")
    if d is None and org._from_boss(t):
        return False
    if t.routine_id:
        return any(_names(org, _says(t), rel, word=True) and (not rec["ok"] or t.created_ts >= rec.get("left", rec["since"]))
                   for rel, rec in waiting(org) if leader_of(org, rec))
    return any(not rec["ok"] and _holds(org, rel, rec, d, _says(t)) for rel, rec in waiting(org) if leader_of(org, rec))


def stops_routine(org, r) -> str:
    """Why an agent's routine doesn't run: it builds from a roadmap the boss stopped. ("" when it can)"""
    rel = next((rel for rel, rec in _files(org).items() if on(org) and rec["state"] == "stopped"
                and r.created_by in org.agents and _names(org, f"{r.title}\n{r.brief}", rel)), "")
    return f"you stopped the roadmap {rel} it works from" if rel else ""


def with_boss(org, d) -> bool:
    """Is this directive waiting for the boss's word on a roadmap (or did they put it aside for now)? Nobody is stuck then."""
    return any(_holds(org, rel, rec, d) and (state(org, rec) == "pending" or (rec.get("after") or 0) > time.time())
               for rel, rec in waiting(org))


# ------------------------------------------------------------------ the card
def _line(text, most: int = MAX_LINE) -> str:
    t = re.sub(r"[*_`|]+", "", " ".join(str(text or "").split())).strip()
    t = re.sub(r"^(?:(?:#+|[-+]|\d+[.)])\s+(?:\[[ xX]\]\s*)?)+", "", t).strip(" -:;")
    if len(t) <= most:
        return t
    # A length target is a preference. Never cut a sentence or a stage title in half.
    ends = [m.start() for m in re.finditer(r'(?<=[.!?])\s+(?=[A-Z0-9])', t)]
    if not ends:
        return t if len(t) <= 2000 else "See the full description in the roadmap."
    end = max((n for n in ends if n <= most), default=ends[0])
    return t[:end] if end <= 2000 else "See the full description in the roadmap."


_STAGE = re.compile(r"(?:milestone|phase|stage|step|sprint|month|week|quarter|version|release|mvp|launch|q[1-4])\b", re.I)
_CHOICE = re.compile(r"(?:\w+ ){0,2}(?:choice|engine|tools?|stack|platform|budget|costs?|spend\w*|pric\w+|audience)\b[^:]*:", re.I)


def summary(text: str) -> dict:
    """What a roadmap says, in its own words: {first, next, choices}. Used when its leader didn't describe it."""
    lines = [ln for ln in _plain(text).splitlines() if ln.strip()]
    heads = [(i, _line(ln)) for i, ln in enumerate(lines) if re.match(r"\s*#{2,4}\s", ln)]
    stages = [(i, h) for i, h in heads if _STAGE.match(h)] or heads or \
        [(i, _line(ln)) for i, ln in enumerate(lines) if re.match(r"\s*(?:[-*+]|\d+[.)])\s", ln)] or [(0, _line(lines[0]))]
    i, first = stages[0]
    body = next((_line(re.sub(r"(?i)^\W*scope\W+", "", ln)) for ln in lines[i + 1:i + 6]
                 if heads and not ln.lstrip().startswith(("#", "|")) and not re.match(r"(?i)\W*must be", ln)), "")
    plain = [_line(ln, 400) for ln in lines if not ln.lstrip().startswith("|")]
    picks = [x for x in plain if _CHOICE.match(x)] + [x for x in plain if "$" in x]
    return {"first": _line(first + (f": {body}" if body else "")), "next": _line("; ".join(h for _, h in stages[1:5])),
            "choices": _line("; ".join(_line(x, 110) for x in list(dict.fromkeys(picks))[:2]), 230)}


def _units(text: str, logs: bool = False) -> list[tuple]:
    """The roadmap piece by piece, as (the heading it's under, its text, is it a heading, a table row's column names, its
    number when its list isn't numbered in order): a heading, a bullet, a table row or a paragraph, whose wrapped lines are joined. Progress logs are only in it with logs: a change there never asks."""
    out, section, skip, more, cols, lists = [], "", 0, False, (), {}
    runs = []
    for ln in _plain(text).splitlines() if logs else _unsummed(_plain(text).splitlines()):
        head = re.match(r"\s*(#+)\s", ln)
        if skip and head and len(head[1]) <= skip:
            skip = 0
        table, num = ln.lstrip().startswith("|"), re.match(r"(\s*)(\d+)[.)]\s", ln)
        if not table:
            cols = ()
        elif out and not cols and re.fullmatch(r"[\s|:-]*-[\s|:-]*", ln):
            cols = _cells(out[-1][1])
        skip = 0 if logs else skip or _log_head(ln.strip())
        if skip or not ln.strip() or re.fullmatch(r"[\s|:=*_-]+", ln):
            more = False
        elif head:
            section, more, lists = _shown(ln), False, {}
            out.append((section, ln.strip(), True, (), 0))
        elif more and not re.match(r"\s*(?:[-*+]\s|\d+[.)]\s|\||\*\*|[^.:]{1,40}:\s)", ln):
            out[-1] = (section, f"{out[-1][1]} {ln.strip()}", *out[-1][2:])
        else:
            if num:
                at = len(num[1])
                lists = {k: v for k, v in lists.items() if k <= at}
                lists.setdefault(at, []).append((len(out), int(num[2])))
                runs += [lists[at]] if len(lists[at]) == 1 else []
            elif re.match(r"(?![-*+]\s)\S", ln):
                lists = {}
            out.append((section, ln.strip(), False, cols, 0))
            more = not table
    for run in runs:
        if run != sorted(run, key=lambda x: x[1]):
            for i, n in run:
                out[i] = (*out[i][:4], n)
    return out


def _cells(row: str) -> tuple:
    return tuple(c.strip() for c in re.sub(r"^\||\|$", "", row.strip()).split("|"))


def _shown(unit: str, cols: tuple = ()) -> str:
    """One piece as the boss reads it: no Markdown, nothing secret. cols: a table row says which column each cell is in."""
    t = re.sub(r"~~(?=\S)(.+?)~~", r"\1 (crossed out)", unit.strip())
    t = re.sub(r"^(?:(?:#+|[-+*]|\d+[.)])\s+(?:\[[ xX]\]\s*)?)+", "", t)
    if t.startswith("|"):
        names = (("",) + cols[1:] if cols else ()) + ("",) * len(_cells(t))
        t = " \u00b7 ".join((f"{name}: " if name else "") + (c or "(empty)") for name, c in zip(names, _cells(t)))
    return redact(" ".join(re.sub(r"\*\*|__|`", "", t).split()))


def _marked(was: str, now: str) -> tuple[list, list]:
    """Keep the full context around highlighted words on both sides of a change."""
    a, b = was.split(), now.split()
    parts = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    out = ([], [])
    for n, (op, i1, i2, j1, j2) in enumerate(parts):
        same = op == "equal" and (i2 - i1 > 1 or n in (0, len(parts) - 1))      # one word between two changes joins them
        for side, words in zip(out, (a[i1:i2], b[j1:j2])):
            if words and side and side[-1][1] == (not same):
                side[-1][0] += " " + " ".join(words)
            elif words:
                side.append([" ".join(words), not same])
    return out


def _pairs(was: list, now: list) -> list[tuple]:
    """The pieces of a rewritten stretch side by side: (old or None, new or None), in the new order. Two that share too
    little are one that's gone and one that's new."""
    words = lambda u: Counter(_shown(u[1]).lower().split())
    like = lambda x, y: 2 * sum((x & y).values()) / max(1, sum(x.values()) + sum(y.values()))
    wa, wb, out, at = [words(u) for u in was], [words(u) for u in now], [], 0
    for y, u in enumerate(now):
        best = max(range(at, min(len(was), at + 60)), key=lambda x: (was[x][2] == u[2], like(wa[x], wb[y])), default=None)
        if best is not None and was[best][2] == u[2] and like(wa[best], wb[y]) >= 0.4:
            out += [(x, None) for x in was[at:best]] + [(was[best], u)]
            at = best + 1
        else:
            out.append((None, u))
    return out + [(x, None) for x in was[at:]]


def changes(old: str, new: str) -> dict:
    """What a new version changes, for the card: {rows: [{op: changed | new | gone | moved, section, head, was, now}],
    more: how many aren't in it, long: the file is too long to compare}. was and now are [[words, are they different]]."""
    if sum(1 for t in (old, new) for ln in t.splitlines() if ln.strip()) > MAX_LINES:
        return {"rows": [], "more": 0, "long": True}
    def rows_of(real: bool) -> list[dict]:
        a, b = _units(old, not real), _units(new, not real)
        ops = difflib.SequenceMatcher(None, [(u[1], u[4]) for u in a], [(u[1], u[4]) for u in b], autojunk=False).get_opcodes()
        return _rows([(a[i1:i2], b[j1:j2]) for op, i1, i2, j1, j2 in ops if op != "equal"], real)
    rows = rows_of(True) or rows_of(False)     # only small things, such as a new date the boss asked for
    shown, left = [], MAX_CARD_CHARS
    for row in rows[:MAX_ROWS]:
        left -= sum(len(t) for side in ("was", "now") for t, _ in row[side])
        if left < 0:
            break
        shown.append(row)
    return {"rows": shown, "more": len(rows) - len(shown), "long": False}


def _rows(parts: list, real: bool) -> list[dict]:
    out, key = [], lambda u: str(_lines(u[1]))
    found = [p for was, now in parts if not real or changed("\n".join(u[1] for u in was), "\n".join(u[1] for u in now))
             for p in _pairs(was, now)]
    gone, fresh = ([key(p[n]) for p in found if p[1 - n] is None] for n in (0, 1))
    both = Counter(fresh) & Counter(gone)        # one that's gone here and new there has moved, as often as it's both
    del both["[]"]
    moved = (Counter(both), Counter(both))
    for was, now in found:
        unit = now or was
        if was and now and was[1] == now[1]:        # only the items around it changed places
            continue
        order = bool(was and now and was[4] != now[4])        # its number says another place in the list
        if real and was and now and not order and not changed(was[1], now[1]) or real and not _lines(unit[1]):
            continue
        if not (was and now) and moved[bool(now)][key(unit)]:
            moved[bool(now)][key(unit)] -= 1
            if now:
                out.append({"op": "moved", "section": now[0], "head": now[2], "was": [], "now": [[_shown(now[1], now[3]), False]]})
            continue
        x, y = (_shown(u[1], u[3]) if u else "" for u in (was, now))
        if x == y:         # only its marks differ: show them as they're written
            x, y = (redact(u[1]) if u else "" for u in (was, now))
        x, y = _marked(x, y) if was and now else ([[t, False]] if t else [] for t in (x, y))
        out.append({"op": "changed" if was and now else "new" if now else "gone", "section": unit[0], "head": unit[2], "was": x, "now": y})
    return out


def _apart(row: dict) -> str:
    """Use whole lines when short, or name the changed values in a sentence."""
    def side(parts):
        return " ".join(t for t, _ in parts)
    if row["op"] == "changed":
        before, after = side(row["was"]), side(row["now"])
        if len(before) + len(after) <= 215:
            return f'"{before}" is now "{after}".'
        old, new = ([" ".join(t.split()) for t, changed in parts if changed] for parts in (row["was"], row["now"]))
        if len(old) == len(new) == 1 and len(old[0]) + len(new[0]) < 100:
            return f'The wording changed from "{old[0]}" to "{new[0]}".'
        return "The wording changed. See the comparison on the card."
    return f"{row['op']}: {side(row['now'] or row['was'])}"


def what_changed(diff: dict) -> list[str]:
    """Count omitted changes instead of truncating a quote."""
    if diff["long"]:
        return ["the file is too long to compare here; open it to see"]
    out = []
    for row in diff["rows"][:4]:
        line = _apart(row)
        if len("; ".join(out + [line])) > 550:
            break
        out.append(line)
    more = len(diff["rows"]) + diff["more"] - len(out)
    if more:
        out.append(f"and {more} more" if out else f"See {more} change{'s' if more != 1 else ''} in the roadmap.")
    return out


def _diff(org, rel: str, rec: dict, text: str) -> dict:
    """What the card shows about a change to a roadmap the boss approved: changes(), the file and the leader's reason. What
    they already saw on the last card they answered comes last, marked seen: it still needs their OK."""
    diff = changes(_kept(org, rel, "ok"), text)
    p = _copy(org, rel, "ok")
    since = p.stat().st_mtime if p.is_file() else 0.0
    last = max((q for q in org.questions.values() if q.status == "answered" and (q.closed_ts or 0) >= since
                and any(c.get("path") == rel for c in q.roadmap_changes or [])), key=lambda q: q.closed_ts, default=None)
    bare = lambda r: {k: v for k, v in r.items() if k != "seen"}
    before = [bare(r) for c in last.roadmap_changes if c.get("path") == rel for r in c["rows"]] if last else []
    seen = []
    for r in map(bare, diff["rows"]):
        seen.append(r in before)
        if seen[-1]:
            before.remove(r)        # the same line added once more is new
    if any(seen) and not all(seen):
        diff["rows"] = [r for r, s in zip(diff["rows"], seen) if not s] + [{**r, "seen": True} for r, s in zip(diff["rows"], seen) if s]
    return {"path": rel, "why": redact(_line((rec.get("words") or {}).get("changed"), 600)), **diff}


def _body(org, rel: str, rec: dict, text: str, diff: dict | None) -> list[str]:
    said, auto = rec.get("words") or {}, summary(text)
    rows = [("Changed", said.get("changed") or "; ".join(what_changed(diff)))] if diff else []
    rows += [("Built first", said.get("first") or auto["first"]), ("After that", said.get("next") or auto["next"]),
             ("Key choices", said.get("choices") or auto["choices"])]
    return [f"- {k}: {redact(_line(v, 600 if k == 'Changed' else 250))}" for k, v in rows if v]


def send(org, rel: str):
    """The card to the boss, with the file as it is now; it replaces the one that's open. None when there's nobody to
    send it, or nothing to send."""
    rec = _files(org)[rel]
    raw, by = _bytes(Path(org.root) / rel), leader_of(org, rec)
    text = _text(raw)
    if not text.strip() or by is None:
        return None
    _drop_card(org, rec, "replaced by a newer version")
    diff = _diff(org, rel, rec, text) if rec["ok"] else None
    lines = [f"{'The roadmap changed' if rec['ok'] else 'A roadmap to approve'}: {rel}", *_body(org, rel, rec, text, diff),
             "A) Go", "B) Change it: <your note>", "C) Keep the old one" if rec["ok"] else "C) Stop this work"]
    _keep(org, rel, "sent", raw)
    q = org.ask(by.id, "\n".join(lines), to_id="human", fixed=True, roadmap_for=rel, roadmap_changes=[diff] if diff else [])
    rec.update(state="pending", qid=q.id, after=0)
    org.audit(by.id, "roadmap_ask", rel, {"question_id": q.id, "change": rec["ok"]})
    org._dirty = True
    return q


def _path(org, path: str) -> str:
    """The workspace path of a roadmap file, marking one whose name or folder doesn't say it's a roadmap."""
    from .tools.base import ToolError, safe_path
    if not on(org):
        raise _err("Roadmap approval is switched off (limits.roadmap_approval).")
    try:
        p = safe_path(Path(org.root), str(path or ""))
    except ToolError as e:
        raise _err(str(e))
    rel = p.relative_to(Path(org.root).resolve()).as_posix()
    if p.suffix.lower() not in EXTS or not _read(p):
        raise _err(f"{rel} isn't a written text file (.md is best).")
    if not is_roadmap(org, rel):
        org.roadmaps.setdefault("marked", []).append(rel)
    scan(org)
    rel = _main(Path(org.root).resolve(), rel) if rel not in _files(org) else rel
    if rel not in _files(org):
        raise _err(f"{rel} can't be read right now. Try again.")
    return rel


def submit(org, by: str, path: str, first: str = "", then: str = "", choices: str = "", changes: str = "") -> str:
    """send_roadmap: the leader describes a roadmap."""
    rel = _path(org, path)
    rec = _files(org)[rel]
    st = state(org, rec)
    if st == "approved":
        return f"The boss already approved {rel} as it is. Go ahead with the work."
    if st == "pending":
        return f"The boss already has this version of {rel} ({rec['qid']}). Wait for their answer."
    if st == "replaced":
        raise _err(f"{rel} was replaced by {rec.get('by_file')}. Send that one.")
    if st != "new":
        raise _err(f"{rel} is still the version the boss turned down{': ' + rec['note'] if rec.get('note') else ''}. Have "
                   "it changed first (research_only=true).")
    rec.update(words={"first": first, "next": then, "choices": choices, "changed": changes}, by=by)
    _guess_directive(org, rec, by)
    org._dirty = True
    if _on_plan(org, rec):
        return f"{rel} goes to the boss with your plan, on one card. Call submit_plan now."
    if (rec.get("after") or 0) > time.time():
        return f"The boss put {rel} aside for now; Workforce asks them again later."
    q = send(org, rel)
    return (f"Sent to the boss ({q.id}). New building work for it goes out after their Go, which arrives as an event."
            + (f" {STILL}" if rec["ok"] else "")
            if q else "Saved; Workforce sends it to the boss.")


def review(org, path: str):
    """The boss asks for the card of a roadmap that already counts as approved (or that they turned down). Work under way
    carries on, whatever they answer; new work from it waits until they do. Returns the question."""
    rel = _path(org, path)
    rec = _files(org)[rel]
    st = state(org, rec)
    if st == "pending":
        return org.questions[rec["qid"]]
    if leader_of(org, rec) is None:
        raise _err("There's no leader to send it. Hire one first.")
    if st in ("approved", "stopped", "replaced"):     # as if nobody had approved it yet
        rec.update(ok=False, since=time.time(), review=True)
    rec.update(state="new", settled=True)
    if _link(org, rec) is None:
        rec.update(directive="", sure=False, tied=False)
    q = send(org, rel)
    if q is None:
        raise _err(f"{rel} can't be read right now. Try again.")
    return q


# ------------------------------------------------------------------ together with a directive's plan
def for_plan(org, d) -> tuple[list[str], list[dict]]:
    """What a plan's card gets for roadmaps the boss hasn't approved, kept as sent: its lines, and what the changed ones
    change (_diff). (plans.submit)"""
    scan(org)
    out, diffs = [], []
    for rel, rec in waiting(org):
        raw = _bytes(Path(org.root) / rel)
        if leader_of(org, rec) is org.agents.get(d.to_id) and not rec.get("review"):
            _guess_directive(org, rec, d.to_id)
        if raw is None or state(org, rec) == "changes" or _root(org, _link(org, rec)) is not _root(org, d):
            continue
        _drop_card(org, rec, "it's on the plan's card now")
        _keep(org, rel, "sent", raw)
        rec["on_plan"] = d.id
        diff = _diff(org, rel, rec, _text(raw)) if rec["ok"] else None
        diffs += [diff] if diff else []
        out += [f"With this roadmap{' (changed)' if diff else ''}: {rel}", *_body(org, rel, rec, _text(raw), diff)]
    return out, diffs


def plan_sent(org, d, qid: str) -> None:
    for rec in _files(org).values():
        if rec.pop("on_plan", "") == d.id:
            rec.update(state="pending", qid=qid)


def plan_answered(org, qid: str, kind: str) -> None:
    """The boss answered a plan: the same goes for the roadmaps on its card."""
    for rel, rec in list(_files(org).items()):
        if rec.get("qid") == qid and rec["state"] in ("pending", "new"):     # new: edited since the card went out
            if kind == "go":
                _go(org, rel, rec)
            elif kind == "stop":
                _refuse(org, rel, rec)
            else:
                rec.update(state="new", since=time.time(), back=True)


# ------------------------------------------------------------------ the boss's answer
def _go(org, rel: str, rec: dict) -> None:
    """The version on the card is approved. It also settles an older roadmap of the same directive that the boss had sent
    back before this one was written: this is the rewrite."""
    owner = _likely(org, rec)
    for r, x in _files(org).items():
        if x["state"] == "changes" and owner is not None and _likely(org, x) is owner and x.get("asked_ts", 0) <= rec.get("wrote", 0) + TICK:
            _keep(org, r, "sent", _bytes(Path(org.root) / r) or b"")
            x.update(state="replaced", by_file=rel)
            org._feed("system", f"{rel}, which you approved, takes the place of {r}, which you had sent back.", from_id="system")
    _approve(org, rel, rec, _bytes(_copy(org, rel, "sent")) or b"")
    _look_again(org, rel)


def _look_again(org, rel: str) -> None:
    """Edited since the card went out? Then that's a change to what the boss just settled."""
    org.__dict__.get("_roadmap_seen", {}).pop(rel, None)
    scan(org)


def _restore(org, rel: str, rec: dict) -> bool:
    """Put the approved version back, with the ticks and progress it had before the change. Its leader hears what was added
    since. False: the file is locked; tick tries again."""
    p, first = Path(org.root) / rel, rec["state"] != "restoring"
    now = _bytes(p)
    rec.update(state="approved", back=False, words={})
    org._dirty = True
    try:
        if now is None and p.exists():
            raise PermissionError(rel)
        if now is not None and not changed(_kept(org, rel, "sent"), _text(now)):     # newer edits get their own card
            _keep(org, rel, "refused", now)
            p.write_bytes(_bytes(_copy(org, rel, "good")) or _bytes(_copy(org, rel, "ok")) or now)
            sent, leader = set(_kept(org, rel, "sent").splitlines()), leader_of(org, rec)
            since = [x.strip() for x in _text(now).splitlines() if x.strip() and x not in sent]
            if leader:
                org.notify(leader.id, {"kind": "fyi", "ref": rel, "text":
                    f"{rel} has its approved version back. Ticks and progress notes written along with the change are gone from it: "
                    "have them added again where they still hold (research_only=true)."
                    + ("\nWritten since the boss got the card:\n" + "\n".join(since[:15]) if since else "")
                    + f"\nThe whole refused file: .workforce/roadmaps/{_copy(org, rel, 'refused').name}"}, wake=False)
    except OSError:
        rec["state"] = "restoring"
        if first:
            org._feed("alert", f"You kept the old {rel}, but the file is locked or read-only, so it still has the new text. "
                               "Workforce keeps trying to put yours back.", from_id="system")
        return False
    _look_again(org, rel)
    if not first:
        org._feed("system", f"The version of {rel} you approved is back in the file.", from_id="system")
    return True


def _refuse(org, rel: str, rec: dict) -> bool:
    """C: a change goes back to the approved version, a first roadmap is stopped. False: that file is still locked."""
    for r, x in list(_files(org).items()):     # and the older file this one stood for
        if x["state"] == "replaced" and x.get("by_file") == rel:
            _refuse(org, r, x)
    if rec["ok"]:
        return _restore(org, rel, rec)
    rec.update(state="stopped", stopped_ts=time.time())
    org._dirty = True
    _look_again(org, rel)
    return True


_KEEP_OLD = re.compile(r"\W*(?:please\s+)?(?:keep|leave)\s+(?:(?:it|that)\s+as\s+it\s+(?:is|was)|(?:it\s+|the\s+|my\s+)?(?:old|approved)"
                       r"(?:\s+(?:one|version|roadmap|plan))?)(?:\W+(?:please|thanks|thank you))?\W*", re.I)


def _other_approved(org, rel: str, root) -> str:
    """Another roadmap the boss approved that this directive's work follows: one for the same directive, or, once work is
    under way or done (which can't come from a roadmap nobody approved), one from before it or one the boss wrote. Else ""."""
    busy = any((t.open or t.status == "done") and t.first_started_ts and not t.research_only and t.id != _files(org)[rel].get("task")
               and _root(org, org.directives.get(t.directive_id or "")) is root for t in org.tasks.values())
    for r, x in _files(org).items():
        if r != rel and x["ok"] and x["state"] not in ("stopped", "replaced"):
            o = _root(org, _link(org, x) or org.directives.get(x.get("was") or ""))
            if o is root or busy and (o is None or o.status != "open"):
                return r
    return ""


def on_answer(org, q) -> bool:
    """The boss answered a roadmap's card. True when it was one (handled here)."""
    from .plans import _stop, remark_line, verdict
    rel = getattr(q, "roadmap_for", "") or ""
    rec = _files(org).get(rel)
    if rec is None:      # switched off since: the asker hears it like any answer
        return False
    if rec.get("qid") != q.id:
        return True
    kind, note = verdict(q.answer)
    if rec["ok"] and _KEEP_OLD.fullmatch(q.answer):
        kind = "stop"
    leader, d, was_ok = leader_of(org, rec), _link(org, rec), rec["ok"]
    q.outcome = "keep" if kind == "stop" and was_ok else kind
    org.audit("human", "roadmap_answer", rel, {"question_id": q.id, "verdict": kind, "note": note})
    if kind == "go":
        _go(org, rel, rec)
        text = f"The boss approved the roadmap {rel} (Go). Hand out the work, following it."
        if note:
            text += remark_line(note, "roadmap")
    elif kind == "change":
        now = _bytes(Path(org.root) / rel)
        if now and not changed(_kept(org, rel, "sent"), _text(now)):     # ticked meanwhile: that isn't the new version
            _keep(org, rel, "sent", now)
        rec.update(state="changes", note=note, asked_ts=time.time(), nudges=0)
        _look_again(org, rel)                # already rewritten since? Then the new version goes to them
        text = (f"The boss wants changes to the roadmap {rel}: {note or '(no note given: simplify it)'}\nHave the file "
                "changed (assign_task with research_only=true). The new version goes to the boss by itself.")
    elif was_ok:
        text = (f"The boss keeps the old version of {rel}. Workforce put it back in the file: follow that, and drop the change."
                if _refuse(org, rel, rec) else
                f"The boss keeps the old version of {rel}. The file is locked, so it still has the change: don't build from it. "
                "Workforce puts the old version back as soon as it can.")
    else:
        review = rec.get("review")       # they only asked to see it: that closes nothing
        owner, likely = (None, None) if review else (_owner(org, rec), _likely(org, rec))
        other = "" if likely is None else _other_approved(org, rel, likely)
        if other:                        # that work goes on
            owner = likely = None
        gone = bool(rec.get("sure")) and d is None
        held = [t.id for t in org.tasks.values() if t.status == "queued" and holds_start(org, t) and (
            _names(org, _says(t), rel) or likely is not None and _root(org, org.directives.get(t.directive_id or "")) is likely)]
        close = [] if owner is None else [d] if d is not None and rec.get("sure") else [x for x in org.directives.values() if _root(org, x) is owner]
        _refuse(org, rel, rec)
        text = f"The boss stopped the roadmap {rel}. Drop it: no work for it goes out. Cancel any routine that works from it."
        for tid in held:
            if org.tasks[tid].open:
                org.cancel_task(tid, by="human", reason=f"The boss stopped the roadmap {rel}")
        for x in close:
            if x.status == "open":
                _stop(org, x)
        if owner is None:
            text += " Your other work carries on."
            left = [f"{x.id} ({_line(x.text, 60)})" for x in org.directives.values() if x.status == "open" and _root(org, x) is x]
            org._feed("system", f"{rel} is stopped, and so is work that names it. No request was closed, because "
                      + ("you asked for this card yourself." if review else f"its work may follow another roadmap you approved, {other}, so that carries on." if other
                         else "the one it was for is closed already." if gone else "Workforce can't tell which one it was for.")
                      + (f" Still open: {'; '.join(left)}. If one of these should end too, stop it itself." if left else ""), from_id="system")
    org._dirty = True
    _release(org)
    if leader:
        org.notify(leader.id, {"kind": "plan", "ref": rec.get("directive") or rel, "text": text})
        if kind == "go" and note:
            org._feed("system", f"{rel} is approved. Your remark was passed to {leader.name}: \"{note}\"", from_id="system")
    return True


def dismissed(org, q) -> None:
    rec = _files(org).get(q.roadmap_for)
    if rec and rec.get("qid") == q.id:
        rec.update(state="new", settled=True, after=time.time() + REASK_S)
        org._dirty = True


def boss_wrote(org, rel: str) -> None:
    """The boss saved this file in the dashboard: their own change needs no approval. One that waits still needs a Go."""
    if not on(org) or not is_roadmap(org, rel):
        return
    p, rec = Path(org.root) / rel, _files(org).get(rel)
    if not _read(p):
        return
    if rec is None or state(org, rec) not in WAITING:
        _approve(org, rel, rec or _new(org, rel), _bytes(p))
    elif state(org, rec) == "pending":
        _keep(org, rel, "sent", _bytes(p))
        q = org.questions[rec["qid"]]
        if any(c["path"] == rel for c in q.roadmap_changes):     # the card shows what a Go approves now
            q.roadmap_changes = [_diff(org, rel, rec, _read(p)) if c["path"] == rel else c for c in q.roadmap_changes]
            org.bus.emit("question", q.to_dict())
            org._dirty = True


# ------------------------------------------------------------------ never forgotten
def after_turn(org, a) -> None:
    """A leader's turn ended: a finished roadmap they left undescribed goes to the boss anyway."""
    for rel, rec in waiting(org):
        if state(org, rec) == "new" and rec["settled"] and leader_of(org, rec) is a:
            _send_due(org, rel, rec, time.time())


def _send_due(org, rel: str, rec: dict, now: float) -> None:
    if now >= (rec.get("after") or 0) and (not _on_plan(org, rec) or now - rec["since"] >= REASK_S):     # a plan that never comes
        send(org, rel)


def tick(org, now: float) -> None:
    if not on(org) or now - org.__dict__.get("_roadmap_tick", 0) < SCAN_S:
        return
    org.__dict__["_roadmap_tick"] = now
    for rel, rec in list(_files(org).items()):
        if rec["state"] == "restoring":
            _restore(org, rel, rec)
    scan(org)
    for rel, rec in waiting(org):
        st = state(org, rec)
        if st == "new" and now - rec["since"] >= SEND_AFTER_S:
            _send_due(org, rel, rec, now)
        elif st == "changes" and now - rec.get("asked_ts", 0) >= NUDGE_S and rec.get("nudges", 0) < NUDGES:
            if now - rec["asked_ts"] < 4 * NUDGE_S and any(
                    t.open and t.research_only and t.created_ts > rec["asked_ts"] for t in org.tasks.values()):     # not one from before
                continue      # somebody is on it
            rec.update(asked_ts=now, nudges=rec.get("nudges", 0) + 1)
            org._dirty = True
            leader = leader_of(org, rec)
            if leader:
                org.notify(leader.id, {"kind": "nudge", "ref": rec.get("directive") or rel, "text":
                    f"SYSTEM CHECK: the boss asked for changes to the roadmap {rel} and it hasn't changed: "
                    f"{rec.get('note') or '(no note given: simplify it)'}\nHave the file changed now (assign_task with "
                    "research_only=true). New work for it waits until then."})
            if rec["nudges"] == NUDGES:
                org._feed("alert", f"Nobody has made the changes you asked for in {rel}, so its new work still waits. "
                                   f"Message {leader.name if leader else 'the CEO'}, or use \"Ask me to approve\" on the "
                                   "file in Files to say Go as it is.", from_id="system")


def note(org, a) -> str:
    """A leader's briefing: the roadmaps that wait and what to do about them, or ""."""
    rows = []
    for rel, rec in waiting(org):
        if leader_of(org, rec) is a:
            st = state(org, rec)
            rows.append("- " + (f"{rel} waits for the boss's Go ({rec['qid']})." + (f" {STILL}" if rec["ok"] else "") if st == "pending" else
                                f"{rel}: the boss wants changes: {(rec.get('note') or 'simplify it')[:300]}" if st == "changes"
                                else _todo(org, rel, rec)))
    return "## Roadmaps the boss hasn't approved (no new building work for them yet)\n" + "\n".join(rows) if rows else ""
