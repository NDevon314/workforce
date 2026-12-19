"""Tell infrastructure failures apart from a worker's own.

Ollama or ComfyUI being down, a ComfyUI that needs a restart, waiting for the shared GPU, or the Claude or ChatGPT
plan's limit are not the worker's fault. Workforce doesn't count them against the worker, won't let leaders fire or replace
someone for them, and retries the blocked task when the service is back."""
from __future__ import annotations

import re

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
     r"|(?:usage|plan|session) limit reached"),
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


# Leaders moving people between tiers "to avoid the GPU": the scheduler already makes Ollama and ComfyUI take turns.
GPU_DODGE = re.compile(
    r"(?:avoid|dodge|free up|free the|clear|conflict|contention|compet|clash|shar)[^.\n]{0,40}(?:gpu|vram|comfy|graphics card)"
    r"|(?:gpu|vram|comfy|graphics card)[^.\n]{0,40}(?:conflict|contention|clash|compet|busy|free up|is free)", re.I)
