"""Output guardrails: catch risky words in customer-facing files before they ship.

What they catch (the built-in defaults; the boss can switch them off, change warn/block, or add their own):
  - trademarked characters, toys and brands in product text (Disney, Paw Patrol, LEGO, CAT®, John Deere, ...)
  - other companies' brand names (Nvidia, Topaz, Adobe, ...): a note, since saying what works with what can be fine
  - claims that need proof ("guaranteed", "100% satisfaction", "best in the world") and medical claims ("FDA", "cures")
  - personal data: phone numbers, emails and street addresses, other than the business's own
  - placeholders left in: [PHONE NUMBER], TODO, lorem ipsum, XXX

Each rule has a name, plain words and/or a regex, the file globs it applies to (default: customer-facing files such as
site/**, storefront/**, listing*, *.html), a severity (warn: a note in the tool result; block: the write is refused)
and a why. Matching is whole-word and case-insensitive; a regex can use (?-i:...) for a case-sensitive part. Code files
(.py, .js, .ps1, ...) are never scanned unless a rule's glob names that extension.

Each business keeps its own settings in .workforce/guardrails.yaml: the defaults on or off, changes to the defaults,
its own rules, and an allow-list (the business's own name is always allowed, and so are emails and phone numbers that
appear in its Brain facts: those are its own contact details).

Where they run:
  - write_file / edit_file (tools/workspace.py): warn adds a note to the result, block refuses the write.
  - Org.complete: a task that touched customer-facing files and has findings is sent back once.
  - the Gallery: outputs with findings show a ⚠ badge and the findings; Approve asks "approve anyway?".
A leader can ask the boss for an exception (ask_boss with guardrail_exception): "A) Allow" adds it to the allow-list.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path

import yaml

from .models import OrgError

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
SKIP_DIRS = {".git", ".workforce", "node_modules", "__pycache__", ".venv", "venv", ".claude", ".next", ".cache"}
MAX_TEXT = 2_000_000          # characters scanned per file
MAX_FINDINGS = 25
MAX_RULES = 100
MAX_WORDS = 200
MAX_ALLOW = 300
PDF_PAGES = 60

# --------------------------------------------------------------------------- built-in rules
_BLOCK_TM_WHY = ("a trademarked character, toy or brand. Using it in a product, title or listing can get it taken down "
                 "(Etsy IP reports) or bring a legal claim")
_WARN_TM_WHY = ("another company's brand name. Saying what works with what can be fine, but not in a product name or "
                "title, and not in a comparison you can't prove")
DEFAULT_RULES: list[dict] = [
    {"name": "Trademarked characters and toys", "severity": "block", "why": _BLOCK_TM_WHY,
     "words": ["Disney", "Pixar", "Paw Patrol", "Thomas the Tank Engine", "Thomas & Friends", "LEGO", "Duplo",
               "Hot Wheels", "Matchbox cars", "Peppa Pig", "Bluey", "Pokemon", "Pokémon", "Pikachu", "Hello Kitty",
               "Barbie", "Minecraft", "Roblox", "Fortnite", "Sesame Street", "Star Wars", "Harry Potter",
               "Mickey Mouse", "Minnie Mouse", "Spider-Man", "Spiderman", "Batman", "Superman", "Avengers",
               "Sonic the Hedgehog", "Super Mario", "Nintendo", "Fisher-Price", "Play-Doh", "Cocomelon", "Blippi",
               "My Little Pony", "Care Bears", "Teenage Mutant Ninja Turtles", "Transformers", "Tonka", "Mattel",
               "Hasbro", "Dreamworks", "Shrek", "Minions", "Bob the Builder", "Fireman Sam", "PJ Masks",
               "John Deere"],
     # "Marvel" the brand, not "marvel at"; CAT the brand only as "CAT®" (never the animal).
     "patterns": [r"(?-i:Marvel)(?!\s+at\b)", r"(?-i:CAT)\s*(?:®|\(R\))", r"Caterpillar\s*(?:®|™|\(R\))",
                  r"(?-i:Caterpillar)\s+(?:Inc\b|excavators?|bulldozers?|diggers?|dozers?|loaders?|dump\s+trucks?"
                  r"|tractors?|equipment|machines?|machinery)"]},
    {"name": "Other companies' brands", "severity": "warn", "why": _WARN_TM_WHY,
     "words": ["Nvidia", "GeForce", "Adobe", "Photoshop", "Lightroom", "iPhone", "iPad", "MacBook", "Netflix",
               "Crayola", "Sharpie", "Prismacolor", "Faber-Castell", "Cricut", "Canva", "Midjourney", "ChatGPT",
               "OpenAI", "Gigapixel"],
     # The gemstone (topaz) and the insect (caterpillar) are fine in lower case; the brands are capitalised.
     "patterns": [r"(?-i:Topaz)", r"(?-i:Caterpillar)"]},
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
    """This business's settings. A missing or broken file means: defaults on, nothing else."""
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
            s["rules"].append(clean_rule(r))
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


def clean_rule(r: dict) -> dict:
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


_rx_cache: dict[tuple, re.Pattern] = {}


def compile_rule(r: dict) -> re.Pattern | None:
    words = sorted((w for w in r.get("words", []) if w.strip()), key=len, reverse=True)   # "FDA approved" before "FDA"
    alts = [_word_rx(w) for w in words] + [p for p in r.get("patterns", []) if p]
    if not alts:
        return None
    key = tuple(alts)
    rx = _rx_cache.get(key)
    if rx is None:
        if len(_rx_cache) > 500:
            _rx_cache.clear()
        rx = _rx_cache[key] = re.compile(r"(?<!\w)(?:" + "|".join(f"(?:{a})" for a in alts) + r")(?!\w)", re.I)
    return rx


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
    if not name or any(p in SKIP_DIRS for p in parts[:-1]) or name.lower() in SKIP_NAMES:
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
    globs match the path; allowed words and the business's own contact details are skipped. only: "block" or "warn"."""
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
        rx = compile_rule(r)
        if rx is None:
            continue
        for i, m in enumerate(rx.finditer(text)):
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
    return sorted(found.values(), key=lambda f: (f["severity"] != "block", f["line"]))


def new_findings(before: list[dict], after: list[dict]) -> list[dict]:
    """Findings in `after` that weren't in `before` (an edit that leaves old text alone isn't blamed for it)."""
    old = {(f["rule"], _norm(f["match"])): f["count"] for f in before}
    return [f for f in after if f["count"] > old.get((f["rule"], _norm(f["match"])), 0)]


def describe(f: dict) -> str:
    where = f"{f['path']} line {f['line']}" if f.get("path") else f"line {f['line']}"
    more = f" ({f['count']}x)" if f.get("count", 1) > 1 else ""
    return f"'{f['match']}'{more} in {where} [{f['rule']}]: {f['why']}"


def note(findings: list[dict], blocked: bool = False) -> str:
    """What the agent is told after write_file / edit_file."""
    if not findings:
        return ""
    lines = [f"- {describe(f)}" for f in findings[:10]] + ([f"- ...and {len(findings) - 10} more"] if len(findings) > 10 else [])
    if blocked:
        return ("Guardrail: not written, because it contains text the boss blocks in customer-facing files:\n"
                + "\n".join(lines) + "\nRewrite it without these words. If it really must stay (the boss licensed it, "
                "or it's the business's own name), a leader can ask the boss for an exception with ask_boss "
                "(guardrail_exception: the exact words); workers ask their manager.")
    return ("Guardrail notes (written, but check these):\n" + "\n".join(lines)
            + "\nRewrite unless the boss allowed it. A false alarm (the insect, not the brand)? Leave it.")


# --------------------------------------------------------------------------- whole files (done-check, Gallery)
_cache: dict[tuple, list[dict]] = {}


def _sig(org, s: dict) -> str:
    allow, auto = allow_list(org, s)
    return hashlib.sha1(json.dumps([rules(org, s), allow, auto], sort_keys=True, default=str).encode()).hexdigest()[:16]


def pdf_text(p: Path) -> str:
    """The text of a PDF when pypdf is installed (optional); "" otherwise."""
    try:
        from pypdf import PdfReader   # optional
    except ImportError:
        return ""
    try:
        reader = PdfReader(str(p))
        return "\n".join((pg.extract_text() or "") for pg in reader.pages[:PDF_PAGES])
    except Exception:   # noqa: BLE001 - a broken PDF just isn't scanned
        return ""


def file_findings(org, rel: str, s: dict | None = None) -> list[dict]:
    """Findings for a workspace file as it is on disk now. Cached by size, time and settings."""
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
    if key in _cache:
        return _cache[key]
    try:
        text = pdf_text(p) if p.suffix.lower() == ".pdf" else p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    out = scan_text(org, rel, text, s)
    if len(_cache) > 4000:
        _cache.clear()
    _cache[key] = out
    return out


def task_files(org, t) -> list[str]:
    """Customer-facing files a task touched: outputs recorded for it, and (for a worker's task) files under the rules'
    globs changed since the task was made that no other task's output claims (Claude Code and shell write directly)."""
    s = load(org)
    mine = [a["path"] for a in org.artifacts if a.get("task_id") == t.id]
    others = {a["path"] for a in org.artifacts if a.get("task_id") and a.get("task_id") != t.id}
    out = [p for p in dict.fromkeys(mine) if applies(org, p, s)]
    a = org.agents.get(t.assignee_id or "")
    if a and a.kind == "worker":
        root = Path(org.root)
        since = float(t.created_ts or 0) - 1
        seen = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for f in filenames:
                seen += 1
                if seen > 20000:
                    return out
                fp = os.path.join(dirpath, f)
                rel = os.path.relpath(fp, root).replace("\\", "/")
                if rel in out or rel in others or not applies(org, rel, s):
                    continue
                try:
                    if os.path.getmtime(fp) >= since:
                        out.append(rel)
                except OSError:
                    continue
    return out[:200]


def task_check(org, t) -> list[dict]:
    """Done-check results (donechecks' shape) for the guardrail findings in the files a task touched."""
    s = load(org)
    out = []
    for rel in task_files(org, t):
        for f in file_findings(org, rel, s):
            out.append({"check": {"guardrail": f["rule"], "path": rel}, "label": f"Guardrail: {f['rule']} in {rel}",
                        "ok": False, "skipped": False, "guardrail": True,
                        "detail": f"line {f['line']}: '{f['match']}' ({f['severity']}): {f['why']}"})
            if len(out) >= MAX_FINDINGS:
                return out
    return out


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


def add_rule(org, by: str = "human", **fields) -> dict:
    s = load(org)
    r = clean_rule(fields)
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
                words=None, patterns=None, globs=None, why: str | None = None) -> dict:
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
                                    if v is not None}})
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
            raise GuardrailError(f"At most {MAX_ALLOW} allowed words.")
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
def ask_exception(org, from_id: str, word: str, question: str = ""):
    """A one-tap question to the boss: allow these words in this business's customer-facing files?"""
    w = _one_line(word, 120)
    if not w:
        raise GuardrailError("guardrail_exception: give the exact words to allow.")
    allow_now, _ = allow_list(org)
    if _norm(w) in {_norm(x) for x in allow_now}:
        raise GuardrailError(f"'{w}' is already allowed in this business.")
    hits = [r["name"] for r in rules(org) if r["enabled"] and (rx := compile_rule(r)) and rx.search(w)]
    why = f" (caught by: {', '.join(hits)})" if hits else ""
    asker = org.agents.get(from_id)
    who = f"{asker.name} ({asker.title})" if asker else "Your team"
    reason = " ".join(str(question or "").split())[:600]
    text = "\n".join([f"Guardrail exception: {who} asks to use \"{w}\" in this business's customer-facing files{why}.",
                      *([f"Why: {reason}"] if reason else []),
                      "A) Allow (adds it to this business's allow-list)", "B) Keep blocked"])
    q = org.ask(from_id, text, to_id="human")
    s = load(org)
    s["pending"][q.id] = {"word": w, "agent_id": from_id, "ts": time.time()}
    save(org, s)
    return q


def on_answer(org, q) -> bool:
    """The boss answered an exception question: A) Allow adds the word to the allow-list. True when handled."""
    s = load(org)
    p = s["pending"].pop(q.id, None)
    if not p:
        return False
    save(org, s)
    from .tools.approval import verdict
    ok = verdict(q.answer) != "deny"
    word = p.get("word", "")
    if ok:
        allow(org, word, by="human", why=f"exception asked in {q.id}")
        text = f"The boss allowed \"{word}\" ({q.id}): it's on this business's allow-list now, so you can use it."
    else:
        text = f"The boss kept \"{word}\" blocked ({q.id}): rewrite without it. Their answer: {q.answer[:300]}"
    org._feed("system", f"Guardrail exception for \"{word}\": {'allowed' if ok else 'kept blocked'}.", from_id="system")
    if p.get("agent_id") in org.agents:
        org.notify(p["agent_id"], {"kind": "answer", "ref": q.id, "text": text})
    return True
