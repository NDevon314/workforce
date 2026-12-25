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


def chosen(cfg, a):
    """The name of the model this person is set to, leaving out any that covers for it at the moment."""
    return label(settings(cfg, a, route(cfg, a)))


def family(cfg, a):
    kind = real_provider(cfg["tiers"].get(route(cfg, a), {}))
    return "claude" if kind in PAID else "gpt" if kind in GPT else "local"


def find(rows, said):
    """The option meant by "Opus 5.6", "claude-opus-5-6", "opus" or "default", or None if it's none or several of them."""
    def plain(s):
        s = re.sub(r"(?<=\d)-(?=\d)", ".", s.strip().lower())
        return s.replace("-", " ").removeprefix("claude ").strip()
    want = plain(said)
    if want in ("default", "use default"):
        return next(r for r in rows if not r["id"])
    rows = [r for r in rows if r["id"]]
    hits = [r for r in rows if plain(r["label"]) == want] or [r for r in rows if plain(r["label"]).startswith(want + " ")]
    return hits[0] if len(hits) == 1 else None


MANY = (r"\b(all|every\w*|staff|agents|team|people|them|workers|leaders|both|models|claude|gpt|local)\b"
        # "the team lead" is one person; so is whoever comes after "only" or "just" in "use it as much as possible, only for..."
        r"(?! (?:team )?(?:lead|leader|manager|head|director|engineer|developer|designer|writer|researcher|analyst|assistant)\b)"
        r"|^(?!.*\b(?:only|just)\b).*\b(?:maximi[sz]e|as much as possible|everywhere|wherever)\b")
BACK = r"\b((?:put|switch|change|move|set|go|turn)\b[^.]*\bback|default|usual|normal|undo|revert|restore)\b"


_GPT = re.compile(r"\bgpt\W*(?=\d)")


def asked_for(text, model, group=False, several=False, question=False):
    """Do these words of the boss's ask for this model? They name it, or, for "default", say to put people or models back;
    not a question about it, and not "don't". Unclear is a no: the boss is asked then, and a yes is enough. This only stops
    a request about something else; what the boss meant is the Chief of Staff's to read, as with any request. group: it's
    for everyone or everyone on Claude; several: for more than one named person; question: the text is one the boss said yes to."""
    names = [w for w in re.findall(r"[a-z]{3,}", model.lower()) if w not in ("claude", "gpt", "use", "latest")]
    name = r"\b(" + "|".join(map(re.escape, names or [_GPT.sub("gptv", model.strip().lower())])) + ")"
    claude = any(n in HINTS for n in names)
    version = re.search(r"\d+(?:[.-]\d+)+", model) if claude else None
    default = model.strip().lower() in ("default", "use default")
    # "Claude Opus" and "GPT 6" name a model, not the people who run on Claude or GPT.
    text = re.sub(r"\bclaude(?=\W+(?:" + "|".join(HINTS) + r")\b)", "", _GPT.sub("gptv", text.lower().replace("\u2019", "'")))
    for s in re.split(r"(?<=[.!?;])\s+(?!\d)|\n+", text):
        if not question and re.match(r"\W*(how|which|what|who|why|tell me|should|would|is|are)\b", s):
            continue
        hits = [] if not claude and _another(s, _GPT.sub("gptv", model.lower())) else list(re.finditer(name, s))
        if default:                 # "the default currency" isn't about staff: people, a model, or "back to default" must be there
            about = re.search(MANY + r"|\bmodel\b|\b(?:to|on) (?:the |their |its )?(?:default|normal|usual)\b", s)
            hits = [*hits, *re.finditer(BACK, s)] if about else []
        if any(_wanted(s, h, version) for h in hits) and (
                not (group or several) or re.search(MANY, text) or (several and re.search(r"\band\b|&", s))):
            return True
    return False


def _another(s, model):
    """Do these words name another GPT version, or another version or size of a local model ("qwen2.5-coder:7b")?"""
    line = re.match(r"\W*([a-z]+)", model)
    for number in ((re.escape(line[1]) + r"\W?(\d+(?:\.\d+)*)",) if line else ()) + (r"(\d+(?:\.\d+)?)b\b",):
        ours, theirs = re.findall(number, model), re.findall(number, s)
        if ours and theirs and not set(ours) & set(theirs):
            return True
    return False


def _wanted(s, hit, version):
    """Is this mention of a model the one asked for: not refused, not the one to move away from, no other version?"""
    before = s[:hit.start()]
    if re.search(r"\b(don't|dont|do not|never|not|no|nobody|without|stop|avoid)\b(?:\W+\w+){1,2}"
                 r"(?:(?!\b(?:put|switch|move|change|use|give)\b)[^,;:])*$"
                 r"|\b(don't|dont|not|no|never|without|stop|avoid|from|off|than|over|instead of)\W+$", before):
        return False
    theirs = re.match(r"\W*(?:v|version)?\W*(\d+(?:[ .-]+\d+)*)", s[hit.end():])
    return not (version and theirs) or re.findall(r"\d+", theirs[1]) == re.findall(r"\d+", version[0])


def said_yes(answer):
    """A plain yes to a question, with no conditions: "Yes", "ok do it", "A) Yes, all of them"."""
    s = re.sub(r"^\W*(?:\w\W*[).:\u00b7]\s*)?", "", answer.strip().lower())
    return bool(re.match(r"(y|yes|yep|ya|yeah|yup|ok|okay|sure|correct|fine|go|go ahead|go for it|do it|please do|sounds good)\b", s)) \
        and not re.search(r"\b(but|except|only|not|don'?t|later|wait|until|if|unless|instead)\b", s)


def outcome(got, local, ids=False):
    """What Org.change_models did, in words: for the tool and for the chat. local: the business is in Local mode."""
    out = [f"- {a.name}{f' ({a.id})' if ids else ''}: {old} to {new}" for a, old, new in got["changed"]]
    out = ["Changed, from their next step or task on:", *out] if out else ["Nothing was changed."]
    if got["same"]:
        out.append("Already on it: " + ", ".join(a.name for a in got["same"]) + ".")
    out += [f"Not possible for {a.name}, who can use: {', '.join(names) or 'nothing else'}." for a, names in got["no"]]
    if got["changed"] and local:
        out.append("The business is in Local mode, so Claude and GPT choices only take effect once Local mode is off.")
    return "\n".join(out)


def options(org, a):
    cfg = org.cfg
    tiers, hiring = cfg["tiers"], cfg["hiring"]
    names = ([hiring["top_tier"], *hiring["leader_tiers"]] if a.kind == "leader" else hiring["worker_tiers"])
    rows = []

    def add(key, title, hint):
        rows.append(dict(id=key, label=title, hint=hint, selected=key == a.model_choice))

    add("", "Use default", "Follow the role's model, currently " + label(tiers.get(a.tier, {})) + ".")
    seen = set()
    if real_provider(tiers.get(route(cfg, a), {})) == "codex_agent":      # an engineer stays one when they move to Claude
        names = sorted(names, key=lambda n: real_provider(tiers.get(n, {})) != "claude_code")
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
