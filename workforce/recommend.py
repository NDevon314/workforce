"""Brain advisor: what local and cloud capacity is ready right now, and which tiers to use for a piece of work."""
from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from .config import GPT, METERED, cloud_ready, real_provider, tier_available
from .local_models import is_off, usable

from .providers.codex_login import gpt_ready

if TYPE_CHECKING:
    from .org import Org

# category -> (keywords, local preference order, cloud preference order)
CATEGORIES = {
    "code": (r"code|app|bug|api|script|website|landing|frontend|backend|test|deploy|python|javascript|database|feature|refactor",
             ["openclaw", "hermes", "local"], ["coder", "senior", "gpt_coder", "gpt_senior"]),
    "images": (r"image|logo|art|picture|illustration|render|photo|visual|banner|icon|hero|thumbnail|mockup",
               ["local"], ["senior", "gpt_senior"]),
    "research": (r"research|market|competitor|analy|sources|trend|survey|study|compare|pricing|customers",
                 ["hermes", "local"], ["senior", "gpt_senior"]),
    "writing": (r"write|copy|blog|email|docs|article|post|script|newsletter|pitch|description|content",
                ["local", "hermes"], ["senior", "junior", "gpt_senior"]),
    "bulk": (r"variation|list|many|bulk|data|csv|summar|clean|format|translate|tag|classif",
             ["local"], ["junior", "gpt_senior"]),
    "leadership": (r"plan|strategy|organi|manage|process|roadmap|department|team|launch|business",
                   ["local_lead"], ["manager", "executive", "gpt_lead"]),
}


def capacity(org: "Org") -> dict:
    hosts = org.compute.status()
    agents = {k: bool(v) for k, v in org.cfg.get("detected_agents", {}).items() if k not in ("claude_code", "codex")}
    return {
        "ollama": [{"name": h["name"], "up": h["up"], "models": usable(org.cfg["ollama"], h["models"])}
                   for h in hosts if h["kind"] == "ollama"],
        "comfyui": [{"name": h["name"], "up": h["up"], "gpu": h["gpu"]} for h in hosts if h["kind"] == "comfyui"],
        "agents": agents,
        "claude_api": bool(org.cfg.get("mock_mode")) or bool(os.environ.get(org.cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY"))),
        "claude_login": getattr(org, "claude_via", None) == "login",   # Claude tiers on the subscription, no key
        "claude_code": bool(org.cfg.get("detected_agents", {}).get("claude_code")),
        "gpt": gpt_ready(org.cfg),   # Codex, signed in with ChatGPT and not at its limit
    }


def tier_status(org: "Org", tier: str) -> dict:
    tc = org.cfg["tiers"][tier]
    rp = real_provider(tc)
    paid = rp in METERED
    ready, why = True, ""
    if rp in GPT:
        ready = gpt_ready(org.cfg)
        why = ("ChatGPT plan, through Codex" if ready else "the ChatGPT plan's limit is reached" if tier_available(org.cfg, tier)
               else "Codex isn't installed and signed in with ChatGPT")
    elif org.cfg.get("mock_mode"):
        ready, why = True, "demo mode"
    elif rp == "anthropic":
        ready = cloud_ready(org.cfg, tier)
        via = getattr(org, "claude_via", None) or ("api" if os.environ.get(
            org.cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY")) else "login")
        why = (("Claude API key set" if via == "api" else "Claude subscription via signed-in Claude Code") if ready
               else "no Claude API key and Claude Code not signed in")
    elif rp == "claude_code":
        ready = tier_available(org.cfg, tier)
        why = "claude CLI installed" if ready else "Claude Code CLI not installed"
    elif rp == "cli_agent":
        ready = tier_available(org.cfg, tier)
        why = f"{tc.get('agent')} installed" if ready else f"{tc.get('agent')} not installed"
    elif rp == "ollama":
        model = str(tc.get("model", ""))
        up = [h for h in org.compute.hosts if h.kind == "ollama" and h.up]
        has = [h for h in up if not h.models or model in h.models or (model + ":latest") in h.models]
        if not up:
            ready, why = False, "no Ollama machine reachable" if any(h.up is False for h in org.compute.hosts) else "Ollama not checked yet"
        elif is_off(org.cfg["ollama"], model):
            ready, why = False, f"model {model} is turned off on the Settings page"
        elif not has:
            ready, why = False, f"model {model} not pulled on any machine (ollama pull {model})"
        else:
            why = f"{model} on {', '.join(h.name for h in has)}"
    return {"tier": tier, "label": tc.get("label", tier), "paid": paid, "ready": ready, "why": why,
            "use_for": tc.get("use_for", "")}


def _categories(task: str) -> list[str]:
    t = task.lower()
    hits = [c for c, (rx, _, _) in CATEGORIES.items() if re.search(rx, t)]
    return hits or (list(CATEGORIES) if not t.strip() else ["writing", "leadership"])


def recommend(org: "Org", task: str = "") -> dict:
    tiers = {t: tier_status(org, t) for t in org.cfg["tiers"]}
    cap = capacity(org)
    mode = org.brain_mode
    recs = []
    for cat in _categories(task):
        _, local_pref, cloud_pref = CATEGORIES[cat]
        local = next((t for t in local_pref if t in tiers and tiers[t]["ready"] and not tiers[t]["paid"]), None)
        paid = [t for t in cloud_pref if t in tiers and tiers[t]["ready"] and tiers[t]["paid"]]
        cloud = paid[0] if paid else None
        gpt = next((t for t in paid if real_provider(org.cfg["tiers"][t]) in GPT), None)
        best = f"{cloud} or {gpt}" if gpt and gpt != cloud else cloud     # Claude and GPT are equals: name both
        if cat == "images":
            comfy_up = [h["name"] for h in cap["comfyui"] if h["up"]] or (["demo"] if org.cfg.get("mock_mode") else [])
            img = f"Images render on ComfyUI ({', '.join(comfy_up)})." if comfy_up else "No ComfyUI machine is up, so images can't be rendered yet."
        else:
            img = ""
        if mode == "cloud":
            advice = f"Cloud mode: use {best} for speed." if cloud else "Cloud mode, but no Claude or GPT tier is ready."
        elif mode == "local":
            advice = f"Local mode: use {local}." if local else f"Local mode, but no local {cat} option is ready."
        elif local and cat in ("bulk", "writing", "images"):
            advice = f"Use {local} (free); quality is usually fine. Switch to {best} if it's customer-facing or tricky." if cloud else f"Use {local} (free)."
        elif local and cloud:
            advice = f"Use {best} if quality or speed matters; {local} is a free option for drafts and low-stakes work."
        elif local:
            advice = f"Use {local} (free); no Claude or GPT option is ready."
        elif cloud:
            advice = f"Use {best}; no local option is ready."
        else:
            advice = "Nothing is ready for this. Check Setup."
        recs.append({"category": cat, "local": local, "cloud": cloud, "advice": (advice + " " + img).strip()})
    ready_local = [t for t, s in tiers.items() if s["ready"] and not s["paid"]]
    summary = (f"Mode: {mode}. Local brains ready: {', '.join(ready_local) or 'none'}. "
               f"Claude API: {'ready' if cap['claude_api'] else 'via your subscription (Claude Code)' if cap['claude_login'] else 'no key'}; Claude Code: {'installed' if cap['claude_code'] else 'not installed'}; "
               f"GPT: {'ready on the ChatGPT plan (Codex)' if cap['gpt'] else 'not ready'}.")
    return {"mode": mode, "summary": summary, "capacity": cap, "tiers": list(tiers.values()), "recommendations": recs}


def render(rec: dict) -> str:
    lines = [rec["summary"]]
    for r in rec["recommendations"]:
        lines.append(f"- {r['category']}: local={r['local'] or '-'}, cloud={r['cloud'] or '-'}. {r['advice']}")
    not_ready = [t for t in rec["tiers"] if not t["ready"]]
    if not_ready:
        lines.append("Not ready: " + "; ".join(f"{t['tier']} ({t['why']})" for t in not_ready))
    return "\n".join(lines)
