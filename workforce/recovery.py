"""Automatic recovery when a worker's task fails for a reason of its own (not infrastructure).

Before the leader is woken, Workforce reads the failure and picks one of four moves, by simple rules:

- a bad tool call, a badly formatted answer, or running out of steps: try once more, with the failure as handoff notes;
- the task was too hard (it failed before, the worker keeps failing, or the brief is big): try once more on the
  tier's stronger brain, if there is one and the Claude plan has room;
- the instructions were unclear: hand it to the leader with the worker's question;
- an input file or a permission is missing: hand it to the leader.

At most `limits.auto_recover_max` (1) automatic retries per task. Off with `limits.auto_recover: false`."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import errorlog
from .config import GPT, METERED, cloud_ready, real_provider, resolve_cloud, tier_available
from .models import quoted

if TYPE_CHECKING:
    from .models import Agent, Task
    from .org import Org

BIG_BRIEF_CHARS = 2500       # a brief this long counts as a big task
ESCALATE_KINDS = {"unclear", "missing_input", "no_access"}   # the brief or the setup was the problem, not the worker

_MISSING = re.compile(
    r"no such file|file ?not ?found|filenotfounderror"
    r"|(?:can(?:no|')?t|could ?n[o']?t|unable to) (?:find|locate|open|read|access) (?:the |any |an? |input |required |source )*"
    r"(?:file|folder|directory|path|input|attachment|image)"
    r"|(?:file|folder|directory|path)\b[^.\n]{0,80}(?:does ?n[o']?t exist|is missing|was not found|not found)"
    r"|missing (?:input|source) ?(?:file|data|asset)?s?\b|missing (?:file|asset)s?\b"
    r"|permission denied|access (?:is )?denied|not permitted|operation not allowed|\beacces\b|\beperm\b"
    r"|outside the workspace|need (?:write |read )?(?:access|permission)", re.I)
_UNCLEAR = re.compile(
    r"\bunclear\b|\bambiguous\b|not sure (?:what|which|whether|if|how)"
    r"|(?:need|needs|require|requires|requesting) (?:more |some )?(?:clarification|details|information|context)"
    r"|please (?:clarify|confirm|specify)|\bclarif(?:y|ication)\b|don'?t know (?:what|which|how)"
    r"|(?:brief|instructions?|requirements?|spec) (?:is |are |was |were )?(?:vague|unclear|incomplete|contradictory)", re.I)
_FORMAT = re.compile(
    r"invalid (?:json|arguments?|tool|parameters?|format)|unknown tool|no such tool|tool (?:call|use) (?:error|failed)"
    r"|json ?decode|expecting (?:value|property name)|malformed|parse error|could ?n[o']?t parse|failed to parse"
    r"|missing (?:a )?required (?:argument|parameter|field)|validation error|unexpected keyword|positional argument"
    r"|answered in plain text|toolerror|crashed: (?:key|type|value|attribute|index)error|wrong format|not valid json", re.I)
_STEPS = re.compile(r"ran out of steps|step[- ]?cap|max(?:imum)? (?:steps|turns)|max_turns|too many steps|step limit", re.I)
_HARD = re.compile(
    r"too (?:complex|complicated|difficult|hard|large|big)|beyond (?:my|me)\b|out of my depth|exceeds my"
    r"|not (?:capable|able) (?:of|to) (?:do|handl|complet|solv)|can(?:no|')?t handle|unable to (?:complete|finish|solve)", re.I)
# What a GPT engineer says when Codex's sandbox kept it from ComfyUI, Ollama or the internet. Another GPT hits the same wall.
_SERVICE = r"(?:127\.0\.0\.1|\blocalhost\b|\bcomfyui\b|\bollama\b|\bthe internet\b|\bport \d{2,5}\b)"
_WALL = re.compile(
    _SERVICE + r"(?:[^\w\n]{0,3}:?\d*[^\w\n]{0,3}) ?(?:server |api )?(?:"
    r"(?:(?:is|was|are|were) )?(?:unreachable|refus\w+|blocked|offline|closed|unavailable)"
    r"|(?:is ?n[o']?t|is not|was ?n[o']?t|was not|not) (?:reachable|running|responding|available))\b"
    r"|connection (?:was )?refused\b[^.\n]{0,30}" + _SERVICE +
    r"|(?:can(?:no|')?t|could ?n[o']?t|unable to|not able to) (?:reach|connect to|contact|access) [^.\n]{0,30}" + _SERVICE +
    r"|\bsandbox\w*\b[^.\n]{0,60}(?:prevent|block|den[iy]|refus|can(?:no|')?t|network|access)", re.I)
WALL_WHY = "GPT engineers' commands can't reach ComfyUI, Ollama or the internet, even when those are running"


@dataclass
class Diagnosis:
    kind: str            # format | step_limit | too_hard | unclear | missing_input
    action: str          # retry | upgrade | escalate
    why: str             # plain words, for the feed and handoff notes
    question: str = ""   # unclear: the worker's question


def _question(text: str) -> str:
    qs = [q.strip() for q in re.findall(r"[^.?!\n]*\?", text or "") if len(q.strip()) > 8]
    return " ".join(qs[:3])[:600] if qs else (text or "").strip()[:400]


def recent_failures(org: "Org", a: "Agent", skip: str = "", n: int = 3) -> int:
    """How many of the agent's last n finished tasks failed for their own reasons."""
    out = 0
    for tid in [x for x in a.task_history if x != skip][-n:]:
        t = org.tasks.get(tid)
        if t and t.status == "failed" and not t.infra and t.assignee_id == a.id:
            out += 1
    return out


def failed_before(t: "Task") -> bool:
    return "Previous attempt failed" in (t.handoff_notes or "") or bool(t.recovery)


def text_kind(result: str) -> str:
    """What the failure text alone says: format | step_limit | too_hard | unclear | missing_input | '' (nothing)."""
    text = (result or "").strip()
    for kind, pat in (("missing_input", _MISSING), ("unclear", _UNCLEAR), ("too_hard", _HARD), ("step_limit", _STEPS),
                      ("format", _FORMAT)):
        if pat.search(text):
            return kind
    return "format" if not text or text == "(no result)" else ""


def classify(org: "Org", t: "Task", a: "Agent", result: str) -> Diagnosis | None:
    """Rule-based: the result text, plus whether this task failed before, the worker's recent record and the brief's
    size. None when nothing points to a recovery (the leader handles it as usual)."""
    text = (result or "").strip()
    if _WALL.search(text) and real_provider(org.cfg["tiers"].get(t.run_tier or a.tier, {})) == "codex_agent":
        return Diagnosis("no_access", "escalate", WALL_WHY)
    if _MISSING.search(text):
        return Diagnosis("missing_input", "escalate", "an input file or a permission is missing")
    if _UNCLEAR.search(text):
        return Diagnosis("unclear", "escalate", "the instructions were unclear to them", _question(text))
    fmt = bool(_FORMAT.search(text)) or not text or text == "(no result)"
    steps = bool(_STEPS.search(text))
    big = len(t.instructions or "") >= BIG_BRIEF_CHARS
    repeated = failed_before(t) or recent_failures(org, a, skip=t.id) >= 2
    if _HARD.search(text) or repeated or (steps and big):
        why = ("they said it was too hard" if _HARD.search(text) else "it failed before" if failed_before(t)
               else f"{a.name} keeps failing" if repeated else "a big task ran out of steps")
        return Diagnosis("too_hard", "upgrade", why)
    if steps:
        return Diagnosis("step_limit", "retry", "it ran out of steps")
    if fmt:
        return Diagnosis("format", "retry", "a bad tool call or a badly formatted answer")
    if big:
        return Diagnosis("too_hard", "upgrade", "a big task failed")
    return None


# ---------------------------------------------------------------------------------------------- tiers
def strength(cfg: dict, tier: str) -> int:
    """Rough brain strength: local 0, Haiku 1, Sonnet 2, Opus 3, Fable 4 (GPT: Luna 1, Astra 3, the others 2)."""
    tc = cfg["tiers"].get(tier, {})
    if real_provider(tc) not in METERED:
        return 0
    m = str(tc.get("model", "")).lower()
    if real_provider(tc) in GPT:
        return 3 if "astra" in m else 1 if "luna" in m else 2
    return 4 if "fable" in m else 3 if "opus" in m else 2 if "sonnet" in m else 1


def stronger_tier(cfg: dict, tier: str, kind: str = "worker") -> str | None:
    """The tier's stronger step up: its Claude upgrade (cloud_upgrade) for a local tier, else the next stronger paid
    tier allowed for that kind of agent, preferring the same kind of brain (a tool-loop Claude over Claude Code).
    Claude staff stay on Claude and GPT staff on GPT."""
    up = resolve_cloud(cfg, tier)
    if up:
        return up
    h = cfg["hiring"]
    allowed = h["worker_tiers"] if kind == "worker" else list(h["leader_tiers"]) + [h["top_tier"]]
    base, prov = strength(cfg, tier), real_provider(cfg["tiers"].get(tier, {}))
    cands = [x for x in allowed if x != tier and x in cfg["tiers"] and strength(cfg, x) > base
             and tier_available(cfg, x) and cloud_ready(cfg, x)
             and (real_provider(cfg["tiers"][x]) in GPT) == (prov in GPT)
             and (real_provider(cfg["tiers"][x]) != "codex_agent" or prov == "codex_agent")]   # its sandbox can do less
    cands.sort(key=lambda x: (real_provider(cfg["tiers"][x]) != prov, strength(cfg, x)))
    return cands[0] if cands else None


def room(org: "Org", a: "Agent | None", tier: str) -> str:
    """'' when the plan behind this paid tier (Claude's, or ChatGPT's for GPT) can take extra work now, else why not."""
    if real_provider(org.cfg["tiers"].get(tier, {})) not in GPT:
        return claude_room(org, a)
    from .providers.codex_login import gpt_ready
    if org.brain_mode == "local":
        return "the company is in local mode"
    return budget_room(org, a) or ("" if gpt_ready(org.cfg) else "GPT isn't ready, or its plan limit is reached")


def budget_room(org: "Org", a: "Agent | None") -> str:
    from . import budgets
    for b in (budgets.covering(org, a) if a else [budgets.Budget(org, None)]):
        budgets.reset_if_due(b)
        if b.active and b.pct() >= budgets.WARN_AT:
            return f"{b.who() if b.owner else 'the company'} budget is at {100 * b.pct():.0f}%"
    return ""


def claude_room(org: "Org", a: "Agent | None" = None) -> str:
    """'' when Claude can take extra work right now, else why not. The same rule as spilling work to Claude:
    subscription only (or an API key when spill_with_api_key is on), below spill_max_plan_pct of the plan's 5-hour
    and weekly use, and under 80% of the daily token budget. Also no while the agent's team budget (or the company's)
    is at 80% or more: extra Claude work there would only run into the stop."""
    lim = org.cfg["limits"]
    if org.brain_mode == "local":
        return "the company is in local mode"
    full = budget_room(org, a)
    if full:
        return full
    via = getattr(org, "claude_via", None)
    if via != "login" and not (via == "api" and lim.get("spill_with_api_key")):
        return "Claude is billed per token here" if via == "api" else "Claude isn't connected"
    cap = float(lim.get("spill_max_plan_pct") or 0)
    try:
        windows = org.ledger.plan_view()["windows"]
    except Exception as e:  # noqa: BLE001
        errorlog.note("reading the Claude plan limits", e)
        windows = {}
    used = max([float(w["pct"]) for w in windows.values() if w.get("pct") is not None] or [0.0])
    if cap and used >= cap:
        return f"the Claude plan is at {used:.0f}%"
    budget = int(lim.get("claude_daily_token_budget") or 0)
    if budget and org.claude_usage.get("tokens", 0) >= 0.8 * budget:
        return "the daily Claude budget is nearly used"
    return ""


# ---------------------------------------------------------------------------------------------- acting
def _record(org: "Org", t: "Task", a: "Agent", d: Diagnosis, action: str, tier: str = "", note: str = "") -> None:
    t.recovery.append({"ts": time.time(), "kind": d.kind, "action": action, "why": d.why, "tier": tier, "note": note})
    org._dirty = True


def retries_used(t: "Task") -> int:
    return sum(1 for r in t.recovery if r.get("action") in ("retry", "upgrade"))


def attempt(org: "Org", t: "Task", a: "Agent | None", result: str, by: str) -> tuple[bool, str]:
    """Called by Org.complete for a non-infrastructure failure. (True, '') when the task was sent round again;
    (False, extra text for the leader's notice) otherwise."""
    lim = org.cfg["limits"]
    if not lim.get("auto_recover", True) or by == "human" or not a or not a.alive or a.kind != "worker":
        return False, ""
    d = classify(org, t, a, result)
    if not d:
        return False, ""
    summary = " ".join((result or "(no result)").split())[:600]
    if d.action == "escalate" and t.fanout_of:
        # A wide research row: nobody is asked about one item. It closes as failed, and its reason (the worker's own
        # words, question included) goes into the merged table's notes; the leader hears once, from the parent.
        _record(org, t, a, d, "none", note=f"wide research row: {d.why}")
        return False, ""
    if d.action == "escalate":
        ask = (f" Their question: {d.question}" if d.question else "")
        fix = "the missing file or permission" if d.kind == "missing_input" else "clearer instructions"
        how = ("give_to_maker again, or forward_directive to the CEO" if org._is_comms(t.assigned_by) else    # its own tools
               f"reassign_task {t.id} to them, or assign_task with a better brief")
        if d.kind == "no_access":
            how = how if org._is_comms(t.assigned_by) else f"reassign_task {t.id}"
            fix = "a request to give that part to a Claude engineer" if org._is_comms(t.assigned_by) else "a Claude engineer on it"
        note = f"Automatic recovery: not retried, because {d.why}.{ask} Send it back with {fix} ({how})."
        _record(org, t, a, d, "escalate", note=d.question)
        t.handoff_notes = (f"Escalated to the leader: {d.why}." + (f" Their question:\n{quoted(d.question)}" if d.question else "")
                           + ("\n\n" + t.handoff_notes if t.handoff_notes else ""))
        org._feed("hr", f"Auto-recovery: {a.name}'s task {t.id} \"{t.title}\" went back to "
                        f"{org.name_of(t.assigned_by)}: {d.why}.{ask}", from_id="system")
        return False, "\n" + note
    cap = int(lim.get("auto_recover_max", 1) or 0)
    if retries_used(t) >= cap:
        return False, (f"\nAutomatic recovery: already tried {retries_used(t)}x on this task "
                       f"({', '.join(r['action'] for r in t.recovery if r['action'] != 'escalate')}); it's yours now.")
    action, tier, why_not = d.action, "", ""
    if action == "upgrade":
        up = stronger_tier(org.cfg, t.run_tier or a.tier, a.kind)
        why_not = "no stronger tier is set up" if not up else room(org, a, up)
        if up and not why_not:
            tier = up
        elif d.kind == "too_hard" and (_FORMAT.search(result or "") or _STEPS.search(result or "")):
            action = "retry"            # can't go stronger: a plain second try still has a chance
        else:
            _record(org, t, a, d, "none", note=why_not)
            return False, f"\nAutomatic recovery: it looks too hard for {a.name} ({d.why}), but {why_not}, so no retry."
    # Send it round again. The failed attempt still counts on their record.
    t.result = result
    t.updated_ts = time.time()
    if a.current_task_id == t.id:
        a.current_task_id = None
    if t.id in a.queue:
        a.queue.remove(t.id)
    a.tasks_failed += 1
    if action == "upgrade":
        t.run_tier = tier
        how = f"retrying once on the stronger {tier} tier"
        advice = (f"This attempt runs on a stronger brain ({tier}). Check the workspace for partial work, don't redo "
                  f"finished parts, and break the work into clear steps.")
    else:
        how = "retrying once with the failure as handoff notes"
        advice = ("You ran out of steps last time: plan first, work in fewer, bigger steps, report progress, and call "
                  "finish before the limit." if d.kind == "step_limit" else
                  "Call tools with valid arguments (check each tool's required fields) and end with the finish tool. "
                  "Don't answer in plain text.")
    extra = f" ({why_not}, so the same tier)" if why_not and d.action == "upgrade" else ""
    t.handoff_notes = (f"Automatic recovery, attempt {retries_used(t) + 1}: your last try failed because of {d.why}{extra}. "
                       f"{advice}\nWhat the last try reported:\n{quoted(summary)}") \
        + ("\n\n" + t.handoff_notes if t.handoff_notes else "")
    _record(org, t, a, d, action, tier=tier)
    org.log(a, "system", f"FAILED {t.id} \"{t.title}\" ({d.why}): {how}.")
    org._feed("hr", f"Auto-recovery: {a.name}'s task {t.id} \"{t.title}\" failed ({d.why}); {how}{extra}.",
              from_id="system")
    org.audit("system", "auto_recover", a.id, {"kind": d.kind, "action": action, "tier": tier or None}, task_id=t.id)
    org._deliver(t, a)
    return True, ""
