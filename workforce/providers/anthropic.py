from __future__ import annotations

import asyncio
import os

import anthropic

from .. import ultra
from .base import Provider, ProviderError, Reply, ToolCall

_client: anthropic.AsyncAnthropic | None = None
_sem: asyncio.Semaphore | None = None
_settings = {"api_key_env": "ANTHROPIC_API_KEY", "max_concurrent": 4}


def configure(cfg: dict) -> None:
    global _client, _sem
    _settings.update(cfg.get("anthropic", {}))
    from ..secrets import register_secret_names
    register_secret_names(_settings["api_key_env"], cfg.get("web", {}).get("brave_api_key_env", ""))
    _client, _sem = None, None


def has_key() -> bool:
    return bool(os.environ.get(_settings["api_key_env"]))


def _get_client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        key = os.environ.get(_settings["api_key_env"])
        if not key:
            raise ProviderError(f"No Claude API key: set {_settings['api_key_env']} (from console.anthropic.com).")
        _client = anthropic.AsyncAnthropic(api_key=key, max_retries=4)
    return _client


def _get_sem() -> asyncio.Semaphore:
    """Caps simultaneous Claude calls so a big org doesn't trip rate limits."""
    global _sem
    if _sem is None:
        _sem = asyncio.Semaphore(max(1, int(_settings.get("max_concurrent", 4))))
    return _sem


def to_anthropic(messages: list[dict]) -> list[dict]:
    """Neutral messages -> Anthropic Messages API format (merging consecutive same-role turns)."""
    out: list[dict] = []

    def push(role: str, blocks: list[dict]) -> None:
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": blocks})

    for m in messages:
        if m["role"] == "user":
            text, cut = m["content"] or "(empty)", m.get("steady") or 0
            push("user", [*([{"type": "text", "text": text[:cut], "cache_control": {"type": "ephemeral"}}] if cut else []),
                          {"type": "text", "text": text[cut:]}])
        elif m["role"] == "assistant":
            blocks: list[dict] = []
            if m.get("text"):
                blocks.append({"type": "text", "text": m["text"]})
            for c in m.get("tool_calls", []):
                blocks.append({"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]})
            push("assistant", blocks or [{"type": "text", "text": "(no response)"}])
        elif m["role"] == "tool":
            push("user", [
                {"type": "tool_result", "tool_use_id": r["id"], "content": r["content"] or "(empty)",
                 **({"is_error": True} if r.get("is_error") else {})}
                for r in m["results"]
            ])
    return out


class AnthropicProvider(Provider):
    """Claude API tiers. With no API key but a signed-in Claude Code, each call runs on the subscription instead
    (decided per call, so adding or removing a key takes effect without restarting anyone)."""
    name = "anthropic"

    def __init__(self, tier_cfg: dict, cfg: dict | None = None, runtime=None):
        super().__init__(tier_cfg)
        self.cfg = cfg or {}
        self.rt = runtime
        self._login = None

    async def via(self) -> str:
        if has_key() or not self.cfg or self.cfg.get("mock_mode"):
            return "api"
        from .claude_login import login_ready
        return "login" if await asyncio.to_thread(login_ready, self.cfg) else "api"

    async def chat(self, system: str, messages: list[dict], tools: list[dict]) -> Reply:
        if await self.via() == "login":
            if self._login is None:
                from .claude_login import ClaudeLoginProvider
                self._login = ClaudeLoginProvider(self.tier_cfg, self.cfg, self.rt)
            return await self._login.chat(system, messages, tools)
        conv = to_anthropic(messages)
        # Prompt caching: tools + system are stable; also cache the growing conversation prefix.
        if conv and conv[-1]["content"]:
            conv[-1]["content"][-1] = {**conv[-1]["content"][-1], "cache_control": {"type": "ephemeral"}}
        tool_specs = [dict(t) for t in tools]
        if tool_specs:
            tool_specs[-1] = {**tool_specs[-1], "cache_control": {"type": "ephemeral"}}
        kwargs = dict(
            model=self.model,
            max_tokens=self.max_tokens,
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=conv,
        )
        if tool_specs:
            kwargs["tools"] = tool_specs
        try:
            client = _get_client()
            async with ultra.slot(_get_sem(), int(_settings.get("max_concurrent", 4)), self.rt):
                resp = await client.messages.create(**kwargs)
        except anthropic.AuthenticationError as e:
            raise ProviderError(f"Claude API key rejected ({_settings['api_key_env']}): {e}") from e
        except anthropic.APIError as e:
            raise ProviderError(f"Anthropic API error: {e}") from e
        reply = Reply()
        texts = []
        for block in resp.content:
            if block.type == "text":
                texts.append(block.text)
            elif block.type == "tool_use":
                reply.tool_calls.append(ToolCall(block.id, block.name, dict(block.input or {})))
        reply.text = "\n".join(texts).strip()
        u = resp.usage
        reply.tokens_in = (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0)
        reply.cached_input_tokens = getattr(u, "cache_read_input_tokens", 0) or 0
        reply.tokens_out = u.output_tokens or 0
        return reply
