"""GPT covers for Claude when the Claude plan hits its limit (the `codex.backup` switch).

The limit is noted on the shared ledger, because every business on this computer uses the one plan. Until it resets,
each step on a Claude tier runs on the GPT tier that stands in for it (`gpt_backup_for`). A limit on one model only
moves the tiers on that model. Nobody's own tier changes, and
the choice is made again at every step, so work is back on Claude as soon as it resets. When GPT can't take it, the
Claude error stands and the work is parked as it is without a backup.

The same stand-ins work while Claude can't be reached at all (no API key, no sign-in): see `missing`."""
from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

from . import infra
from .compute import _model_match
from .config import GPT, PAID, real_provider
from .providers import ProviderError, codex_login

if TYPE_CHECKING:
    from .models import Agent
    from .org import Org

MODELS = ("fable", "opus", "sonnet", "haiku")      # each can have a limit of its own
UNKNOWN_S = 1800      # the limit's reset time isn't known: try Claude again after this long
clock = time.time


# ---------------------------------------------------------------------------------------------- the limit
def model_of(org: "Org", tier: str, agent=None) -> str:
    """fable, opus, sonnet or haiku: whose own limit this tier is under, besides the plan's general one."""
    from .model_picker import settings
    tc = settings(org.cfg, agent, tier) if agent else org.cfg["tiers"].get(tier, {})
    model = str(tc.get("model") or "").lower()
    return next((m for m in MODELS if m in model), "")


def _active(org: "Org", now: float | None = None) -> dict:
    """The limits in force: "" is the plan's general one, "opus" is for that model only."""
    now = now or clock()
    return {k: lim for k, lim in (org.ledger.claude_limit.get("limits") or {}).items() if lim["until"] > now}


def limits(org: "Org") -> set[str]:
    """Which models' own limits are reached now; "" stands for the plan's general one."""
    return set(_active(org))


def limited_until(org: "Org", now: float | None = None, tier: str | None = None, agent=None) -> float:
    """When work goes back to Claude (on this tier), or 0 when no limit of the Claude plan stops it."""
    return max([lim["until"] for k, lim in _active(org, now).items() if not k or tier is None or k == model_of(org, tier, agent)]
               or [0.0])


def on_plan(org: "Org", tier: str) -> bool:
    """A Claude tier that runs on the Claude plan sign-in, not on an API key."""
    kind = real_provider(org.cfg["tiers"].get(tier, {}))
    if kind == "claude_code":
        return bool(org.cfg["claude_code"].get("use_subscription", True)) or not os.environ.get(
            org.cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY"))
    return kind in PAID and org.claude_via == "login"


def note_limit(org: "Org", text: str, resets: float = 0.0, model: str = "") -> None:
    """The Claude plan's limit was hit: remember until when, and let GPT take over in every business. `model`: it's that
    model's own limit, so the others carry on."""
    now, led = clock(), org.ledger
    if not resets and not model:
        resets = max([float(w["resets_at"]) for w in led.plan_view(now)["windows"].values()
                      if w.get("resets_at") and w.get("status") == "rejected"] or [0.0])
    resets = resets or infra.reset_time(text, now)
    active = _active(org, now)
    if model not in active or resets > active[model]["resets"]:
        until = max(resets, now) + 60 if resets else now + UNKNOWN_S
        led.claude_limit = {"limits": {**active, model: {"until": until, "resets": resets, "text": text}},
                            "picks": led.claude_limit.get("picks") or {} if active else {}}
    for o in led.orgs:
        tick(o)


def step_failed(org: "Org", tier: str, e: ProviderError) -> bool:
    """A step on `tier` failed. Note the Claude plan's limit, and say whether that was why."""
    if e.limit != "claude" or not on_plan(org, tier):
        return False
    note_limit(org, str(e), e.resets_at, getattr(e, "limit_model", ""))
    return True


def run_failed(org: "Org", tier: str, result: str) -> None:
    """A whole-agent run (Claude Code) ended blocked: its result is the plan's limit message when that's why."""
    if on_plan(org, tier) and infra.plan_limit(result):
        note_limit(org, result, model=infra.limit_model(result))


def claude_error(org: "Org") -> ProviderError | None:
    """The limit error Claude gave, for a step GPT couldn't do either: the general limit's when there is one."""
    limits = _active(org) or org.ledger.claude_limit.get("limits") or {}
    if not limits or missing(org):
        return None
    lim = limits.get("") or max(limits.values(), key=lambda x: x["until"])
    e = ProviderError(lim["text"])
    e.limit, e.resets_at = "claude", lim["resets"]
    return e


# ---------------------------------------------------------------------------------------------- no Claude at all
def missing(org: "Org") -> bool:
    """No API key and no Claude Code sign-in (org._check_claude_access)."""
    return bool(getattr(org, "claude_key_missing", False))


def primary(org: "Org") -> bool:
    return bool(org.cfg.get("codex", {}).get("primary"))


def can_stand_in(org: "Org") -> bool | None:
    """May GPT do Claude's work while Claude is missing? The switch is on and Codex is signed in; a reached limit doesn't
    change that. None: Codex hasn't said yet."""
    if not (primary(org) or org.cfg.get("codex", {}).get("backup")) or not any(
            real_provider(tc) in GPT and tc.get("gpt_backup_for") for tc in org.cfg["tiers"].values()):
        return False
    ready = codex_login.login_ready(org.cfg)        # also asks Codex again when the answer is old
    return None if not ready and codex_login.still_asking(org.cfg) else ready


def local_model(org: "Org", tier: str) -> str | None:
    """A local fallback of this tier that can answer now: its model is on an Ollama machine that's up."""
    fallbacks = org.cfg["tiers"].get(tier, {}).get("local_fallback") or []
    for name in [fallbacks] if isinstance(fallbacks, str) else fallbacks:
        tc = org.cfg["tiers"].get(name, {})
        model = str(tc.get("model") or "")
        if (real_provider(tc) == "ollama" and org.cfg["ollama"].get("enabled") and not org.compute.reserved()
                and any(h.up and h.models and _model_match(model, h.models)
                        for h in org.compute.candidates("ollama", model, tc.get("host")))):
            return name
    return None


# ---------------------------------------------------------------------------------------------- GPT instead
def _stand_in(org: "Org", tier: str) -> str | None:
    return next((n for n, tc in org.cfg["tiers"].items()
                 if real_provider(tc) in GPT and tier in (tc.get("gpt_backup_for") or [])), None)


def cover(org: "Org", tier: str, now: float | None = None, agent=None, task=None) -> str | None:
    """The GPT tier standing in for this Claude tier right now, or None: no limit, switched off, or GPT can't run.
    With Claude missing it's there for as long as that lasts; while GPT is at its own limit, a local model that can
    answer goes first, else the GPT tier says when it's back and the work waits for that.
    While GPT is eased off (gpt_pace.py) it only covers for what can't wait. `task`: when it isn't the agent's current one."""
    if org.brain_mode == "local":
        return None
    if agent and getattr(org.tasks.get(agent.current_task_id), "needs_claude", False) and not primary(org):
        return None
    if primary(org):
        return _stand_in(org, tier) if real_provider(org.cfg["tiers"].get(tier, {})) in PAID else None
    if not org.cfg.get("codex", {}).get("backup"):
        return None
    if missing(org):
        if real_provider(org.cfg["tiers"].get(tier, {})) not in PAID or not can_stand_in(org):
            return None
        gpt = _stand_in(org, tier)
        if gpt and codex_login.gpt_ready(org.cfg):
            return gpt
        return local_model(org, tier) or gpt
    if not limited_until(org, now, tier, agent) or not on_plan(org, tier):
        return None
    from . import gpt_pace
    gpt = _stand_in(org, tier)
    return gpt if gpt and codex_login.gpt_ready(org.cfg) and not gpt_pace.holds(org, agent, task) else None


def too_soon(org: "Org", key: str, stopped_ts: float, now: float) -> bool:
    """Has GPT taken this over before, and is it too soon to try again?"""
    n = (org.ledger.claude_limit.get("picks") or {}).get(key, 0)
    return bool(n) and now - stopped_ts < 120 * 4 ** (n - 1)


def picks_up(org: "Org", a: "Agent | None", tier: str, key: str, why: str, stopped_ts: float, now: float) -> bool:
    """Can GPT take over work the Claude limit stopped? Straight away the first time. If that fails too, again after 2
    minutes, 8, 32 and so on, so a GPT that doesn't work can't send the same work round and round."""
    if getattr(org.tasks.get(key), "needs_claude", False):
        return False
    if not a or not a.alive or not infra.plan_limit(why):
        return False
    from . import gpt_pace
    tier = org.effective_for(tier)
    if real_provider(org.cfg["tiers"].get(tier, {})) in GPT:       # GPT staff whose work ran on Claude (gpt_pace.py)
        gpt = tier if codex_login.gpt_ready(org.cfg) and not gpt_pace.holds(org, a, org.tasks.get(key)) else None
    else:
        gpt = cover(org, tier, now, a, org.tasks.get(key))
    if not gpt or real_provider(org.cfg["tiers"][gpt]) not in GPT:
        return False
    if too_soon(org, key, stopped_ts, now):
        return False
    picks = org.ledger.claude_limit.setdefault("picks", {})
    picks[key] = picks.get(key, 0) + 1
    return True


# ---------------------------------------------------------------------------------------------- telling people
def _when(ts: float, now: float) -> str:
    t, clock_s = time.localtime(ts), time.strftime("%I:%M %p", time.localtime(ts)).lstrip("0")
    if t[:3] == time.localtime(now)[:3]:
        return clock_s
    return f"{time.strftime('%A' if ts - now < 6 * 86400 else '%B %d', t)}, {clock_s}"


def tick(org: "Org") -> None:
    """Keep the cards right, and say once in the feed that GPT took over."""
    now = clock()
    for rt in list(org.runtimes.values()):
        rt.effective_tier()
    active = _active(org, now)
    if primary(org) or not active or missing(org):       # with no Claude at all, a saved limit of its plan is no news
        return
    from .model_picker import route
    covered = {model_of(org, t, a) for a in org.agents.values() if a.alive
               and cover(org, t := org.effective_for(route(org.cfg, a)), now, a)}
    for model, lim in active.items():
        if not covered or model and ("" in active or model not in covered):
            continue                             # a model's own limit is news only when it's what stops that model
        said, resets = org.gpt_cover_said.get(model), lim["resets"]
        if said is not None and not (said and resets > said + 3600):   # a later limit (the weekly one) is news
            continue
        org.gpt_cover_said = {**org.gpt_cover_said, model: resets}
        org._dirty = True
        what, who = (f"Claude's {model.title()} limit", model.title()) if model else ("Claude's plan limit", "it")
        org._feed("system", f"{what} is reached until {_when(resets, now)}, so GPT is covering for {who}." if resets
                  else f"{what} is reached, so GPT is covering for {who} until the limit resets.", from_id="system")


def claude_worked(org: "Org", tier: str, agent=None) -> None:
    """A model call on this tier went through. After a limit, that's the proof that Claude is back: say so once."""
    led = org.ledger
    if not (led.claude_limit or any(o.gpt_cover_said for o in led.orgs)) or not on_plan(org, tier):
        return
    over = {"", model_of(org, tier, agent)} - set(_active(org))      # another model's own limit isn't proved over by this one
    left = {k: lim for k, lim in (led.claude_limit.get("limits") or {}).items() if k not in over}
    led.claude_limit = {**led.claude_limit, "limits": left} if left else {}
    for o in led.orgs:
        o._dirty = True
        for model in sorted(over & set(o.gpt_cover_said)):
            o.gpt_cover_said = {k: v for k, v in o.gpt_cover_said.items() if k != model}
            o._feed("system", f"Claude{chr(39) + 's ' + model.title() if model else ''} is back, so GPT has stopped "
                              "covering for it.", from_id="system")
