"""Provider interface and the neutral message format shared by all brains.

Neutral messages:
  {"role": "user", "content": str}
  {"role": "assistant", "text": str, "tool_calls": [{"id", "name", "args"}]}
  {"role": "tool", "results": [{"id", "name", "content": str, "is_error": bool}]}
"""
from __future__ import annotations

from dataclasses import dataclass, field


class ProviderError(Exception):
    """`limit`: whose plan limit stopped the call ("claude" or "gpt"), if that's why; `resets_at`: when it's back
    (unix seconds), 0 if unknown."""
    limit = ""
    resets_at = 0.0


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "args": self.args}


@dataclass
class Reply:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    subscription: bool = False          # ran on the Claude subscription (Claude Code sign-in), not the API
    plan: dict | None = None            # Claude Code's last rate_limit_info: the subscription's 5-hour / weekly use


class Provider:
    name = "base"
    supports_tools_well = True

    def __init__(self, tier_cfg: dict):
        self.tier_cfg = tier_cfg
        self.model = tier_cfg.get("model", "")
        self.max_tokens = int(tier_cfg.get("max_tokens", 4096))

    async def chat(self, system: str, messages: list[dict], tools: list[dict]) -> Reply:  # pragma: no cover
        raise NotImplementedError
