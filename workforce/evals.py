"""Eval sets: saved test cases for a role, re-run on demand, with the scores compared to the last run.

The boss uses them to see whether a change helps or hurts before trusting it: a tier moved from Claude to a local model,
an edited playbook lesson, a new GPU driver. An eval set is

    {id, name, role, target, cases, created_ts, updated_ts, by}

- role: the job title the answers are written as ("Copywriter"); target: a tier name ("local") or a staff member's
  title, whose tier, specialty and coaching notes are used. A run can also pick any chat tier.
- a case is {id, input: {title, instructions}, grader, source, suggested, created_ts, updated_ts}. Graders:
  contains / not_contains {values} (case-insensitive, all of them), regex {pattern} (case-insensitive; nested repeats
  are refused and new patterns are tried on long text first, like guardrails), max_words {max}, json_keys {keys} (the
  reply is a JSON object with these keys), judge {rubric} (a model on the junior tier says pass or fail and why;
  skipped with a note when Claude has no room, see recovery.claude_room).

A run sends each case to the tier's brain as ONE model call with a worker-shaped system prompt and no tools. It runs
outside the task system: no task is made, nobody is woken, nothing is written to the workspace. Local models still
queue for the GPU through `compute` like every other local call. One run at a time per business; Claude tokens count
against the daily Claude budget and the company budget, and a run on Claude is refused when those are used up.

Sets live in the org state (state.json); the last MAX_RUNS runs per set live in .workforce/eval_runs.json, written
when a run finishes. Leaders can suggest a case with propose_eval_case: the boss gets "A) Add / B) Don't", and the
proposal waits in `org.eval_proposals` under the question id.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections import Counter
from types import SimpleNamespace

from .models import OrgError, new_id
from .secrets import redact

GRADERS = ["contains", "not_contains", "regex", "max_words", "json_keys", "judge"]
GRADER_LABEL = {"contains": "contains", "not_contains": "doesn't contain", "regex": "matches regex",
                "max_words": "at most N words", "json_keys": "JSON with keys", "judge": "judged by a model"}
CHAT_PROVIDERS = {"anthropic", "ollama"}   # whole agents (Claude Code, OpenClaw, Hermes) write files: not evaluated here
JUDGE_TIER = "junior"
MAX_SETS = 30
MAX_CASES = 25
MAX_RUNS = 20
MAX_OUTPUT = 2000            # characters of each answer kept in a run
MAX_NAME = 60
MAX_TITLE = 160
MAX_INSTR = 4000
MAX_VALUES = 20
MAX_VALUE = 200
MAX_PATTERN = 300
MAX_RUBRIC = 1000
MAX_WORDS = 100_000
MAX_PROPOSALS = 5
GRADE_CHARS = 50_000         # characters of an answer the contains graders read
REGEX_CHARS = 10_000         # ...and the regex grader (even a simple x+y is slow on very long text)
REGEX_TIMEOUT_S = 1.0
CASE_TIMEOUT_S = 1800        # one model call, including a wait for the GPU
PROPOSAL_HEAD = "Eval case proposal:"
RUNS_FILE = "eval_runs.json"
SEED_NAME = "example-copy-basics"


def _err(msg: str) -> OrgError:
    return OrgError(msg)


def _one(s, n: int) -> str:
    return " ".join(str(s or "").split())[:n]


def _sets(org) -> list[dict]:
    return getattr(org, "eval_sets", None) or []


def _emit(org, set_id: str = "") -> None:
    org.bus.emit("evals", {"set_id": set_id, "running": running(org)})


def _changed(org, set_id: str = "") -> None:
    org._dirty = True
    _emit(org, set_id)


# ------------------------------------------------------------------ graders
def check_regex(pattern: str) -> None:
    """Refuse a pattern that won't compile or can take forever (a repeat inside a repeat, like (a+)+)."""
    from .guardrails import _nested_repeat
    try:
        re.compile(pattern, re.I)
    except re.error as e:
        raise _err(f"Bad regex {pattern!r}: {e}")
    if _nested_repeat(pattern):
        raise _err(f"Regex {pattern!r} repeats a repeat (like (a+)+), which can take forever on long text. "
                   "Simplify it, or use a contains grader.")


def probe_regex(pattern: str) -> None:
    """The slow check (up to a few seconds, in a separate process): try the pattern on long awkward text. Run it off
    the event loop before saving a new regex grader."""
    from .guardrails import PROBE_TIMEOUT_S, _too_slow
    check_regex(pattern)
    if _too_slow(pattern):
        raise _err(f"That regex is too slow on long text (it took over {PROBE_TIMEOUT_S:g}s). Simplify it, "
                   "or use a contains grader.")


def _values(v, n: int = MAX_VALUES, each: int = MAX_VALUE) -> list[str]:
    """A list, or a string with one value per line (or comma-separated when it's one line)."""
    if isinstance(v, str):
        v = v.splitlines() if "\n" in v else v.split(",")
    out: list[str] = []
    for x in v if isinstance(v, (list, tuple)) else []:
        x = _one(x, each)
        if x and x.lower() not in {o.lower() for o in out}:
            out.append(x)
    return out[:n]


def parse_grader_text(text: str) -> dict:
    """'contains: HOLIDAY20, 20%' -> {type: contains, value: 'HOLIDAY20, 20%'} (what local leaders can write)."""
    head, sep, rest = str(text or "").partition(":")
    if not sep:
        raise _err("Write the grader as 'type: value', e.g. 'contains: HOLIDAY20, 20%' or 'max_words: 60'.")
    return {"type": head, "value": rest.strip()}


def clean_grader(g) -> dict:
    if isinstance(g, str):
        g = parse_grader_text(g)
    if not isinstance(g, dict):
        raise _err("A grader is an object like {\"type\": \"contains\", \"values\": [\"HOLIDAY20\"]}.")
    t = str(g.get("type") or "").strip().lower().replace("-", "_").replace(" ", "_")
    t = {"doesnt_contain": "not_contains", "not_contain": "not_contains", "notcontains": "not_contains",
         "json": "json_keys", "words": "max_words", "maxwords": "max_words", "rubric": "judge"}.get(t, t)
    if t not in GRADERS:
        raise _err(f"Grader type must be one of: {', '.join(GRADERS)}.")
    val = g.get("value")
    if t in ("contains", "not_contains"):
        vals = _values(g.get("values") if g.get("values") is not None else val)
        if not vals:
            raise _err("List the words or phrases to look for.")
        return {"type": t, "values": [redact(v) for v in vals]}
    if t == "regex":
        p = str(g.get("pattern") if g.get("pattern") is not None else val or "").strip()
        if not p:
            raise _err("Type the regex to look for.")
        if len(p) > MAX_PATTERN:
            raise _err(f"That regex is too long (over {MAX_PATTERN} characters).")
        check_regex(p)
        return {"type": t, "pattern": p}
    if t == "max_words":
        raw = g.get("max") if g.get("max") is not None else val
        try:
            n = int(float(str(raw).replace(",", "").strip()))
        except (TypeError, ValueError):
            raise _err(f"The word limit must be a whole number, not '{raw}'.")
        if not 1 <= n <= MAX_WORDS:
            raise _err(f"The word limit must be between 1 and {MAX_WORDS:,}.")
        return {"type": t, "max": n}
    if t == "json_keys":
        keys = _values(g.get("keys") if g.get("keys") is not None else (g.get("values") if g.get("values") is not None else val), 30, 80)
        if not keys:
            raise _err("List the JSON keys the answer must have.")
        return {"type": t, "keys": keys}
    rubric = redact(str(g.get("rubric") if g.get("rubric") is not None else val or "").strip())[:MAX_RUBRIC]
    if not rubric:
        raise _err("Write the rubric the judge grades by, e.g. 'Friendly, mentions the 20% discount, no made-up facts'.")
    return {"type": "judge", "rubric": rubric}


def describe(g: dict) -> str:
    t = g.get("type")
    if t in ("contains", "not_contains"):
        return f"{GRADER_LABEL[t]}: " + ", ".join(g.get("values") or [])
    if t == "regex":
        return f"matches regex: {g.get('pattern')}"
    if t == "max_words":
        return f"at most {g.get('max')} words"
    if t == "json_keys":
        return "JSON with keys: " + ", ".join(g.get("keys") or [])
    return f"judge: {g.get('rubric')}"


def _search(pattern: str, text: str):
    from .guardrails import _regex
    if _regex is not None:
        return _regex.compile(pattern, _regex.I | _regex.V0).search(text, timeout=REGEX_TIMEOUT_S)
    return re.compile(pattern, re.I).search(text)


def parse_json(text: str):
    """(object, "") when the answer is a JSON object (bare, or in one ```json fence), else (None, why)."""
    s = (text or "").strip()
    fence = re.fullmatch(r"```[a-zA-Z]*\s*\n?(.*?)\n?\s*```", s, flags=re.S)
    if fence:
        s = fence.group(1).strip()
    try:
        obj = json.loads(s)
    except json.JSONDecodeError as e:
        return None, f"Not valid JSON ({e.msg} at character {e.pos})"
    if not isinstance(obj, dict):
        return None, f"The JSON is a {type(obj).__name__}, not an object with keys"
    return obj, ""


def grade(g: dict, output: str) -> tuple[bool, str]:
    """(passed, reason) for every grader but judge (which needs a model: see _judge)."""
    output = output or ""
    text = output[:GRADE_CHARS]
    low = text.lower()
    t = g["type"]
    if t == "contains":
        missing = [v for v in g["values"] if v.lower() not in low]
        return (False, "Missing: " + ", ".join(missing)) if missing else (True, "Has all of: " + ", ".join(g["values"]))
    if t == "not_contains":
        found = [v for v in g["values"] if v.lower() in low]
        return (False, "Has: " + ", ".join(found)) if found else (True, "Has none of: " + ", ".join(g["values"]))
    if t == "regex":
        try:
            hit = _search(g["pattern"], output[:REGEX_CHARS])
        except TimeoutError:
            return False, "The regex took too long on this answer"
        except re.error as e:
            return False, f"The regex doesn't compile: {e}"
        except Exception as e:   # noqa: BLE001 - the regex package's own errors
            return False, f"The regex failed: {type(e).__name__}"
        return (True, f"Matched: {hit.group(0)[:80]}") if hit else (False, "No match for the regex")
    if t == "max_words":
        n = len(output.split())
        return (n <= g["max"], f"{n} words (limit {g['max']})")
    if t == "json_keys":
        obj, why = parse_json(output)
        if obj is None:
            return False, why
        missing = [k for k in g["keys"] if k not in obj]
        return (False, "JSON is missing keys: " + ", ".join(missing)) if missing else (True, "JSON has all keys")
    raise ValueError(f"grade() can't do {t}")


# ------------------------------------------------------------------ cleaning and loading
def _clean_name(name) -> str:
    name = _one(name, MAX_NAME)
    if not name:
        raise _err("Give the eval set a name, e.g. 'copywriter-basics'.")
    return redact(name)


def _clean_input(title, instructions) -> dict:
    title = _one(title, MAX_TITLE)
    if not title:
        raise _err("A case needs a task title.")
    instr = str(instructions or "").strip()
    if len(instr) > MAX_INSTR:
        raise _err(f"The instructions are too long (over {MAX_INSTR:,} characters).")
    return {"title": redact(title), "instructions": redact(instr)}


def _norm_case(c: dict) -> dict | None:
    try:
        grader = clean_grader(c.get("grader"))
        inp = c.get("input") or {}
        inp = {"title": _one(inp.get("title"), MAX_TITLE), "instructions": str(inp.get("instructions") or "")[:MAX_INSTR]}
    except (OrgError, AttributeError, TypeError):
        return None
    if not inp["title"]:
        return None
    now = time.time()
    return {"id": str(c.get("id") or new_id("ec")), "input": inp, "grader": grader, "source": str(c.get("source") or ""),
            "suggested": bool(c.get("suggested")), "created_ts": float(c.get("created_ts") or now),
            "updated_ts": float(c.get("updated_ts") or now)}


def normalize(s: dict) -> dict:
    now = time.time()
    cases = [x for x in (_norm_case(c) for c in s.get("cases") or [] if isinstance(c, dict)) if x]
    return {"id": str(s.get("id") or new_id("ev")), "name": _one(s.get("name"), MAX_NAME),
            "role": _one(s.get("role"), MAX_NAME), "target": _one(s.get("target"), MAX_NAME), "cases": cases[:MAX_CASES],
            "created_ts": float(s.get("created_ts") or now), "updated_ts": float(s.get("updated_ts") or now),
            "by": str(s.get("by") or "human")}


def load(raw) -> list[dict]:
    return [normalize(s) for s in (raw or []) if isinstance(s, dict) and _one(s.get("name"), MAX_NAME)] \
        if isinstance(raw, list) else []


def load_proposals(raw) -> dict:
    return {str(k): v for k, v in raw.items() if isinstance(v, dict) and v.get("title")} if isinstance(raw, dict) else {}


def load_runs(meta) -> dict:
    try:
        data = json.loads((meta / RUNS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): [r for r in v if isinstance(r, dict)][-MAX_RUNS:] for k, v in data.items() if isinstance(v, list)} \
        if isinstance(data, dict) else {}


def save_runs(org) -> None:
    runs = {k: v for k, v in (getattr(org, "eval_runs", None) or {}).items() if any(s["id"] == k for s in _sets(org))}
    org.eval_runs = runs
    tmp = org.meta / (RUNS_FILE + ".tmp")
    try:
        tmp.write_text(redact(json.dumps(runs, default=str)), encoding="utf-8")
        os.replace(tmp, org.meta / RUNS_FILE)
    except OSError:
        pass


# ------------------------------------------------------------------ sets and cases (the boss's changes)
def get(org, set_id: str) -> dict:
    for s in _sets(org):
        if s["id"] == set_id:
            return s
    raise _err(f"No eval set {set_id}")


def find(org, name: str) -> dict | None:
    name = _one(name, MAX_NAME).lower()
    return next((s for s in _sets(org) if s["name"].lower() == name), None)


def add_set(org, name: str, role: str = "", target: str = "", by: str = "human", source: str = "") -> dict:
    name = _clean_name(name)
    if find(org, name):
        raise _err(f"There is already an eval set called '{name}'.")
    if len(_sets(org)) >= MAX_SETS:
        raise _err(f"This business already has {MAX_SETS} eval sets. Delete one first.")
    now = time.time()
    s = {"id": new_id("ev"), "name": name, "role": redact(_one(role, MAX_NAME)) or name,
         "target": redact(_one(target, MAX_NAME)), "cases": [], "created_ts": now, "updated_ts": now, "by": by}
    org.eval_sets.append(s)
    org.audit(by, "eval_set_add", s["id"], {"name": name, "role": s["role"], "target": s["target"],
                                            **({"source": source} if source else {})})
    _changed(org, s["id"])
    return s


def update_set(org, set_id: str, *, by: str = "human", name=None, role=None, target=None) -> dict:
    s = get(org, set_id)
    before = {k: s[k] for k in ("name", "role", "target")}
    if name is not None:
        name = _clean_name(name)
        other = find(org, name)
        if other and other["id"] != s["id"]:
            raise _err(f"There is already an eval set called '{name}'.")
        s["name"] = name
    if role is not None:
        s["role"] = redact(_one(role, MAX_NAME)) or s["name"]
    if target is not None:
        s["target"] = redact(_one(target, MAX_NAME))
    s["updated_ts"] = time.time()
    after = {k: s[k] for k in before}
    org.audit(by, "eval_set_edit", s["id"], {"before": {k: v for k, v in before.items() if after[k] != v},
                                             "after": {k: v for k, v in after.items() if before[k] != v}})
    _changed(org, s["id"])
    return s


def delete_set(org, set_id: str, by: str = "human") -> None:
    s = get(org, set_id)
    if (running(org) or {}).get("set_id") == set_id:
        raise _err("That eval set is running. Wait for the run to finish.")
    org.audit(by, "eval_set_delete", set_id, {"name": s["name"], "cases": len(s["cases"])})   # first: names the set
    org.eval_sets.remove(s)
    org.eval_runs.pop(set_id, None)
    save_runs(org)
    _changed(org, set_id)


def get_case(s: dict, case_id: str) -> dict:
    for c in s["cases"]:
        if c["id"] == case_id:
            return c
    raise _err(f"No case {case_id} in eval set {s['name']}")


def add_case(org, set_id: str, title: str, instructions: str, grader, by: str = "human", source: str = "",
             suggested: bool = False) -> dict:
    s = get(org, set_id)
    inp = _clean_input(title, instructions)
    g = clean_grader(grader)
    if len(s["cases"]) >= MAX_CASES:
        raise _err(f"Eval set '{s['name']}' already has {MAX_CASES} cases. Delete one first.")
    now = time.time()
    c = {"id": new_id("ec"), "input": inp, "grader": g, "source": source, "suggested": suggested,
         "created_ts": now, "updated_ts": now}
    s["cases"].append(c)
    s["updated_ts"] = now
    org.audit(by, "eval_case_add", c["id"], {"set": s["name"], "title": inp["title"], "grader": describe(g),
                                             **({"source": source} if source else {})})
    _changed(org, s["id"])
    return c


def update_case(org, set_id: str, case_id: str, *, by: str = "human", title=None, instructions=None, grader=None) -> dict:
    s = get(org, set_id)
    c = get_case(s, case_id)
    before = {"title": c["input"]["title"], "grader": describe(c["grader"])}
    inp = _clean_input(c["input"]["title"] if title is None else title,
                       c["input"]["instructions"] if instructions is None else instructions)
    g = clean_grader(grader) if grader is not None else c["grader"]
    c["input"], c["grader"] = inp, g
    if grader is not None:
        c["suggested"] = False      # the boss has looked at the grader
    c["updated_ts"] = s["updated_ts"] = time.time()
    after = {"title": inp["title"], "grader": describe(g)}
    org.audit(by, "eval_case_edit", c["id"], {"set": s["name"],
                                              "before": {k: v for k, v in before.items() if after[k] != v},
                                              "after": {k: v for k, v in after.items() if before[k] != v}})
    _changed(org, s["id"])
    return c


def delete_case(org, set_id: str, case_id: str, by: str = "human") -> None:
    s = get(org, set_id)
    c = get_case(s, case_id)
    org.audit(by, "eval_case_delete", c["id"], {"set": s["name"], "title": c["input"]["title"]})
    s["cases"].remove(c)
    s["updated_ts"] = time.time()
    _changed(org, s["id"])


_STOP = set("""about above after again against also because been before being below between both could does doing
down during each from further have having here into itself just more most must once only other over same should some
such than that their theirs them then there these they this those through under until very were what when where which
while whom with would your yours task done wrote file files with the requested content result results made added""".split())


def suggest_grader(result: str, title: str = "") -> dict:
    """A contains grader guessed from a finished task's result: its most telling words (the boss edits it)."""
    words = re.findall(r"[A-Za-z][A-Za-z0-9%'&-]{4,}", result or "")
    words = [w.strip("'-") for w in words if "/" not in w and w.lower().strip("'-") not in _STOP]
    counts = Counter(w.lower() for w in words)
    first = {}
    for w in words:
        first.setdefault(w.lower(), w)
    ranked = sorted(counts, key=lambda w: (-counts[w], -len(w)))
    picks = [first[w] for w in ranked[:2]]
    if not picks:
        tw = [w for w in re.findall(r"[A-Za-z][A-Za-z0-9-]{3,}", title or "") if w.lower() not in _STOP]
        picks = sorted(tw, key=len, reverse=True)[:1] or ["TODO"]
    return {"type": "contains", "values": picks}


def case_from_task(org, set_id: str, task_id: str, by: str = "human") -> dict:
    """A finished task becomes a case: its title and instructions as the input, a contains grader guessed from its
    result (marked suggested until the boss edits it)."""
    get(org, set_id)
    t = org.tasks.get(task_id)
    if not t:
        raise _err(f"No task {task_id}")
    if t.open:
        raise _err(f"Task {task_id} isn't finished yet ({t.status}).")
    return add_case(org, set_id, t.title, t.instructions, suggest_grader(t.result, t.title), by=by,
                    source=f"task {t.id}", suggested=True)


# ------------------------------------------------------------------ which brain a run uses
def chat_tiers(cfg: dict) -> list[str]:
    from .config import real_provider
    return [t for t, tc in cfg["tiers"].items() if real_provider(tc) in CHAT_PROVIDERS]


def find_agent(org, who: str):
    w = _one(who, MAX_NAME).lower()
    if not w:
        return None
    live = sorted((a for a in org.agents.values() if a.alive), key=lambda a: (a.kind != "worker", a.hired_ts))
    return next((a for a in live if w in (a.id.lower(), a.title.lower(), a.name.lower())), None)


def _is_paid(cfg: dict, tier: str) -> bool:
    from .config import PAID, real_provider
    return real_provider(cfg["tiers"][tier]) in PAID


def pick_tier(org, s: dict, tier: str | None = None) -> tuple[str, object]:
    """(tier, staff member whose prompt shape is used, or None). Raises when that tier can't run an eval now."""
    from .config import cloud_ready, real_provider
    cfg = org.cfg
    agent = find_agent(org, s["target"]) or find_agent(org, s["role"])
    tier = _one(tier, 40)
    if not tier:
        if s["target"] in cfg["tiers"]:
            tier = s["target"]
        elif agent:
            tier = agent.tier
        else:
            tier = next((t for t in cfg["hiring"]["worker_tiers"] if t in chat_tiers(cfg)), "") or \
                next(iter(chat_tiers(cfg)), "")
    if tier not in cfg["tiers"]:
        raise _err(f"No tier called '{tier}'.")
    tc = cfg["tiers"][tier]
    if tier not in chat_tiers(cfg):
        raise _err(f"{tier} is a whole agent ({real_provider(tc)}) that works in the files. Eval runs need a chat "
                   f"tier: {', '.join(chat_tiers(cfg))}.")
    if real_provider(tc) == "ollama" and not cfg["ollama"].get("enabled"):
        raise _err(f"{tier} runs on Ollama, which is turned off in the config.")
    if _is_paid(cfg, tier):
        why = claude_blocked(org)
        if why:
            raise _err(f"{tier} runs on Claude, and {why}. Pick a local tier.")
        if not cloud_ready(cfg, tier):
            raise _err(f"{tier} runs on Claude, which isn't connected (no API key and no Claude Code sign-in).")
    return tier, agent


def claude_blocked(org) -> str:
    """Why paid (Claude) eval calls can't run right now: the business is in local mode (the daily Claude budget can
    put it there) or the company budget is used up. '' when they can."""
    from . import budgets
    if org.brain_mode == "local":
        return f"the business is in local mode ({org.local_reason or 'set by the boss'})"
    b = budgets.Budget(org, None)
    budgets.reset_if_due(b)
    if b.active and b.pct() >= 1.0:
        return f"the company budget is used up ({b.describe()})"
    return ""


# ------------------------------------------------------------------ running
class OneShot:
    """Just enough of an agent runtime for a provider to make one call. It has no tools, no task, no inbox and no
    workspace: it never appears on the org chart and nothing it does wakes anyone."""
    one_shot = True

    def __init__(self, org, label: str):
        self.org = org
        self.agent = SimpleNamespace(id="eval", name=label, title=label, kind="worker", role_tag="", tier="",
                                     activity="", alive=True)
        self.current_task = None
        self.current_events: list = []
        self._proc = None

    def touch(self) -> None:          # a GPU wait or a slow model: show it on the run's progress
        st = running(self.org)
        if st:
            st["activity"] = str(self.agent.activity or "")[:200]

    def attach_process(self, proc) -> None:
        self._proc = proc

    def kill_process(self) -> None:
        from .runtime import BaseRuntime
        BaseRuntime.kill_process(self)   # only uses self._proc


def running(org) -> dict | None:
    return getattr(org, "eval_running", None)


def _charge(org, reply, tier: str) -> None:
    """Count an eval call like any other model call: Claude's daily use, the subscription log and the company budget
    (no agent is charged: evals belong to nobody)."""
    paid = _is_paid(org.cfg, tier)
    org.add_claude_usage(reply.tokens_in, reply.tokens_out, reply.cost_usd, paid=paid, subscription=reply.subscription)
    if getattr(reply, "plan", None):
        org.note_plan(reply.plan)


def eval_prompt(org, s: dict, case: dict, agent=None) -> tuple[str, str]:
    from . import prompts
    title, specialty = (agent.title, agent.specialty) if agent else (s["role"], "")
    system = prompts.eval_system(org, title, specialty, case["input"]["title"], case["input"]["instructions"], agent)
    user = (f"# Task: {case['input']['title']}\n\n{case['input']['instructions']}\n\n"
            "Reply with the finished work itself, in this one message.").replace("\n\n\n", "\n\n")
    return system, user


async def _call(org, tier: str, system: str, user: str, label: str):
    from .providers import make_provider
    shim = OneShot(org, label)
    prov = make_provider(org.cfg["tiers"][tier], org.cfg, shim)
    reply = await asyncio.wait_for(prov.chat(system, [{"role": "user", "content": user}], []), CASE_TIMEOUT_S)
    _charge(org, reply, tier)
    return reply, prov


JUDGE_SYSTEM = ("You grade one answer against the boss's rubric. Be strict and fair: pass only when the answer meets "
                "every point of the rubric. Reply with JSON only, no other text: "
                '{"pass": true or false, "reason": "one short sentence"}')


def parse_verdict(text: str) -> tuple[bool | None, str]:
    s = (text or "").strip()
    m = re.search(r"\{.*\}", s, flags=re.S)
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict) and isinstance(obj.get("pass"), bool):
                return obj["pass"], _one(obj.get("reason"), 300) or ("Meets the rubric" if obj["pass"] else "Misses the rubric")
        except ValueError:
            pass
    w = re.match(r"\W*(pass|fail)\b\W*(.*)", s, flags=re.I | re.S)
    if w:
        return w.group(1).lower() == "pass", _one(w.group(2), 300) or w.group(1).upper()
    return None, "The judge's reply couldn't be read: " + _one(s, 160)


async def _judge(org, case: dict, output: str) -> tuple[str, str, int]:
    """(status, reason, tokens): pass / fail, or skipped when Claude has no room (or there is no judge tier)."""
    from .recovery import claude_room
    cfg = org.cfg
    if JUDGE_TIER not in cfg["tiers"] or JUDGE_TIER not in chat_tiers(cfg):
        return "skipped", f"Judge skipped: there is no '{JUDGE_TIER}' chat tier to grade with.", 0
    if _is_paid(cfg, JUDGE_TIER):
        why = claude_room(org)
        if why:
            return "skipped", f"Judge skipped: Claude has no room right now ({why}).", 0
    user = (f"Task: {case['input']['title']}\n{case['input']['instructions'][:1500]}\n\n"
            f"Rubric: {case['grader']['rubric']}\n\nAnswer to grade:\n<<<\n{output[:8000]}\n>>>")
    try:
        reply, _ = await _call(org, JUDGE_TIER, JUDGE_SYSTEM, user, "Eval judge")
    except Exception as e:   # noqa: BLE001 - a judge that fails leaves the case ungraded, not failed
        return "error", f"The judge failed: {_one(str(e), 200) or type(e).__name__}", 0
    ok, reason = parse_verdict(reply.text)
    tokens = reply.tokens_in + reply.tokens_out
    if ok is None:
        return "error", reason, tokens
    return ("pass" if ok else "fail"), "Judge: " + reason, tokens


async def _run_case(org, s: dict, case: dict, run: dict, agent) -> dict:
    t0 = time.monotonic()
    res = {"case_id": case["id"], "title": case["input"]["title"], "grader": describe(case["grader"]),
           "status": "error", "reason": "", "output": "", "duration_s": 0.0, "tokens": 0}
    system, user = eval_prompt(org, s, case, agent)
    try:
        reply, prov = await _call(org, run["tier"], system, user, f"Eval: {s['name']}")
    except asyncio.CancelledError:
        raise
    except Exception as e:   # noqa: BLE001 - the brain failed: an error, not a fail (it says nothing about quality)
        res["reason"] = f"The model call failed: {_one(str(e), 300) or type(e).__name__}"
        res["duration_s"] = round(time.monotonic() - t0, 2)
        return res
    run["model"] = getattr(prov, "model", "") or run.get("model", "")
    out = reply.text or ""
    res["output"] = redact(out)[:MAX_OUTPUT]
    res["tokens"] = reply.tokens_in + reply.tokens_out
    if case["grader"]["type"] == "judge":
        res["status"], res["reason"], jt = await _judge(org, case, out)
        res["tokens"] += jt
    else:
        ok, res["reason"] = grade(case["grader"], out)
        res["status"] = "pass" if ok else "fail"
    res["duration_s"] = round(time.monotonic() - t0, 2)
    return res


def _totals(run: dict) -> None:
    rs = run["results"]
    n = {k: sum(1 for r in rs if r["status"] == k) for k in ("pass", "fail", "skipped", "error")}
    graded = n["pass"] + n["fail"]
    run.update(passed=n["pass"], failed=n["fail"], skipped=n["skipped"], errors=n["error"], total=len(rs),
               pass_rate=round(n["pass"] / graded, 4) if graded else None,
               tokens=sum(int(r.get("tokens") or 0) for r in rs))


def _begin(org, set_id: str, tier: str | None, by: str) -> tuple[dict, dict, object]:
    s = get(org, set_id)
    cur = running(org)
    if cur:
        raise _err(f"An eval run is already going ({cur['name']} on {cur['tier']}). Wait for it to finish.")
    if not s["cases"]:
        raise _err(f"Eval set '{s['name']}' has no cases yet. Add one first.")
    tier, agent = pick_tier(org, s, tier)
    tc = org.cfg["tiers"][tier]
    run = {"id": new_id("er"), "set_id": s["id"], "ts": time.time(), "tier": tier, "model": tc.get("model", ""),
           "provider": tc.get("real_provider", tc.get("provider", "")), "by": by, "status": "running",
           "as": agent.title if agent else s["role"], "results": [], "duration_s": 0.0}
    org.eval_running = {"set_id": s["id"], "name": s["name"], "run_id": run["id"], "tier": tier, "done": 0,
                        "total": len(s["cases"]), "case": "", "activity": "", "started": run["ts"]}
    return s, run, agent


async def _execute(org, s: dict, run: dict, agent) -> dict:
    t0 = time.monotonic()
    paid = _is_paid(org.cfg, run["tier"])
    try:
        for i, case in enumerate(list(s["cases"])):
            st = running(org)
            if st:
                st.update(done=i, case=case["input"]["title"], activity="")
            _emit(org, s["id"])
            why = claude_blocked(org) if paid else ""
            if why:
                run["results"].append({"case_id": case["id"], "title": case["input"]["title"],
                                       "grader": describe(case["grader"]), "status": "skipped",
                                       "reason": f"Not run: {why}.", "output": "", "duration_s": 0.0, "tokens": 0})
                continue
            run["results"].append(await _run_case(org, s, case, run, agent))
        run["status"] = "done"
    except asyncio.CancelledError:
        run["status"] = "cancelled"
        raise
    except Exception as e:   # noqa: BLE001 - never leave the lock held
        run["status"] = "error"
        run["note"] = _one(str(e), 300) or type(e).__name__
    finally:
        run["duration_s"] = round(time.monotonic() - t0, 2)
        _finish(org, s, run)
    return run


def _finish(org, s: dict, run: dict) -> None:
    _totals(run)
    org.eval_running = None
    if not any(x["id"] == s["id"] for x in _sets(org)):   # deleted meanwhile
        _emit(org, s["id"])
        return
    runs = org.eval_runs.setdefault(s["id"], [])
    prev = runs[-1] if runs else None
    runs.append(run)
    del runs[:-MAX_RUNS]
    save_runs(org)
    cmp = compare(prev, run)
    org.audit(run["by"], "eval_run", s["id"], {"name": s["name"], "tier": run["tier"], "model": run["model"],
                                               "status": run["status"], "passed": run["passed"], "graded":
                                               run["passed"] + run["failed"], "pass_rate": run["pass_rate"],
                                               "change": cmp["change"] if cmp else None,
                                               "newly_failing": [c["title"] for c in (cmp or {}).get("newly_failing", [])]})
    org._feed("system", summary_line(s, run, cmp), from_id="system")
    _emit(org, s["id"])


def _pct(x) -> str:
    return "n/a" if x is None else f"{round(100 * x)}%"


def summary_line(s: dict, run: dict, cmp: dict | None) -> str:
    graded = run["passed"] + run["failed"]
    line = f"Eval \"{s['name']}\" on {run['tier']}: {run['passed']}/{graded} passed ({_pct(run['pass_rate'])})"
    if cmp and cmp["change"] is not None:
        pts = round(100 * cmp["change"])
        line += f", {'+' if pts > 0 else ''}{pts} points vs the last run on {cmp['prev_tier']}"
    if cmp and cmp["newly_failing"]:
        line += ". Newly failing: " + ", ".join(c["title"] for c in cmp["newly_failing"][:5])
    extra = [f"{run['skipped']} skipped" if run["skipped"] else "", f"{run['errors']} errors" if run["errors"] else "",
             run["status"] if run["status"] not in ("done",) else ""]
    extra = [x for x in extra if x]
    return line + (f" ({', '.join(extra)})" if extra else "") + "."


def compare(prev: dict | None, cur: dict) -> dict | None:
    """The run against the one before it on the same set: pass-rate change and the cases that flipped. Cases that were
    skipped or errored in either run, or are new, don't count as flipped."""
    if not prev:
        return None
    before = {r["case_id"]: r for r in prev.get("results") or []}
    newly_failing, newly_passing = [], []
    for r in cur.get("results") or []:
        b = before.get(r["case_id"])
        if not b:
            continue
        if b["status"] == "pass" and r["status"] == "fail":
            newly_failing.append({"case_id": r["case_id"], "title": r["title"], "reason": r.get("reason", "")})
        elif b["status"] == "fail" and r["status"] == "pass":
            newly_passing.append({"case_id": r["case_id"], "title": r["title"], "reason": r.get("reason", "")})
    pr, cr = prev.get("pass_rate"), cur.get("pass_rate")
    return {"prev_run_id": prev.get("id"), "prev_tier": prev.get("tier"), "prev_model": prev.get("model"),
            "prev_ts": prev.get("ts"), "prev_pass_rate": pr, "pass_rate": cr,
            "change": round(cr - pr, 4) if pr is not None and cr is not None else None,
            "newly_failing": newly_failing, "newly_passing": newly_passing}


async def run_set(org, set_id: str, tier: str | None = None, by: str = "human") -> dict:
    """Run every case of a set now and return the run (waits for it)."""
    s, run, agent = _begin(org, set_id, tier, by)
    return await _execute(org, s, run, agent)


def start_run(org, set_id: str, tier: str | None = None, by: str = "human") -> dict:
    """Check and start a run in the background (for the API). Returns what's running; errors are raised at once."""
    s, run, agent = _begin(org, set_id, tier, by)
    job = asyncio.get_running_loop().create_task(_execute(org, s, run, agent))
    org._bg.append(job)          # cancelled when the business stops
    job.add_done_callback(lambda j: org._bg.remove(j) if j in org._bg else None)
    _emit(org, s["id"])
    return dict(running(org) or {})


# ------------------------------------------------------------------ reading
def runs_of(org, set_id: str) -> list[dict]:
    return list((getattr(org, "eval_runs", None) or {}).get(set_id) or [])


def set_summary(org, s: dict) -> dict:
    runs = runs_of(org, s["id"])
    last = runs[-1] if runs else None
    cmp = compare(runs[-2], last) if len(runs) >= 2 else None
    return {"id": s["id"], "name": s["name"], "role": s["role"], "target": s["target"], "cases": len(s["cases"]),
            "updated_ts": s["updated_ts"], "runs": len(runs),
            "last": {k: last.get(k) for k in ("id", "ts", "tier", "model", "status", "passed", "failed", "skipped",
                                               "errors", "total", "pass_rate")} if last else None,
            "change": cmp["change"] if cmp else None,
            "newly_failing": len(cmp["newly_failing"]) if cmp else 0}


def detail(org, set_id: str) -> dict:
    s = get(org, set_id)
    runs = runs_of(org, set_id)
    out = []
    for i, r in enumerate(runs):
        out.append({**r, "vs_prev": compare(runs[i - 1], r) if i else None})
    out.reverse()   # newest first
    return {"set": s, "runs": out, "comparison": out[0]["vs_prev"] if out else None, "running": running(org),
            "summary": set_summary(org, s)}


# ------------------------------------------------------------------ the example set
def seed_example(org) -> dict | None:
    """One example set, only for a business with no eval sets and only when `evals.seed_example` is on."""
    if not (org.cfg.get("evals") or {}).get("seed_example") or _sets(org):
        return None
    tiers = chat_tiers(org.cfg)
    target = "local" if "local" in tiers else next((t for t in org.cfg["hiring"]["worker_tiers"] if t in tiers), "")
    s = add_set(org, SEED_NAME, role="Copywriter", target=target, by="system", source="example")
    add_case(org, s["id"], "Tagline for soy candles",
             "Write one tagline for a shop selling hand-poured soy candles. Reply with the tagline only.",
             {"type": "max_words", "max": 15}, by="system", source="example")
    add_case(org, s["id"], "Holiday sale announcement",
             "Write a two-sentence shop announcement for a holiday sale: 20% off everything with the code HOLIDAY20.",
             {"type": "contains", "values": ["HOLIDAY20", "20%"]}, by="system", source="example")
    add_case(org, s["id"], "Mug listing as JSON",
             "Write an Etsy listing for a handmade ceramic coffee mug. Reply with JSON only, with the keys title, "
             "description and tags (a list of up to 13 tags).",
             {"type": "json_keys", "keys": ["title", "description", "tags"]}, by="system", source="example")
    return s


# ------------------------------------------------------------------ proposals from leaders
def _open_proposals(org) -> dict:
    props = getattr(org, "eval_proposals", None) or {}
    return {qid: p for qid, p in props.items() if (q := org.questions.get(qid)) is not None and q.status == "open"}


def propose(org, by: str, set_name: str, title: str, instructions: str, grader):
    """A leader suggests a case: the boss gets A) Add / B) Don't. Returns the question."""
    name = _clean_name(set_name)
    inp = _clean_input(title, instructions)
    g = clean_grader(grader)
    s = find(org, name)
    if s:
        if len(s["cases"]) >= MAX_CASES:
            raise _err(f"Eval set '{s['name']}' is full ({MAX_CASES} cases).")
        if any(c["input"]["title"].lower() == inp["title"].lower() for c in s["cases"]):
            raise _err(f"Eval set '{s['name']}' already has a case called '{inp['title']}'.")
    elif len(_sets(org)) >= MAX_SETS:
        raise _err(f"This business already has {MAX_SETS} eval sets. Add the case to one of them.")
    waiting = _open_proposals(org)
    org.eval_proposals = dict(waiting)      # forget proposals whose question was withdrawn or expired
    for qid, p in waiting.items():
        if p["set_name"].lower() == name.lower() and p["title"].lower() == inp["title"].lower():
            raise _err(f"That case is already waiting for the boss ({qid}).")
    if len(waiting) >= MAX_PROPOSALS:
        raise _err(f"{MAX_PROPOSALS} eval case proposals are already waiting for the boss. Wait for answers first.")
    instr = inp["instructions"]
    lines = [f"{PROPOSAL_HEAD} {inp['title']}",
             f"Eval set: {s['name'] if s else name}" + ("" if s else " (a new set)"),
             f"Instructions: {instr[:300] + ('…' if len(instr) > 300 else '') if instr else '(none)'}",
             f"Grader: {describe(g)}",
             "A) Add it to the eval set", "B) Don't add it"]
    q = org.ask(by, "\n".join(lines), to_id="human")
    org.eval_proposals[q.id] = {"set_name": s["name"] if s else name, "title": inp["title"], "instructions": instr,
                                "grader": g, "by": by, "ts": time.time()}
    org._dirty = True
    return q


def on_answer(org, q) -> bool:
    """The boss answered an eval case proposal. Returns True when it was one (handled here)."""
    from .goals import verdict
    props = getattr(org, "eval_proposals", None) or {}
    p = props.pop(q.id, None)
    if p is None:
        return False
    org._dirty = True
    kind = verdict(q.answer)
    by = p.get("by") or ""
    if kind == "add":
        try:
            src = f"proposed by {org.name_of(by)}"
            s = find(org, p["set_name"]) or add_set(org, p["set_name"], by="human", source=src)
            c = add_case(org, s["id"], p["title"], p.get("instructions", ""), p["grader"], by="human", source=src)
            text = (f"The boss added your eval case \"{c['input']['title']}\" to the set \"{s['name']}\". It runs "
                    "whenever the boss runs that set.")
        except Exception as e:   # noqa: BLE001
            text = f"The boss said yes to your eval case \"{p['title']}\", but it couldn't be added: {e}"
    elif kind == "skip":
        text = f"The boss said don't add your eval case \"{p['title']}\". Don't propose it again."
    else:
        text = (f"The boss answered your eval case \"{p['title']}\" (not added): {q.answer[:500]}. "
                "If they want it changed, propose that version.")
    if by in org.agents:
        org.notify(by, {"kind": "answer", "ref": q.id, "text": text})
    return True
