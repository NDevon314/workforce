from __future__ import annotations

from .base import Provider, ProviderError, Reply, ToolCall


def make_provider(tier_cfg: dict, cfg: dict, runtime=None) -> Provider:
    kind = tier_cfg["provider"]
    if kind == "anthropic":
        from .anthropic import AnthropicProvider
        return AnthropicProvider(tier_cfg, cfg, runtime)
    if kind in ("codex", "codex_agent"):   # codex_agent: the same brain in Workforce's own tool loop
        from .codex_login import CodexLoginProvider
        return CodexLoginProvider(tier_cfg, cfg, runtime)
    if kind == "ollama":
        from .ollama import OllamaProvider
        return OllamaProvider(tier_cfg, cfg["ollama"], runtime)
    if kind == "mock":
        from .mock import MockProvider
        return MockProvider(tier_cfg, cfg, runtime)
    raise ValueError(f"No chat provider for '{kind}' (claude_code workers use their own runtime)")


__all__ = ["make_provider", "Provider", "ProviderError", "Reply", "ToolCall"]
