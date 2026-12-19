"""Personal model selection. The stored id is a configured route plus an optional Claude model."""
from .config import GPT, PAID, real_provider, tier_available
from .compute import _model_match

CLAUDE = {
    "claude-fable-5-2": ("Claude Fable", "Advanced reasoning. Uses more of your Claude limit."),
    "claude-opus-5-5": ("Claude Opus", "Strong reasoning for complex work. Uses more of your Claude limit."),
    "claude-sonnet-5-5": ("Claude Sonnet", "Balanced for everyday work. Uses less than Opus."),
    "claude-haiku-5-5": ("Claude Haiku", "Fast and light for simpler work."),
}


def route(cfg, a):
    name = a.model_choice.rpartition(":")[0]
    return name if name in cfg["tiers"] else a.tier


def settings(cfg, a, tier):
    tc = cfg["tiers"].get(tier, {})
    name, _, model = a.model_choice.rpartition(":")
    if name == tier and model in CLAUDE and real_provider(tc) in PAID:
        return {**tc, "model": model}
    return tc


def label(tc):
    kind = real_provider(tc)
    model = str(tc.get("model") or "")
    if kind in PAID:
        return next((title for key, (title, _) in CLAUDE.items() if key.split("-")[1] in model.lower()), model or "Claude")
    if kind in GPT:
        return "GPT " + model.lower().removeprefix("gpt-").replace("-", " ").title() if model else "GPT"
    if kind == "cli_agent":
        return (tc.get("agent") or "Local agent").title() + (f" · {model}" if model else "")
    return model or "Default model"


def options(org, a):
    cfg = org.cfg
    tiers, hiring = cfg["tiers"], cfg["hiring"]
    names = ([hiring["top_tier"], *hiring["leader_tiers"]] if a.kind == "leader" else hiring["worker_tiers"])
    rows = []

    def add(key, title, hint):
        rows.append(dict(id=key, label=title, hint=hint, selected=key == a.model_choice))

    add("", "Use default", "Follow the role's model, currently " + label(tiers.get(a.tier, {})) + ".")
    seen = set()
    for name in dict.fromkeys([route(cfg, a), a.tier, *names]):
        if not tier_available(cfg, name):
            continue
        tc = tiers[name]
        kind = real_provider(tc)
        if a.kind == "leader" and kind not in {"anthropic", "ollama", "codex"}:
            continue
        if kind in PAID:
            if "Claude" in seen or (kind == "anthropic" and not cfg.get("mock_mode") and not org.claude_via):
                continue
            for model, (title, hint) in CLAUDE.items():
                add(name + ":" + model, title, hint)
            seen.add("Claude")
            continue
        if kind == "ollama" and not cfg.get("mock_mode"):
            model = tc.get("model")
            if not model or not any(h.up and h.models and _model_match(model, h.models)
                                    for h in org.compute.candidates("ollama", model, tc.get("host"))):
                continue
        title = label(tc)
        if title not in seen:
            add(name + ":", title, "Uses your ChatGPT plan." if kind in GPT else "Runs locally without using a cloud plan.")
            seen.add(title)
    return rows
