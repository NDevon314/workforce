"""Approval gates: risky tool calls wait for the boss to say yes.

`tools.require_approval` lists tool names and/or categories. A gated call asks the boss a one-tap question
(A) Approve / B) Deny / C) Approve always) and waits. "Approve always" remembers that exact action for the company."""
from __future__ import annotations

import json
import re

from ..config import METERED, real_provider
from ..secrets import redact
from ..yesno import picked, plain_yes, words
from .improve import said_yes

# Category -> the tools it covers. Some categories have no tool yet; they still mean something for Claude Code
# workers (shell) or are kept so a config that names them stays valid.
CATEGORIES: dict[str, set[str]] = {
    "shell": {"run_command"},                       # any shell command (which can also delete files or post to the web)
    "delete": {"cancel_task", "cancel_routine"},    # throwing away work; there is no file-delete tool (that's shell)
    "web_post": set(),                              # no tool sends data to websites today (shell `curl` is under shell)
    "hire": {"hire", "insert_layer", "research_many"},   # adding people (research_many may hire temporary staff)
    "fire": {"fire"},
    "spend": set(),                                 # moving someone onto a paid tier (Claude or GPT): see SPEND_TIER_ARG
}
# spend: these tools put someone on the tier named by this argument; gated when that tier is paid (Claude or GPT).
SPEND_TIER_ARG = {"set_tier": "tier", "hire": "tier", "insert_layer": "tier", "promote": "tier", "fire": "new_tier"}
CATEGORY_LABELS = {
    "shell": "Run shell commands",
    "delete": "Cancel tasks or routines",
    "web_post": "Send data to websites",
    "hire": "Hire people",
    "fire": "Fire people",
    "spend": "Put someone on a paid tier (Claude or GPT)",
}
# Arguments that identify "the same action" for "approve always". Other tools: every argument except free text.
KEY_ARGS = {
    "run_command": ("command", "cwd"),
    "hire": ("kind", "title", "tier", "assists"),
    "insert_layer": ("title", "tier", "over"),
    "fire": ("agent_id", "replace", "new_tier"),
    "set_tier": ("agent_id", "tier"),
    "promote": ("agent_id", "tier"),
    "cancel_task": ("task_id",),
    "cancel_routine": ("routine_id",),
    "research_many": ("assignee_tier",),
}
FREE_TEXT = {"reason", "description", "charter", "brief", "override_reason", "message", "text"}
ARGS_SHOWN = 600      # characters of each argument shown to the boss


def known_names() -> set[str]:
    """Categories plus every tool name Workforce has."""
    from . import (COACH_TOOLS, COMFY_TOOLS, COMMS_TOOLS, EMAIL_TOOLS, LEADER_TOOLS, LESSON_TOOLS, OLLAMA_TOOLS,
                   READ_TOOLS, SHELL_TOOLS, TABLE_TOOLS, WEB_TOOLS, WORKER_COMMS, WRITE_TOOLS)
    every = [*COACH_TOOLS, *COMFY_TOOLS, *COMMS_TOOLS, *EMAIL_TOOLS, *LEADER_TOOLS, *LESSON_TOOLS, *OLLAMA_TOOLS,
             *READ_TOOLS, *SHELL_TOOLS, *TABLE_TOOLS, *WEB_TOOLS, *WORKER_COMMS, *WRITE_TOOLS]
    return set(CATEGORIES) | {t.name for t in every}


def wanted(cfg: dict) -> list[str]:
    raw = (cfg.get("tools") or {}).get("require_approval") or []
    if isinstance(raw, str):
        raw = [x for x in re.split(r"[,\s]+", raw) if x]
    return [str(x).strip().lower() for x in raw if str(x).strip()]


def shell_gated(cfg: dict) -> bool:
    return any(x in ("shell", "run_command") for x in wanted(cfg))


def _paid(cfg: dict, tier) -> bool:
    tc = (cfg.get("tiers") or {}).get(str(tier or ""))
    return bool(tc) and real_provider(tc) in METERED


def replaces(args: dict) -> bool:
    """Does this fire call ask for a replacement? Only when it says so; a small model may write "true" as text."""
    return str((args or {}).get("replace")).strip().lower() == "true"


def _tier_used(cfg: dict, name: str, args: dict):
    """The tier this call puts someone on, including the default the org picks when no tier is given."""
    args = args or {}
    if name == "fire" and not replaces(args):
        return None  # new_tier is ignored unless someone is hired
    tier = args.get(SPEND_TIER_ARG.get(name, ""))
    if tier:
        return tier
    h = cfg.get("hiring") or {}
    if name == "hire":
        key = "leader_tiers" if args.get("kind") == "leader" else "worker_tiers"
        return (h.get(key) or [None])[0]
    if name in ("insert_layer", "promote"):
        return (h.get("leader_tiers") or [None])[0]
    return None


def needs_approval(cfg: dict, name: str, args: dict) -> str:
    """Why this call needs the boss's approval (a category or the tool's own name), or "" when it doesn't."""
    args = args or {}
    for item in wanted(cfg):
        if item == name:
            return name
        if name in CATEGORIES.get(item, ()):
            return item
        if item == "hire" and name == "fire" and replaces(args):
            return "hire"                       # firing with a replacement hires someone new
        if item == "spend" and name in SPEND_TIER_ARG and _paid(cfg, _tier_used(cfg, name, args)):
            return "spend"
    return ""


def _norm(v, keep_case: bool = False):
    if isinstance(v, str):
        v = " ".join(v.split())
        return v if keep_case else v.lower()
    if isinstance(v, list):
        return [_norm(x) for x in v]
    return v


def action_key(name: str, args: dict) -> str:
    """The same action, however it's spelled: key arguments only, whitespace and case folded."""
    args = args or {}
    keys = KEY_ARGS.get(name) or tuple(k for k in sorted(args) if k not in FREE_TEXT)
    exact = name == "run_command"           # commands and paths can be case-sensitive: only whitespace is folded
    picked = {k: _norm(args.get(k), keep_case=exact) for k in keys if args.get(k) not in (None, "")}
    if exact:
        picked["cwd"] = _norm(args.get("cwd") or ".", keep_case=True).strip("/\\") or "."
        if said_yes(args.get("background")):     # "always" for a short run doesn't cover one that keeps running
            picked["background"] = True
    return json.dumps(picked, sort_keys=True, default=str)


def _shown(v) -> str:
    text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    # splitlines() also breaks on \u2028, \x85, \x0b...: join on all of them so an argument can't fake an option line
    text = " ⏎ ".join(redact(text).replace("`", "'").splitlines())
    return text if len(text) <= ARGS_SHOWN else text[:ARGS_SHOWN] + f"…[{len(text) - ARGS_SHOWN} more chars]"


def question_text(who: str, name: str, args: dict, why: str) -> str:
    """One line per argument (redacted, truncated), then the one-tap answers the Questions panel turns into buttons."""
    lines = [f"- {k}: `{_shown(v)}`" for k, v in (args or {}).items() if v not in (None, "")]
    label = CATEGORY_LABELS.get(why, why)
    return "\n".join([f"Approve this action? {who} wants to use {name} ({label}).", *lines,
                      *(f"{k}) {label}" for k, label in OPTIONS.items())])


OPTIONS = {"A": "Approve", "B": "Deny", "C": "Approve always (this exact action, in this company)"}


def verdict(answer: str, options: dict | None = None) -> str:
    """approve | always | deny. Only a plain yes runs it; anything else is a no, and the agent reads the boss's words."""
    key = picked(answer, options or OPTIONS)
    if key == "C" or "always" in words(answer) and plain_yes(answer, "always"):
        return "always"
    return "approve" if key == "A" or plain_yes(answer) else "deny"
