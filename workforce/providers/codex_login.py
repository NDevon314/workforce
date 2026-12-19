"""GPT brains on your ChatGPT account, through OpenAI's Codex program (`codex`). No API key needed.

The same idea as claude_login.py: each step is one `codex exec` call, and Workforce runs the tools itself."""
from __future__ import annotations

import os
import shutil
import time

from .base import Provider, ProviderError, Reply

IS_WINDOWS = os.name == "nt"
_status_cache: dict[str, tuple[float, dict]] = {}
KEY_ENVS = ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN")
_limited_until = 0.0        # the ChatGPT plan's limit was hit: no GPT before this time


class GPTLimit(ProviderError):
    """The ChatGPT plan's usage limit was reached. `resets_at`: when it's back (unix seconds), or 0 if unknown."""

    def __init__(self, text: str, resets_at: float = 0.0):
        super().__init__(text)
        self.resets_at = resets_at


def codex_path(cfg: dict) -> str | None:
    """Where the `codex` program is."""
    found = cfg.get("detected_agents", {}).get("codex")
    if found and not str(found).startswith("("):
        return found
    return shutil.which(cfg.get("codex", {}).get("bin", "codex"))


def subscription_env(cfg: dict) -> dict:
    """Hide API keys from Codex, so it can only use your ChatGPT sign-in and never bills a key."""
    env = dict(os.environ)
    for k in KEY_ENVS:
        env.pop(k, None)
    return env


def login_status(cfg: dict, fresh: bool = False) -> dict:
    """Is Codex installed and signed in with ChatGPT? {"loggedIn": bool, "path": ..., "reason": why not}. Cached."""
    raise NotImplementedError


def login_ready(cfg: dict) -> bool:
    return bool(login_status(cfg).get("loggedIn"))


def note_limit(resets_at: float = 0.0) -> None:
    """The ChatGPT plan's limit was hit: leave GPT alone until it resets (30 minutes when the time isn't known)."""
    global _limited_until
    _limited_until = resets_at or time.time() + 1800


def limited_until() -> float:
    """When the ChatGPT plan's limit resets, or 0 when GPT can be used now."""
    return _limited_until if _limited_until > time.time() else 0.0


def gpt_ready(cfg: dict) -> bool:
    """GPT can run right now: switched on, installed, signed in with ChatGPT, and not at its limit."""
    return bool(cfg.get("codex", {}).get("enabled", True)) and not limited_until() and login_ready(cfg)


class CodexLoginProvider(Provider):
    name = "codex"

    def __init__(self, tier_cfg: dict, cfg: dict, runtime=None):
        super().__init__(tier_cfg)
        self.cfg, self.rt = cfg, runtime

    async def chat(self, system: str, messages: list[dict], tools: list[dict]) -> Reply:
        raise NotImplementedError
