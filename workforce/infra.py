"""Tell infrastructure failures apart from a worker's own.

Ollama or ComfyUI being down, a ComfyUI that needs a restart, waiting for the shared GPU, or the Claude or ChatGPT
plan's limit are not the worker's fault. Workforce doesn't count them against the worker, won't let leaders fire or replace
someone for them, and retries the blocked task when the service is back."""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta

# (service, how to say it, pattern). The first match wins, so specific services come before the generic ones.
_RULES: list[tuple[str, str, re.Pattern]] = [(s, say, re.compile(p, re.I | re.S)) for s, say, p in [
    ("gpu", "waiting for the GPU", r"waiting for (?:the|a free) gpu"),
    ("comfyui", "ComfyUI needing a restart", r"comfyui needs a restart"),
    ("comfyui", "ComfyUI being down",
     r"comfyui (?:unreachable|timed out)|comfyui on \S+ isn't running|no comfyui machine"
     r"|comfyui error:[^\n]{0,200}(?:connect|refused|timed? ?out|\b50\d\b)"),
    ("ollama", "the model not being installed in Ollama", r"ollama[^\n]{0,200}model ['\"]?[\w.:/-]+['\"]? not found"),
    ("ollama", "Ollama being unreachable",
     r"no ollama machine reachable"
     r"|ollama (?:call failed|error)[^\n]{0,300}(?:connect|refused|unreachable|timed? ?out|timeout|\b50\d\b)"
     r"|ollama[^\n]{0,80}(?:unreachable|not reachable|isn't running|is not running|not running|refused|econnrefused"
     r"|fetch failed|timed? ?out)"
     r"|11434[^\n]{0,60}(?:refused|econnrefused|unreachable|fetch failed)"
     r"|(?:econnrefused|connection refused|connecterror|failed to connect|fetch failed)[^\n]{0,120}11434"),
    ("gpt", "the ChatGPT plan's usage limit",
     r"(?:chatgpt|codex|\bgpt\b)(?:(?!claude)[^\n]){0,200}(?:usage|plan.s) limit|you.{1,3}ve hit your usage limit[^\n]{0,200}chatgpt"),
    ("gpt", "OpenAI being overloaded",
     r"(?:chatgpt|codex|\bgpt\b)(?:(?!claude)[^\n]){0,300}(?:at capacity|overloaded|too many requests|rate[ _-]?limit|\b429\b)"),
    ("claude", "the Claude plan's rate limit",
     r"rate[ _-]?limit|usage limit|too many requests|\b429\b|overloaded_error|\b529\b|(?:5-hour|weekly) limit"
     r"|(?:usage|plan|session) limit reached|session limit|hit your [^\n]{0,40}limit"),
    ("service", "a local service being unreachable",
     r"econnrefused|connection refused|connecterror|connecttimeout|all connection attempts failed|server disconnected"
     r"|remoteprotocolerror"),
]]


def cause(text: str) -> tuple[str, str] | None:
    """(service, plain description) when the text describes an infrastructure failure, else None.
    service: ollama | comfyui | gpu | gpt | claude | service."""
    if not text:
        return None
    for service, say, pat in _RULES:
        if pat.search(text):
            return service, say
    return None


def describe(text: str) -> str:
    c = cause(text)
    return c[1] if c else ""


def service_of(text: str) -> str:
    c = cause(text)
    return c[0] if c else ""


# The Claude plan's own limit, in Claude Code's words: not a 429, an overload, or another site's limit in a long report.
_PLAN_LIMIT = re.compile(r"(?:hit|reached) your (?:[\w-]+ ){0,3}limit"
                         r"|claude[^\n]{0,20} (?:usage|session|5-hour|weekly) limit reached|out of (?:extra )?usage", re.I)
_RESETS = re.compile(r"resets?(?: at)? (?:([a-z]{3})[a-z]* (\d{1,2})(?:,| at)? )?(\d{1,2})(?::(\d\d))? ?(am|pm)\b", re.I)


def plan_limit(text: str) -> bool:
    return len(text or "") < 1000 and bool(_PLAN_LIMIT.search(text or ""))


def reset_time(text: str, now: float | None = None) -> float:
    """When a plan limit resets, from its message ("resets 3:40pm (America/Vancouver)", "resets Dec 20, 3pm"; Claude Code
    uses this computer's own time zone). 0 when it doesn't say."""
    now = now or time.time()
    m = _RESETS.search(text or "")
    if not m:
        return 0.0
    mon, day, hour, minute, ap = m.groups()
    today = datetime.fromtimestamp(now)
    try:
        at = today.replace(hour=int(hour) % 12 + (12 if ap.lower() == "pm" else 0), minute=int(minute or 0), second=0,
                           microsecond=0)
        if mon:
            at = at.replace(month=datetime.strptime(mon, "%b").month, day=int(day))
            if at < today - timedelta(days=1):
                at = at.replace(year=at.year + 1)
        elif at < today - timedelta(minutes=15):   # a time that has only just passed is today's, not tomorrow's
            at += timedelta(days=1)
    except ValueError:
        return 0.0
    return at.timestamp()


# Leaders moving people between tiers "to avoid the GPU": the scheduler already makes Ollama and ComfyUI take turns.
GPU_DODGE = re.compile(
    r"(?:avoid|dodge|free up|free the|clear|conflict|contention|compet|clash|shar)[^.\n]{0,40}(?:gpu|vram|comfy|graphics card)"
    r"|(?:gpu|vram|comfy|graphics card)[^.\n]{0,40}(?:conflict|contention|clash|compet|busy|free up|is free)", re.I)
