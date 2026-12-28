"""Output guardrails: catch risky words in customer-facing files before they ship.

What they catch (the built-in defaults; the boss can switch them off, change warn/block, or add their own):
  - trademarked characters, toys and brands in product text (Disney, Paw Patrol, LEGO, CAT®, John Deere, ...)
  - other companies' brand names (Nvidia, Topaz, Adobe, ...): a note, since saying what works with what can be fine
  - claims that need proof ("guaranteed", "100% satisfaction", "best in the world") and medical claims ("FDA", "cures")
  - personal data: phone numbers, emails and street addresses, other than the business's own
  - placeholders left in: [PHONE NUMBER], TODO, lorem ipsum, XXX

Each rule has a name, plain words and/or a regex, the file globs it applies to (default: customer-facing files such as
site/**, storefront/**, listing*, *.html), a severity (warn: a note in the tool result; block: the write is refused)
and a why. Matching is whole-word and case-insensitive; a regex can use (?-i:...) for a case-sensitive part. Brands
that are also ordinary words (Tonka, Bluey, Barbie, Hello Kitty...) only count capitalised, and with context where an
ordinary phrase is common ("Tonka bean"). Code files (.py, .js, .ps1, ...) are never scanned unless a rule's glob names
that extension.

Each business keeps its own settings in .workforce/guardrails.yaml: the defaults on or off, changes to the defaults,
its own rules, and an allow-list (the business's own name is always allowed, and so are emails and phone numbers that
appear in its Brain facts: those are its own contact details).

Where they run:
  - write_file / edit_file (tools/workspace.py): warn adds a note about what the write ADDED, block refuses a write
    that adds blocked words. The first time a task writes a file, the file's text before is kept (the pre-image).
  - Org.start_task snapshots the customer-facing files (size, time, hash and text) for files written outside the tools.
  - Org.complete: block findings in text the task added send it back once; warn findings, and anything that can't be
    pinned on this task (another task was working at the same time), go to the leader with the result.
  - the Gallery: outputs with findings show a ⚠ badge and the findings; Approve asks "approve anyway?".
A leader can ask the boss for an exception (ask_boss with guardrail_exception): "A) Allow" adds it to the allow-list.

A broken or slow rule never stops a write: a rule that won't compile is skipped (one alert in the feed), regexes with
nested repeats are refused when saved, every new regex is tried on long text in a separate process first, and with
the optional `regex` package installed every custom-rule scan has a time limit.
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import yaml

from . import errorlog
from .models import OrgError

try:                         # optional: lets custom-rule matching stop after a time limit
    import regex as _regex
except ImportError:          # pragma: no cover - depends on what's installed
    _regex = None

SEVERITIES = ("warn", "block")
FILE = "guardrails.yaml"
DEFAULT_GLOBS = ["site/**", "website/**", "storefront/**", "shop/**", "etsy/**", "listings/**", "listing*",
                 "*.html", "*.htm", "*.pdf"]
# Scanned when a glob matches. Anything else (images, archives, binaries) is never scanned.
TEXT_EXTS = {"", ".html", ".htm", ".md", ".markdown", ".txt", ".csv", ".tsv", ".json", ".xml", ".svg", ".yaml",
             ".yml", ".rst", ".rtf"}
# Code is never scanned by default: only when a rule's glob names the extension itself (e.g. "site/**/*.js").
CODE_EXTS = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".ps1", ".psm1", ".sh", ".bat", ".cmd", ".css",
             ".scss", ".less", ".sql", ".php", ".rb", ".go", ".rs", ".java", ".c", ".cpp", ".h", ".vue", ".svelte"}
SKIP_NAMES = {"package.json", "package-lock.json", "tsconfig.json", "jsconfig.json", "composer.json", "manifest.json",
              "netlify.toml", "vercel.json", "robots.txt"}
SKIP_DIRS = {".git", ".workforce", "node_modules", "__pycache__", ".venv", "venv", ".venv-win", ".venv-linux", ".claude", ".next", ".cache",
             ".ssh", ".aws", ".gnupg", ".kube", ".docker"}
MAX_TEXT = 2_000_000          # characters scanned per file
MAX_FINDINGS = 25
MAX_RULES = 100
MAX_WORDS = 200
MAX_ALLOW = 300
PDF_PAGES = 60
PDF_MAX_BYTES = 30_000_000
NOTE_ROWS = 5                 # findings listed in a note to an agent or a leader
WALK_FILES = 5000             # files looked at by one walk of the workspace
CHECK_BUDGET_S = 2.0          # time one task check may take (it runs when a task finishes)
SNAP_FILE_TEXT = 300_000      # bytes of a file's text kept in a task's start snapshot...
SNAP_TOTAL_TEXT = 5_000_000   # ...and in all of it
SCAN_TIMEOUT_S = 1.0          # per custom rule per file, when the regex package is installed
PROBE_TIMEOUT_S = 3.0         # a new regex must get through long test text this fast

# --------------------------------------------------------------------------- built-in rules
_BLOCK_TM_WHY = ("a trademarked character, toy or brand. Using it in a product, title or listing can get it taken down "
                 "(Etsy IP reports) or bring a legal claim")
_WARN_TM_WHY = ("another company's brand name. Saying what works with what can be fine, but not in a product name or "
                "title, and not in a comparison you can't prove")
DEFAULT_RULES: list[dict] = [
    {"name": "Trademarked characters and toys", "severity": "block", "why": _BLOCK_TM_WHY,
     # Made-up names that aren't ordinary English: any case.
     "words": ["Disney", "Pixar", "Paw Patrol", "Thomas the Tank Engine", "Thomas & Friends", "LEGO", "Duplo",
               "Peppa Pig", "Pokemon", "Pokémon", "Pikachu", "Minecraft", "Roblox", "Fortnite", "Sonic the Hedgehog",
               "Super Mario", "Nintendo", "Fisher-Price", "Play-Doh", "Cocomelon", "Blippi", "Teenage Mutant Ninja Turtles",
               "Mattel", "Hasbro", "Dreamworks", "Shrek", "Spider-Man", "Spiderman", "John Deere"],
     # Brands that are also ordinary words or phrases: capitalised only, with context where the ordinary use is common.
     "patterns": [r"(?-i:Marvel)(?!\s+at\b)",                       # not "Marvel at the stars"
                  r"(?-i:CAT)\s*(?:®|\(R\))", r"Caterpillar\s*(?:®|™|\(R\))",
                  r"(?-i:Caterpillar)\s+(?:Inc\b|excavators?|bulldozers?|diggers?|dozers?|loaders?|dump\s+trucks?"
                  r"|tractors?|equipment|machines?|machinery)",
                  r"(?-i:Tonka)(?![\s-]*beans?\b)",                  # not the Tonka bean
                  r"(?-i:Bluey)(?![\s-]*(?:green|grey|gray|white|black|purple|ish)\b)",   # not "Bluey-green"
                  r"(?-i:Hot[\s-]*Wheels)", r"(?-i:Matchbox)\s+(?:cars?|trucks?)",
                  r"(?-i:Hello[\s-]*Kitty)", r"(?-i:Barbie)(?![\s-]*(?:grill|bbq|barbecue)\b)",
                  r"(?-i:Sesame[\s-]*Street)", r"(?-i:Star[\s-]*Wars)", r"(?-i:Harry[\s-]*Potter)",
                  r"(?-i:Mickey[\s-]*Mouse)(?![\s-]*(?:operation|outfit)\b)", r"(?-i:Minnie[\s-]*Mouse)",
                  r"(?-i:Batman)", r"(?-i:Superman)", r"(?-i:Avengers)",
                  r"(?-i:My[\s-]*Little[\s-]*Pony)", r"(?-i:Care[\s-]*Bears)", r"(?-i:Bob[\s-]+the[\s-]+Builder)",
                  r"(?-i:Fireman[\s-]*Sam)", r"(?-i:PJ[\s-]*Masks)"]},
    {"name": "Other companies' brands", "severity": "warn", "why": _WARN_TM_WHY,
     "words": ["Nvidia", "GeForce", "Photoshop", "Lightroom", "iPhone", "iPad", "MacBook", "Netflix", "Crayola",
               "Sharpie", "Prismacolor", "Faber-Castell", "Cricut", "Canva", "Midjourney", "ChatGPT", "OpenAI"],
     # Also ordinary words in lower case (the topaz gem, the caterpillar insect, adobe bricks, vision transformers,
     # a villain's minions, a gigapixel photo): the brands are capitalised, and only a note.
     "patterns": [r"(?-i:Topaz)", r"(?-i:Caterpillar)", r"(?-i:Adobe)(?![\s-]*(?:house|houses|brick|bricks|walls?)\b)",
                  r"(?-i:Gigapixel)", r"(?-i:Transformers)", r"(?-i:Minions)"]},
    {"name": "Claims that need proof", "severity": "warn",
     "why": "a claim you'd have to prove (or honour). Marketplaces and consumer law treat it as a promise",
     "words": ["guaranteed", "guarantee", "100% satisfaction", "100% satisfied", "satisfaction guaranteed",
               "best in the world", "world's best", "world’s best", "best on the market", "number one",
               "risk-free", "risk free", "money-back"],
     "patterns": [r"#\s?1"]},
    {"name": "Medical claims", "severity": "warn",
     "why": "a medical or health claim. Only allowed with real evidence and approval (Etsy bans unproven ones)",
     "words": ["FDA", "FDA-approved", "FDA approved", "clinically proven", "clinically tested", "doctor recommended",
               "medically proven", "cures", "cure", "heals", "treats anxiety", "treats depression", "therapeutic",
               "medical grade"]},
    {"name": "Personal data", "severity": "warn",
     "why": ("looks like a real person's contact details. Only the business's own contact details belong in product "
             "text (add them to the Brain or the allow-list so they stop showing up)"),
     "patterns": [r"[\w.+-]+@(?!example\.)[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}",
                  r"(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)|\d{2,4})[\s.-]\d{3,4}[\s.-]\d{3,4}",
                  r"\d{1,5}\s+(?:(?-i:[A-Z][a-z]+)\.?\s+){1,3}(?-i:(?:Street|Avenue|Road|Lane|Drive|Boulevard|Court"
                  r"|Terrace|Crescent|Close|Place)\b|(?:Ave|Rd|Ln|Blvd)\b\.?)"]},
    {"name": "Placeholders left in", "severity": "warn",
     "why": "a placeholder that was never filled in. Replace it with the real text before it ships",
     "words": ["lorem ipsum"],
     "patterns": [r"\[(?-i:[A-Z][A-Z0-9 _/'-]{2,40})\](?!\()", r"(?-i:TODO|FIXME|TBD)", r"(?-i:XXX+)",
                  r"insert\s+(?:your|the|a)\s+[\w\s]{1,30}?\s+here", r"[\w.+-]+@example\.(?:com|org|net)"]},
]
DEFAULT_NAMES = [r["name"] for r in DEFAULT_RULES]


class GuardrailError(OrgError):
    """A bad rule or setting from the boss's form."""


# --------------------------------------------------------------------------- settings (.workforce/guardrails.yaml)
def _path(org) -> Path:
    return Path(org.meta) / FILE


def _empty() -> dict:
    return {"defaults": True, "overrides": {}, "rules": [], "allow": [], "pending": {}}


def load(org) -> dict:
    """This business's settings. A missing or broken file means: defaults on, nothing else. A saved rule that no longer
    compiles (edited by hand) is left out."""
    s = _empty()
    try:
        raw = yaml.safe_load(_path(org).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    s["defaults"] = raw.get("defaults", True) is not False
    ov = raw.get("overrides") or {}
    s["overrides"] = {str(k): {kk: vv for kk, vv in (v or {}).items() if kk in ("severity", "enabled")}
                      for k, v in ov.items() if str(k) in DEFAULT_NAMES and isinstance(v, dict)}
    for r in raw.get("rules") or []:
        try:
            s["rules"].append(clean_rule(r, probe=False))
        except GuardrailError:
            continue
    s["allow"] = [w for w in dict.fromkeys(_one_line(w, 120) for w in raw.get("allow") or []) if w][:MAX_ALLOW]
    s["pending"] = {str(k): v for k, v in (raw.get("pending") or {}).items() if isinstance(v, dict)}
    return s


def save(org, s: dict) -> None:
    p = _path(org)
    p.parent.mkdir(parents=True, exist_ok=True)
    head = "# Output guardrails for this business (edit in the dashboard: Brain tab > Guardrails).\n"
    tmp = p.with_suffix(".yaml.tmp")
    tmp.write_text(head + yaml.safe_dump(s, sort_keys=False, allow_unicode=True), encoding="utf-8")
    os.replace(tmp, p)
    _cache.clear()


def _one_line(v, n: int) -> str:
    return " ".join(str(v or "").split())[:n]


def _list(v, n: int, each: int) -> list[str]:
    """A list from a list, or from text with one item per line (or comma-separated)."""
    if isinstance(v, str):
        v = re.split(r"[\n,]", v) if "\n" in v or "," in v else [v]
    return [w for w in dict.fromkeys(_one_line(x, each) for x in (v or [])) if w][:n]


# --------------------------------------------------------------------------- regex safety
try:
    from re import _parser as _sre_parse
except ImportError:          # pragma: no cover - Python before 3.11
    import sre_parse as _sre_parse   # type: ignore[no-redef]


def _nested_repeat(pattern: str) -> bool:
    """True when an unbounded repeat sits inside another unbounded repeat, like (a+)+ or (\\w+\\s?)*: the shape that can
    take forever on long text (catastrophic backtracking)."""
    big = getattr(_sre_parse, "MAXREPEAT", 4294967295)

    def walk(items, in_rep: bool) -> bool:
        for op, av in items:
            name = str(op)
            if name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
                lo, hi, sub = av
                unbounded = hi == big or hi > 100
                if in_rep and unbounded:
                    return True
                if walk(sub, in_rep or unbounded):
                    return True
            elif name in ("SUBPATTERN", "ATOMIC_GROUP"):
                sub = av[-1] if isinstance(av, tuple) else av
                if walk(sub, in_rep):
                    return True
            elif name == "BRANCH":
                if any(walk(b, in_rep) for b in av[1]):
                    return True
            elif name in ("ASSERT", "ASSERT_NOT"):
                if walk(av[1], in_rep):
                    return True
            elif name == "GROUPREF_EXISTS":
                if any(walk(b, in_rep) for b in av[1:] if b is not None):
                    return True
        return False

    try:
        return walk(_sre_parse.parse(pattern, re.I), False)
    except Exception as e:    # noqa: BLE001 - can't tell: let the compile and the probe decide
        errorlog.note("checking a guardrail pattern", e)
        return False


_PROBE = r"""
import re, sys
rx = re.compile(sys.stdin.read(), re.I)
for s in ("a" * 4000 + "!", " " * 4000 + "!", "1" * 4000 + "x", "aA1 -._@" * 600, ("ab" * 2000) + "\n",
          "Lorem ipsum dolor sit amet. " * 200):
    for _ in rx.finditer(s):
        pass
"""


def _too_slow(joined: str) -> bool:
    """Run the rule on long awkward text in a separate Python, which is stopped after PROBE_TIMEOUT_S. Skipped in the
    one-file Workforce.exe, where sys.executable is the app itself (the nested-repeat check still applies)."""
    if getattr(sys, "frozen", False):
        return False
    lits = "".join(sorted({ch for ch in re.sub(r"\\.", "", joined) if ch.isalnum()}))[:40]
    probe = _PROBE.replace('"Lorem ipsum dolor sit amet. " * 200):',
                           '"Lorem ipsum dolor sit amet. " * 200' + "".join(
                               f', {c * 40!r} + "!"' for c in lits) + '):')
    try:
        subprocess.run([sys.executable, "-I", "-c", probe], input=joined, text=True, timeout=PROBE_TIMEOUT_S,
                       capture_output=True, check=False)
    except subprocess.TimeoutExpired:
        return True
    except OSError:
        return False
    return False


def _joined(words: list[str], patterns: list[str]) -> str:
    """The one regex a rule becomes: every word and pattern as alternatives, whole-word."""
    words = sorted((w for w in words if w.strip()), key=len, reverse=True)   # "FDA approved" before "FDA"
    alts = [_word_rx(w) for w in words] + [p for p in patterns if p]
    return r"(?<!\w)(?:" + "|".join(f"(?:{a})" for a in alts) + r")(?!\w)" if alts else ""


def probe_rule(words, patterns) -> None:
    """The slow part of clean_rule (a separate process, up to PROBE_TIMEOUT_S), for the API to run off the event loop
    before add_rule / update_rule(probe=False). Raises GuardrailError when the regex is too slow."""
    words, patterns = _list(words, MAX_WORDS, 80), _list(patterns, 20, 500)
    if not patterns:
        return
    joined = _joined(words, patterns)
    try:
        re.compile(joined, re.I)
    except re.error:
        return                             # clean_rule reports it properly
    if _too_slow(joined):
        raise GuardrailError("That regex is too slow on long text (it took over "
                             f"{PROBE_TIMEOUT_S:g}s). Simplify it, or list the words instead.")


def clean_rule(r: dict, probe: bool = True) -> dict:
    """A rule from the boss's form (or the saved file), checked. probe: also try each new regex on long text in a
    separate process (slow; not needed for rules already saved)."""
    if not isinstance(r, dict):
        raise GuardrailError("A rule must be an object.")
    name = _one_line(r.get("name"), 60)
    if not name:
        raise GuardrailError("Give the rule a name.")
    words = _list(r.get("words"), MAX_WORDS, 80)
    patterns = _list(r.get("patterns") or ([r["pattern"]] if r.get("pattern") else []), 20, 500)
    if not words and not patterns:
        raise GuardrailError("A rule needs words to look for, or a regex.")
    for p in patterns:
        try:
            re.compile(p, re.I)
        except re.error as e:
            raise GuardrailError(f"Bad regex {p!r}: {e}")
        if _nested_repeat(p):
            raise GuardrailError(f"Regex {p!r} repeats a repeat (like (a+)+), which can take forever on long text. "
                                 "Simplify it, or list the words instead.")
    joined = _joined(words, patterns)
    try:                       # exactly as compile_rule will: (?i) in the middle or a repeated group name fail here
        re.compile(joined, re.I)
    except re.error as e:
        raise GuardrailError(f"These patterns don't work together: {e}. Inline flags like (?i) must be scoped, "
                             "e.g. (?-i:...), and each group name used once.")
    if probe and patterns and _too_slow(joined):
        raise GuardrailError("That regex is too slow on long text (it took over "
                             f"{PROBE_TIMEOUT_S:g}s). Simplify it, or list the words instead.")
    sev = str(r.get("severity") or "warn").lower()
    if sev not in SEVERITIES:
        raise GuardrailError("severity is warn or block.")
    globs = _list(r.get("globs"), 30, 200) or list(DEFAULT_GLOBS)
    for g in globs:
        if ".." in g.replace("\\", "/").split("/") or g.startswith(("/", "\\")):
            raise GuardrailError(f"Globs are relative to the workspace, without '..': {g!r}.")
    why = _one_line(r.get("why"), 300) or "the boss asked to keep this out of customer-facing text"
    return {"name": name, "words": words, "patterns": patterns, "globs": globs, "severity": sev, "why": why,
            "enabled": r.get("enabled", True) is not False}


def rules(org, s: dict | None = None) -> list[dict]:
    """Every rule, built-in first, with "builtin" and "enabled" filled in (disabled ones included)."""
    s = s or load(org)
    out = []
    for d in DEFAULT_RULES:
        ov = s["overrides"].get(d["name"], {})
        sev = ov.get("severity") if ov.get("severity") in SEVERITIES else d["severity"]
        out.append({"name": d["name"], "words": list(d.get("words", [])), "patterns": list(d.get("patterns", [])),
                    "globs": list(DEFAULT_GLOBS), "severity": sev, "why": d["why"], "builtin": True,
                    "enabled": bool(s["defaults"]) and ov.get("enabled", True) is not False,
                    "default_severity": d["severity"]})
    out += [{**r, "builtin": False} for r in s["rules"]]
    return out


# --------------------------------------------------------------------------- matching
def _norm(text: str) -> str:
    return re.sub(r"[\s\-‐-―]+", " ", str(text or "").lower()).strip()


def _word_rx(w: str) -> str:
    """Whole words; spaces and hyphens between them may be spaces, hyphens or nothing ("Paw-Patrol", "PawPatrol")."""
    parts = [re.escape(p) for p in re.split(r"[\s\-]+", w.strip()) if p]
    return r"[\s\-]*".join(parts)


_rx_cache: dict[tuple, object] = {}
_alerted: set[tuple] = set()


def compile_rule(r: dict):
    """The rule's compiled regex, or None. Custom rules use the `regex` package (with its time limit) when it's
    installed. Raises re.error for a rule that doesn't compile."""
    joined = _joined(r.get("words", []), r.get("patterns", []))
    if not joined:
        return None
    timed = _regex is not None and not r.get("builtin", False)
    key = (joined, timed)
    rx = _rx_cache.get(key)
    if rx is None:
        if len(_rx_cache) > 500:
            _rx_cache.clear()
        if timed:   # the same rules with or without the regex package: it accepts some patterns re refuses
            re.compile(joined, re.I)   # (a repeated group name), so re decides what compiles
        rx = _rx_cache[key] = (_regex.compile(joined, _regex.I | _regex.V0) if timed else re.compile(joined, re.I))
    return rx


_later: list[tuple] = []     # alerts raised in a worker thread (the Gallery scan), posted from the event loop


def _alert(org, r: dict, why: str) -> None:
    """One feed alert per broken rule per run: the rule is skipped, the write goes ahead."""
    key = (str(getattr(org, "root", "")), r.get("name"))
    if key in _alerted:
        return
    _alerted.add(key)
    text = f"Guardrail rule \"{r.get('name')}\" was skipped: {why}. Fix or delete it in Brain > Guardrails."
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        if threading.current_thread() is not threading.main_thread():   # a worker thread: post it from the loop later
            _later.append((org, text))
            return
    try:
        org._feed("alert", text, from_id="system")
    except Exception as e:   # noqa: BLE001
        errorlog.note("posting a guardrail alert", e)


def flush_alerts() -> None:
    """Post alerts that were raised off the event loop."""
    while _later:
        org, text = _later.pop(0)
        try:
            org._feed("alert", text, from_id="system")
        except Exception as e:   # noqa: BLE001
            errorlog.note("posting a guardrail alert", e)


def _finditer(rx, text: str):
    if _regex is not None and isinstance(rx, _regex.Pattern):
        return rx.finditer(text, timeout=SCAN_TIMEOUT_S)
    return rx.finditer(text)


@functools.lru_cache(maxsize=2000)
def _glob_rx(g: str) -> re.Pattern:
    g = g.replace("\\", "/").strip()
    if g.startswith("./"):
        g = g[2:]
    out, i = "", 0
    while i < len(g):
        if g.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif g.startswith("**", i):
            out, i = out + ".*", i + 2
        elif g[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif g[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(g[i]), i + 1
    return re.compile(out + r"\Z", re.I)


def path_matches(rel: str, globs: list[str]) -> bool:
    """A glob with a "/" is matched against the whole workspace path; one without (listing*, *.html) against the file
    name, like .gitignore. Code files only when a glob names their extension."""
    rel = str(rel or "").replace("\\", "/").lstrip("/")
    parts = rel.split("/")
    name = parts[-1]
    if not name or any(p.lower() in SKIP_DIRS for p in parts[:-1]) or name.lower() in SKIP_NAMES:
        return False
    ext = Path(name).suffix.lower()
    if ext not in TEXT_EXTS and ext != ".pdf":
        if ext not in CODE_EXTS or not any(g.lower().endswith(ext) for g in globs):
            return False
    return any(_glob_rx(g).match(rel if "/" in g else name) for g in globs)


def applies(org, rel: str, s: dict | None = None) -> bool:
    """Whether any enabled rule looks at this file."""
    return any(r["enabled"] and path_matches(rel, r["globs"]) for r in rules(org, s))


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")
_PHONE = re.compile(r"\+?\d[\d\s().-]{6,}\d")


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s)


def allow_list(org, s: dict | None = None) -> tuple[list[str], list[str]]:
    """(the boss's allow-list, what's allowed automatically: the business's name and the contact details in its Brain)."""
    s = s or load(org)
    auto = []
    name = _one_line(getattr(org, "company_name", ""), 120)
    if name:
        auto.append(name)
    for c in getattr(org, "brain", None) or []:
        if c.get("status", "active") == "suggested":
            continue
        text = str(c.get("text") or "")
        auto += _EMAIL.findall(text)
        auto += [m.strip() for m in _PHONE.findall(text) if len(_digits(m)) >= 7]
    return list(s["allow"]), [a for a in dict.fromkeys(auto) if a]


def scan_text(org, rel: str, text: str, s: dict | None = None, only: str = "") -> list[dict]:
    """Findings for this file's text: [{rule, severity, match, line, why, path, count}], block first. Only rules whose
    globs match the path; allowed words and the business's own contact details are skipped. only: "block" or "warn".
    A rule that won't compile or runs out of time is skipped (with one alert), never raised."""
    s = s or load(org)
    text = str(text or "")[:MAX_TEXT]
    active = [r for r in rules(org, s) if r["enabled"] and (not only or r["severity"] == only)
              and path_matches(rel, r["globs"])]
    if not active or not text.strip():
        return []
    allow, auto = allow_list(org, s)
    allowed_words = allow + auto
    spans = []
    for w in allowed_words:
        try:
            spans += [m.span() for m in re.finditer(r"(?<!\w)" + _word_rx(w) + r"(?!\w)", text, re.I)]
        except re.error:
            continue
    norm_allowed = {_norm(w) for w in allowed_words}
    digit_allowed = {_digits(w) for w in allowed_words if len(_digits(w)) >= 7}
    found: dict[tuple, dict] = {}
    claimed: list[tuple[int, int]] = []     # text already flagged: a block rule wins over a warn rule on the same words
    for r in sorted(active, key=lambda r: r["severity"] != "block"):
        try:
            rx = compile_rule(r)
        except Exception as e:   # noqa: BLE001 - re.error, or the regex package's own error
            _alert(org, r, f"its regex doesn't compile ({e})")
            continue
        if rx is None:
            continue
        try:
            for i, m in enumerate(_finditer(rx, text)):
                if i >= 2000:        # enough to report; a file full of one word needn't be counted to the end
                    break
                a, b = m.span()
                hit = m.group(0)
                if any(x <= a and b <= y for x, y in spans) or _norm(hit) in norm_allowed:
                    continue
                if any(a < y and x < b for x, y in claimed):
                    continue
                if len(claimed) < 2000:
                    claimed.append((a, b))
                d = _digits(hit)
                if len(d) >= 7 and any(d == x or d.endswith(x) or x.endswith(d) for x in digit_allowed):
                    continue
                key = (r["name"], _norm(hit))
                if key in found:
                    found[key]["count"] += 1
                    continue
                found[key] = {"rule": r["name"], "severity": r["severity"], "match": " ".join(hit.split())[:80],
                              "line": text.count("\n", 0, a) + 1, "why": r["why"], "path": rel, "count": 1}
                if len(found) >= MAX_FINDINGS:
                    break
        except TimeoutError:
            _alert(org, r, f"it took over {SCAN_TIMEOUT_S:g}s on {rel}")
        except Exception as e:   # noqa: BLE001 - a broken rule never breaks a write
            _alert(org, r, f"it failed on {rel} ({type(e).__name__})")
    return sorted(found.values(), key=lambda f: (f["severity"] != "block", f["line"]))


def new_findings(before: list[dict], after: list[dict]) -> list[dict]:
    """Findings in `after` that weren't in `before` (text that was already there isn't blamed on this write or task)."""
    old = {(f["rule"], _norm(f["match"])): f["count"] for f in before}
    return [f for f in after if f["count"] > old.get((f["rule"], _norm(f["match"])), 0)]


def describe(f: dict, why: bool = True) -> str:
    where = f"{f['path']} line {f['line']}" if f.get("path") else f"line {f['line']}"
    more = f" ({f['count']}x)" if f.get("count", 1) > 1 else ""
    return f"'{f['match']}'{more} in {where} [{f['rule']}]" + (f": {f['why']}" if why else "")


def capped(lines: list[str], n: int = NOTE_ROWS) -> list[str]:
    """At most n lines, then "+N more"."""
    return lines[:n] + ([f"- +{len(lines) - n} more"] if len(lines) > n else [])


def note(findings: list[dict], blocked: bool = False) -> str:
    """What the agent is told after write_file / edit_file: about NOTE_ROWS findings, each rule's why once."""
    if not findings:
        return ""
    lines, whys = [], {}
    for f in findings:
        lines.append(f"- {describe(f, why=False)}")
        whys.setdefault(f["rule"], f["why"])
    shown = {f["rule"] for f in findings[:NOTE_ROWS]}
    why = "\n".join(f"Why [{k}]: {v}." for k, v in whys.items() if k in shown)
    body = "\n".join(capped(lines)) + "\n" + why
    if blocked:
        return ("Guardrail: not written, because it adds text the boss blocks in customer-facing files:\n" + body
                + "\nRewrite it without these words. If it really must stay (the boss licensed it, or it's the "
                "business's own name), a leader can ask the boss for an exception with ask_boss "
                "(guardrail_exception: the exact words); workers ask their manager.")
    return ("Guardrail notes (written, but check these):\n" + body
            + "\nRewrite unless the boss allowed it. A false alarm (the insect, not the brand)? Leave it.")


# --------------------------------------------------------------------------- whole files (done-check, Gallery)
_cache: dict[tuple, list[dict]] = {}


def _sig(org, s: dict) -> str:
    allow, auto = allow_list(org, s)
    return hashlib.sha1(json.dumps([rules(org, s), allow, auto], sort_keys=True, default=str).encode()).hexdigest()[:16]


def pdf_text(p: Path) -> str:
    """The text of a PDF when pypdf is installed (optional); "" otherwise, and for very large files."""
    try:
        from pypdf import PdfReader   # optional
    except ImportError:
        return ""
    try:
        if p.stat().st_size > PDF_MAX_BYTES:
            return ""
        reader = PdfReader(str(p))
        return "\n".join((pg.extract_text() or "") for pg in reader.pages[:PDF_PAGES])
    except Exception as e:   # noqa: BLE001 - a broken PDF just isn't scanned
        errorlog.note("scanning a PDF", e)
        return ""


def _read(p: Path) -> str:
    try:
        return p.read_text(encoding="utf-8", errors="replace")[:MAX_TEXT]
    except OSError:
        return ""


def file_findings(org, rel: str, s: dict | None = None, cached_only: bool = False) -> list[dict]:
    """Findings for a workspace file as it is on disk now. Cached by size, time and settings. cached_only: don't read
    or parse anything new (for a listing that has run out of time); [] when not cached."""
    s = s or load(org)
    rel = str(rel or "").replace("\\", "/")
    if not applies(org, rel, s):
        return []
    p = Path(org.root) / rel
    try:
        st = p.stat()
        if not p.is_file():
            return []
    except OSError:
        return []
    key = (str(org.root), rel, st.st_mtime_ns, st.st_size, _sig(org, s))
    if key in _cache or cached_only:
        return _cache.get(key, [])
    text = pdf_text(p) if p.suffix.lower() == ".pdf" else _read(p)
    out = scan_text(org, rel, text, s)
    if len(_cache) > 4000:
        _cache.clear()
    _cache[key] = out
    return out


def _is_link(p: Path) -> bool:
    from .search import _is_link as link
    return link(p)


def walk_customer_files(org, s: dict, deadline: float | None = None, state: dict | None = None):
    """(rel, path, stat) for customer-facing files in the workspace: never follows a symlink or junction, never leaves
    the workspace, skips SKIP_DIRS, stops after WALK_FILES files or at the deadline (then state["cut"] is True)."""
    base = Path(org.root).resolve()
    seen = 0
    state = state if state is not None else {}
    globs = {tuple(r["globs"]) for r in rules(org, s) if r["enabled"]}      # as applies(), worked out once
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        d = Path(dirpath)
        here = d.relative_to(base).as_posix()
        dirnames[:] = sorted(n for n in dirnames if n.lower().rstrip(". ") not in SKIP_DIRS and not _is_link(d / n))
        for name in sorted(filenames):
            if deadline and time.monotonic() > deadline:
                state["cut"] = True
                return
            p = d / name
            rel = name if here == "." else f"{here}/{name}"
            if not any(path_matches(rel, g) for g in globs) or _is_link(p):
                continue
            seen += 1                          # only customer-facing files count toward the cap
            if seen > WALK_FILES:
                state["cut"] = True
                return
            try:
                st = p.stat()
                if not p.resolve().is_relative_to(base):
                    continue
            except OSError:
                continue
            yield rel, p, st


# --------------------------------------------------------------------------- what a task changed
def _guard_dir(org) -> Path:
    return Path(org.meta) / "guard"


def _task_file(org, kind: str, task_id: str) -> Path:
    return _guard_dir(org) / f"{kind}_{re.sub(r'[^A-Za-z0-9_-]', '_', str(task_id))[:80]}.json"


def _load_json(p: Path) -> dict | None:
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _save_json(p: Path, d: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(d), encoding="utf-8")
    os.replace(tmp, p)


def note_pre_image(org, task_id: str | None, rel: str, before: str | None) -> None:
    """The first time a task writes a customer-facing file through the tools: keep the file's text before (None: it
    didn't exist), so the task is only answerable for what it added."""
    if not task_id:
        return
    p = _task_file(org, "pre", task_id)
    d = _load_json(p) or {}
    if rel in d:
        return
    d[rel] = None if before is None else before[:MAX_TEXT]
    _save_json(p, d)


def snapshot_start(org, t) -> None:
    """When a worker starts a task (first time only): size, time, hash and (small files) text of every customer-facing
    file, so files written outside the tools (Claude Code, shell) can be compared at the end."""
    p = _task_file(org, "start", t.id)
    if p.exists():
        return
    s = load(org)
    files, total, state = {}, 0, {}
    deadline = time.monotonic() + CHECK_BUDGET_S
    for rel, fp, st in walk_customer_files(org, s, deadline, state):
        entry = {"mtime": st.st_mtime_ns, "size": st.st_size, "sha": None, "text": None}
        if st.st_size <= SNAP_FILE_TEXT and total + st.st_size <= SNAP_TOTAL_TEXT and fp.suffix.lower() != ".pdf":
            try:
                raw = fp.read_bytes()
                entry["sha"] = hashlib.sha1(raw).hexdigest()
                entry["text"] = raw.decode("utf-8", errors="replace")
                total += len(raw)
            except OSError:
                pass
        files[rel] = entry
    _save_json(p, {"ts": time.time(), "complete": not state.get("cut"), "files": files})
    _prune(org)


def _prune(org, days: float = 14) -> None:
    cutoff = time.time() - days * 86400
    try:
        for f in _guard_dir(org).glob("*.json"):
            if f.stat().st_mtime < cutoff:
                f.unlink()
    except OSError:
        pass


def forget(org, task_id: str) -> None:
    """The task is closed: drop its snapshot and pre-images."""
    for kind in ("pre", "start"):
        try:
            _task_file(org, kind, task_id).unlink()
        except OSError:
            pass


def _others_may_have_touched(org, t, since: float) -> bool:
    """Another worker's task was running at some point since this one started (so it may have changed the files)."""
    for u in org.tasks.values():
        if u.id == t.id:
            continue
        a = org.agents.get(u.assignee_id or "")
        if not a or a.kind != "worker":
            continue
        if u.status == "in_progress":
            return True
        ran = u.status in ("done", "failed", "cancelled", "blocked") or (
            u.status == "queued" and (u.bounces or u.guard_bounced or u.restarts))   # sent back: it had been working
        if ran and u.updated_ts >= since:
            return True
    return False


def _row(f: dict, sure: bool) -> dict:
    tail = "" if sure else " (changed while other work was going on, so not sent back)"
    return {"check": {"guardrail": f["rule"], "path": f["path"]}, "label": f"Guardrail: {f['rule']} in {f['path']}",
            "ok": False, "skipped": False, "guardrail": True, "severity": f["severity"],
            "detail": f"line {f['line']}: '{f['match']}' ({f['severity']}){tail}"}


def task_check(org, t) -> tuple[list[dict], list[dict]]:
    """(send back, tell the leader): guardrail findings in text the task ADDED to customer-facing files.
    Send back: block findings the task surely wrote (through the tools, or with no other worker busy meanwhile).
    Tell the leader: warn findings, and block findings that can't be pinned on this task."""
    s = load(org)
    deadline = time.monotonic() + CHECK_BUDGET_S
    bounce, report = [], []

    def add(findings, sure: bool):
        for f in findings:
            (bounce if sure and f["severity"] == "block" else report).append(_row(f, sure or f["severity"] != "block"))

    pre = _load_json(_task_file(org, "pre", t.id)) or {}
    root = Path(org.root)
    start = _load_json(_task_file(org, "start", t.id))
    since = float(start["ts"]) if start else float(t.created_ts or 0)
    busy = _others_may_have_touched(org, t, since)
    claimed = {x["path"] for x in org.artifacts
               if x.get("task_id") and x.get("task_id") != t.id and float(x.get("ts") or 0) >= since}
    for rel, before in pre.items():           # written through write_file / edit_file
        if not applies(org, rel, s) or time.monotonic() > deadline:
            continue
        p = root / rel
        if not p.is_file() or _is_link(p) or p.suffix.lower() == ".pdf":
            continue
        # Someone else (another worker, Claude Code, the boss) may also have changed it since: report, don't bounce.
        add(new_findings(scan_text(org, rel, before or "", s), scan_text(org, rel, _read(p), s)),
            not busy and rel not in claimed)

    a = org.agents.get(t.assignee_id or "")
    if a and a.kind == "worker":               # written some other way (Claude Code, a shell command)
        snap = (start or {}).get("files") or {}
        walk_state: dict = {}
        for rel, p, st in walk_customer_files(org, s, deadline, walk_state):
            if rel in pre or p.suffix.lower() == ".pdf" or st.st_size > 4 * MAX_TEXT:
                continue
            old = snap.get(rel)
            if old and old.get("mtime") == st.st_mtime_ns and old.get("size") == st.st_size:
                continue
            if not start and st.st_mtime < since:
                continue
            try:
                raw = p.read_bytes()
            except OSError:
                continue
            if old and old.get("sha") and hashlib.sha1(raw).hexdigest() == old["sha"]:
                continue                       # touched, not changed
            raw_text = raw.decode("utf-8", errors="replace")[:MAX_TEXT]
            if start and old is None and start.get("complete", True):
                before = ""                    # a new file since the task started
            else:
                before = old.get("text") if old else None
            now = scan_text(org, rel, raw_text, s)
            found = now if before is None else new_findings(scan_text(org, rel, before, s), now)
            add(found, sure=before is not None and start is not None and not busy and rel not in claimed)
            if len(bounce) + len(report) >= MAX_FINDINGS:
                break
        if walk_state.get("cut"):
            report.append(_row({"rule": "check incomplete", "path": "the workspace", "line": 0, "severity": "warn",
                                "match": "it's large, so not every customer-facing file was checked"}, True))
    return bounce[:MAX_FINDINGS], report[:MAX_FINDINGS]


# --------------------------------------------------------------------------- the boss's controls
def view(org) -> dict:
    s = load(org)
    allow, auto = allow_list(org, s)
    pending = [{"question_id": k, **v} for k, v in s["pending"].items()
               if (q := org.questions.get(k)) is not None and q.status == "open"]
    return {"defaults": s["defaults"], "rules": rules(org, s), "allow": allow, "auto_allow": auto,
            "default_globs": DEFAULT_GLOBS, "severities": list(SEVERITIES), "pending": pending}


def _find(rs: list[dict], name: str) -> dict:
    n = _one_line(name, 60).lower()
    for r in rs:
        if r["name"].lower() == n:
            return r
    raise GuardrailError(f"No guardrail rule {name!r}.")


def add_rule(org, by: str = "human", probe: bool = True, **fields) -> dict:
    s = load(org)
    r = clean_rule(fields, probe=probe)
    if any(x["name"].lower() == r["name"].lower() for x in rules(org, s)):
        raise GuardrailError(f"There's already a rule called {r['name']!r}.")
    if len(s["rules"]) >= MAX_RULES:
        raise GuardrailError(f"At most {MAX_RULES} rules of your own.")
    s["rules"].append(r)
    save(org, s)
    org.audit(by, "guardrail_add", None, {"title": r["name"], "severity": r["severity"],
                                          "words": r["words"][:20], "patterns": r["patterns"][:5]})
    return {**r, "builtin": False}


def update_rule(org, name: str, by: str = "human", severity: str | None = None, enabled: bool | None = None,
                words=None, patterns=None, globs=None, why: str | None = None, probe: bool = True) -> dict:
    """Change a rule. Built-in rules: only warn/block and on/off. The boss's own rules: anything."""
    s = load(org)
    r = _find(rules(org, s), name)
    if severity is not None and str(severity).lower() not in SEVERITIES:
        raise GuardrailError("severity is warn or block.")
    changes = {}
    if r["builtin"]:
        if any(v is not None for v in (words, patterns, globs, why)):
            raise GuardrailError("A built-in rule's words can't be changed: switch it off and add your own instead.")
        ov = s["overrides"].setdefault(r["name"], {})
        if severity is not None:
            ov["severity"] = changes["severity"] = str(severity).lower()
        if enabled is not None:
            ov["enabled"] = changes["enabled"] = bool(enabled)
            if enabled and not s["defaults"]:
                s["defaults"] = True       # switching one default on turns the defaults back on
                for other in DEFAULT_NAMES:
                    if other != r["name"]:
                        s["overrides"].setdefault(other, {})["enabled"] = False
    else:
        cur = next(x for x in s["rules"] if x["name"] == r["name"])
        new = clean_rule({**cur, **{k: v for k, v in {"severity": severity, "enabled": enabled, "words": words,
                                                          "patterns": patterns, "globs": globs, "why": why}.items()
                                    if v is not None}}, probe=probe and patterns is not None)
        changes = {k: new[k] for k in new if new[k] != cur.get(k)}
        cur.update(new)
    save(org, s)
    how = ", ".join([*([f"now {changes['severity']}"] if "severity" in changes else []),
                     *([("switched on" if changes["enabled"] else "switched off")] if "enabled" in changes else []),
                     *([f"{k} changed" for k in ("words", "patterns", "globs", "why") if k in changes])])
    org.audit(by, "guardrail_edit", None, {"title": r["name"], "how": how or "no change",
                                           **{k: v for k, v in changes.items() if k in ("severity", "enabled")}})
    return _find(rules(org), r["name"])


def delete_rule(org, name: str, by: str = "human") -> None:
    s = load(org)
    r = _find(rules(org, s), name)
    if r["builtin"]:
        raise GuardrailError("Built-in rules can't be deleted: switch them off instead.")
    s["rules"] = [x for x in s["rules"] if x["name"] != r["name"]]
    save(org, s)
    org.audit(by, "guardrail_delete", None, {"title": r["name"]})


def set_defaults(org, on: bool, by: str = "human") -> dict:
    s = load(org)
    s["defaults"] = bool(on)
    if on:      # back on: all of them, as they came
        s["overrides"] = {k: {kk: vv for kk, vv in v.items() if kk != "enabled"} for k, v in s["overrides"].items()}
    save(org, s)
    org.audit(by, "guardrail_defaults", None, {"title": "built-in rules " + ("on" if on else "off")})
    return view(org)


def allow(org, word: str, by: str = "human", why: str = "") -> list[str]:
    w = _one_line(word, 120)
    if not w:
        raise GuardrailError("Type the word or phrase to allow.")
    s = load(org)
    if _norm(w) not in {_norm(x) for x in s["allow"]}:
        if len(s["allow"]) >= MAX_ALLOW:
            raise GuardrailError(f"The allow-list is full ({MAX_ALLOW} words): remove some first.")
        s["allow"].append(w)
        save(org, s)
        org.audit(by, "guardrail_allow", None, {"title": w, **({"reason": why} if why else {})})
    return s["allow"]


def unallow(org, word: str, by: str = "human") -> list[str]:
    s = load(org)
    keep = [x for x in s["allow"] if _norm(x) != _norm(word)]
    if len(keep) == len(s["allow"]):
        raise GuardrailError(f"{word!r} isn't on the allow-list.")
    s["allow"] = keep
    save(org, s)
    org.audit(by, "guardrail_unallow", None, {"title": _one_line(word, 120)})
    return keep


# --------------------------------------------------------------------------- exceptions: a leader asks the boss
EXCEPTION = {"A": "Allow (adds it to this business's allow-list)", "B": "Keep blocked"}


def ask_exception(org, from_id: str, word: str, question: str = ""):
    """A one-tap question to the boss: allow these words in this business's customer-facing files? An open question
    for the same words is returned instead of asking again."""
    w = _one_line(word, 120)
    if not w:
        raise GuardrailError("guardrail_exception: give the exact words to allow.")
    allow_now, _ = allow_list(org)
    if _norm(w) in {_norm(x) for x in allow_now}:
        raise GuardrailError(f"'{w}' is already allowed in this business.")
    s = load(org)
    for qid, p in s["pending"].items():
        q = org.questions.get(qid)
        if q is not None and q.status == "open" and _norm(p.get("word", "")) == _norm(w):
            return q
    hits = []
    for r in rules(org, s):
        try:
            rx = compile_rule(r) if r["enabled"] else None
            if rx is not None and rx.search(w):
                hits.append(r["name"])
        except Exception as e:   # noqa: BLE001
            errorlog.note("matching a guardrail rule", e)
            continue
    why = f" (caught by: {', '.join(hits)})" if hits else ""
    asker = org.agents.get(from_id)
    who = f"{asker.name} ({asker.title})" if asker else "Your team"
    reason = " ".join(str(question or "").split())
    text = "\n".join([f"Guardrail exception: {who} asks to use \"{w}\" in this business's customer-facing files{why}.",
                      *([f"Why: {reason}"] if reason else []),
                      *(f"{k}) {label}" for k, label in EXCEPTION.items())])
    q = org.ask(from_id, text, to_id="human", fixed=True)
    s = load(org)
    s["pending"] = {k: v for k, v in s["pending"].items()
                    if (x := org.questions.get(k)) is not None and x.status == "open"}   # drop stale ones
    s["pending"][q.id] = {"word": w, "agent_id": from_id, "ts": time.time()}
    save(org, s)
    return q


def on_answer(org, q) -> bool:
    """The boss answered an exception question: A) Allow adds the word to the allow-list. True when handled. The asker
    always hears back, even when the allow-list is full."""
    s = load(org)
    p = s["pending"].get(q.id)
    if not p:
        return False
    from .tools.approval import verdict
    ok = verdict(q.answer, EXCEPTION) != "deny"
    word = p.get("word", "")
    if ok:
        try:
            allow(org, word, by="human", why=f"exception asked in {q.id}")
            text = f"The boss allowed \"{word}\" ({q.id}): it's on this business's allow-list now, so you can use it."
            feed = f"Guardrail exception for \"{word}\": allowed."
        except OrgError as e:
            ok = False
            text = (f"The boss said yes to \"{word}\" ({q.id}), but it couldn't be added: {e} Keep it out for now; "
                    "the boss has been told.")
            feed = f"Guardrail exception for \"{word}\" couldn't be added: {e}"
            org._feed("alert", feed, from_id="system")
            feed = ""
    else:
        text = f"The boss kept \"{word}\" blocked ({q.id}): rewrite without it. Their answer: {q.answer[:300]}"
        feed = f"Guardrail exception for \"{word}\": kept blocked."
    s = load(org)
    s["pending"].pop(q.id, None)
    save(org, s)
    if feed:
        org._feed("system", feed, from_id="system")
    if p.get("agent_id") in org.agents:
        org.notify(p["agent_id"], {"kind": "answer", "ref": q.id, "text": text})
    return True
