"""Personal model selection. The stored id is a configured route plus an optional Claude model."""
import re

from .config import GPT, PAID, real_provider, tier_available
from .compute import _model_match

CLAUDE = {            # the newest of each line; learn() keeps it up to date (model_updates.py)
    "claude-fable-5-2": ("Claude Fable", "Advanced reasoning. Uses more of your Claude limit."),
    "claude-opus-5-6": ("Claude Opus", "Strong reasoning for complex work. Uses more of your Claude limit."),
    "claude-sonnet-5-6": ("Claude Sonnet", "Balanced for everyday work. Uses less than Opus."),
    "claude-haiku-5-5": ("Claude Haiku", "Fast and light for simpler work."),
}


HINTS = {key.split("-")[1]: value for key, value in CLAUDE.items()}
CLAUDE_ID = re.compile(r"claude-([a-z]+)-(\d{1,2}(?:-\d{1,2})?)")


def learn(models):
    """The current Claude models, as just read from Claude's own list. Lines Workforce doesn't know stay out."""
    found = {m[1]: key for key in models if (m := CLAUDE_ID.fullmatch(key)) and m[1] in HINTS}
    for old in [key for key in CLAUDE if key.split("-")[1] in found]:
        new = found[old.split("-")[1]]
        if _version(new) > _version(old):
            del CLAUDE[old]
            CLAUDE[new] = HINTS[new.split("-")[1]]


def _version(model):
    m = CLAUDE_ID.fullmatch(model)
    return tuple(int(x) for x in m[2].split("-")) if m else ()


def claude_name(model):
    m = CLAUDE_ID.fullmatch(model)
    return f"Claude {m[1].title()} {m[2].replace('-', '.')}" if m else ""


def route(cfg, a):
    name = a.model_choice.rpartition(":")[0]
    return name if name in cfg["tiers"] else a.tier


def settings(cfg, a, tier):
    tc = cfg["tiers"].get(tier, {})
    name, _, model = a.model_choice.rpartition(":")
    if name == tier and CLAUDE_ID.fullmatch(model) and real_provider(tc) in PAID:
        return {**tc, "model": model}
    return tc


def label(tc):
    kind = real_provider(tc)
    model = str(tc.get("model") or "")
    if kind in PAID:
        return claude_name(model) or next((title for key, (title, _) in CLAUDE.items() if key.split("-")[1] in model.lower()), model or "Claude")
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
            mine = a.model_choice.rpartition(":")[2]
            lines = dict(sorted(CLAUDE.items(), key=lambda x: list(HINTS).index(x[0].split("-")[1])))
            if CLAUDE_ID.fullmatch(mine) and mine not in lines:       # an earlier version they were given stays theirs
                lines[mine] = ("", "Earlier version, chosen for this person.")
            for model, (_, hint) in lines.items():
                add(name + ":" + model, claude_name(model), hint)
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
