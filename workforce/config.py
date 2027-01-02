from __future__ import annotations

import copy
import shutil
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

DEFAULTS: dict = {
    "server": {"host": "127.0.0.1", "port": 8765, "remote_access": False},
    # Phone notifications (push.py): quiet hours in this computer's time; "contact" may be set too.
    "push": {"quiet": False, "quiet_from": "22:00", "quiet_to": "08:00"},
    "keep_awake": True,   # stop the computer sleeping while Workforce runs (the screen may still turn off)
    "workspace_root": "./workspaces/company",
    # true: only open a folder that already holds your businesses (for a drive two systems share). See storage_place.py.
    "require_existing_place": False,
    "ollama": {"enabled": True, "url": "http://localhost:11434", "default_model": "qwen2.5-coder:14b", "num_ctx": 16384,
               "autostart": True,    # start Ollama when it's installed but not running
               "stop_on_quit": True,   # quitting Workforce closes this computer's Ollama too
               "env": {}},   # environment variables for the Ollama that Workforce starts; blank removes one
    "auto_setup_agents": True,   # set up OpenClaw/Hermes on local Ollama when they're installed but not set up
    "comfyui": {
        "enabled": True,
        "url": "http://127.0.0.1:8188",
        "workflows_dir": "./workforce/workflows",
        "default_workflow": "txt2img.json",
        "checkpoint": "sd_xl_base_1.0.safetensors",
        "timeout_s": 600,            # for rendering one picture, from the moment it starts
        "queue_timeout_s": 7200,     # ...and how long it may wait behind other jobs in ComfyUI's queue
        "autostart": True,   # start ComfyUI when it isn't running (the way it last ran, else an install found on disk)
        "stop_on_quit": True,   # quitting Workforce closes this computer's ComfyUI too
    },
    # An Ollama and a ComfyUI on the same graphics card take turns (see compute.py). share: auto | off.
    # Hosts are on the same card when they're on the same machine, or when they have the same `gpu_group`.
    "gpu": {"share": "auto", "max_image_batch": 3, "image_batch_s": 300, "unload_ollama": True, "free_comfyui": True},
    # Claude API (paid per token, separate from a Pro/Max subscription). Key comes from this env var.
    "anthropic": {"api_key_env": "ANTHROPIC_API_KEY", "max_concurrent": 4},
    # use_subscription: run Claude Code on your logged-in Claude subscription (`claude login`), not the API key.
    # lean: workers get Workforce's instructions only, not your own CLAUDE.md, memory, skills, plugins, MCP servers and
    # hooks (false = Claude Code as you set it up).
    # brains_use_login: with no API key, the Claude API tiers (executive, manager, senior, junior) run on that same
    # subscription through `claude -p`. brain_*: limits for those calls.
    "claude_code": {"bin": "claude", "permission_mode": "acceptEdits", "max_turns": 80, "extra_args": [],
                    "use_subscription": True, "lean": True,
                    # A restart or pause doesn't start an engineer's task over (--resume). Needs lean. Claude Code saves the
                    # session in your Claude folder until then; Workforce removes it (claude_sessions.py).
                    "resume": True,
                    # What engineers may use. Over 264 real runs they used nothing else that mattered. [] = everything.
                    "tools": ["Bash", "PowerShell", "Read", "Edit", "Write", "Glob", "Grep", "WebSearch", "WebFetch", "TaskStop"],
                    "brains_use_login": True, "brain_max_concurrent": 3,
                    "brain_timeout_s": 600, "brain_max_turns": 6, "brain_fallback_model": "sonnet"},
    # GPT through OpenAI's Codex program, on your ChatGPT sign-in (never an API key). backup: when the Claude plan hits
    # its limit, that work runs on GPT until Claude is back. pace: GPT eases off when its week is used too fast (gpt_pace.py).
    "codex": {"enabled": True, "bin": "codex", "backup": True, "primary": False, "pace": True, "brain_max_concurrent": 6, "brain_timeout_s": 600,
              "agent_max_concurrent": 6, "agent_timeout_s": 3600, "resume_agents": False,
              "windows_sandbox": "unelevated", "extra_args": []},
    # Whole local agents that can be hired as workers. {prompt} {workspace} {model} are filled in per task.
    "cli_agents": {
        "openclaw": {"bin": "openclaw", "args": ["agent", "exec", "--message-file", "-", "--cwd", "{workspace}", "--json"],
                     "model_args": ["--model", "{model}"], "prompt_via": "stdin", "output": "json", "auto_enable": True},
        "hermes": {"bin": "hermes", "args": ["-z", "{prompt}"], "model_args": ["-m", "{model}"],
                   "prompt_via": "arg", "output": "text", "auto_enable": True},
    },
    # Brain mode: auto (leaders pick local when it's good enough) | local (everything local) | cloud (everything on Claude, fastest)
    "brain_mode": "auto",
    "local_only": False,   # legacy switch; true = brain_mode local
    # Internet research for workers. search: duckduckgo (free, no key) | searxng (self-hosted) | brave (API key)
    "web": {"enabled": True, "search": "duckduckgo", "searxng_url": "http://localhost:8080",
            "brave_api_key_env": "BRAVE_API_KEY", "allow_private": False, "max_fetch_chars": 12000,
            "browser": True, "contact": ""},
    # Extra read-only sources for workers (YouTube through Agent Reach, news and blog feeds). Off until switched on in Setup.
    "reach": {"enabled": False},
    # A Chief of Staff between you and the CEO: turns loose prompts into clear briefs and summarizes reports back.
    "comms": {"enabled": True, "tier": "manager", "title": "Chief of Staff"},
    # Regular briefings to the boss (boss_brief.py): every off | 1h | 2h | 4h | daily, per business in the dashboard.
    # tier: who puts the facts in plain words ("" = no model, a plain list).
    "briefings": {"every": "2h", "tier": "junior"},
    # Self-improvement: performance reviews, retrospectives and a shared playbook of lessons.
    "improvement": {"review_every_tasks": 8, "retrospectives": True, "max_lessons_in_prompt": 8},
    # Eval sets (evals.py): seed_example adds one example set to a business that has none (off: live businesses untouched).
    "evals": {"seed_example": False},
    "tiers": {
        "executive": {"provider": "anthropic", "model": "claude-opus-5-5", "max_tokens": 8000, "label": "Executive (Opus)",
                      "use_for": "Top-level leadership: strategy, org design, final review.", "local_fallback": ["local_lead"]},
        "manager": {"provider": "anthropic", "model": "claude-sonnet-5-5", "max_tokens": 8000, "label": "Manager (Sonnet)",
                    "use_for": "Leading a department or team; planning, delegating, reviewing.", "local_fallback": ["local_lead"]},
        "local_lead": {"provider": "ollama", "model": "qwen2.5:32b", "label": "Local lead (Ollama)",
                       "use_for": "Free leader for small, low-stakes teams. Weaker judgment.", "cloud_upgrade": ["manager"]},
        "senior": {"provider": "anthropic", "model": "claude-sonnet-5-5", "max_tokens": 8000, "label": "Senior (Sonnet)",
                   "use_for": "Hard reasoning, writing, research, design, tricky debugging.", "local_fallback": ["hermes", "local"]},
        "junior": {"provider": "anthropic", "model": "claude-haiku-5-5", "max_tokens": 4096, "label": "Junior (Haiku)",
                   "use_for": "Fast, cheap, well-specified tasks: formatting, summarizing, small edits.", "local_fallback": ["local"]},
        "local": {"provider": "ollama", "model": "qwen2.5-coder:14b", "label": "Local (Ollama)",
                  "use_for": "Free bulk work: drafts, variations, data munging, image-prompt writing. Weak at long multi-step tool use.",
                  "cloud_upgrade": ["junior"]},
        "coder": {"provider": "claude_code", "model": "sonnet", "label": "Engineer (Claude Code)",
                  "use_for": "Multi-file software work: build features, run tests, fix bugs.",
                  "local_fallback": ["openclaw", "hermes", "local"]},
        "openclaw": {"provider": "cli_agent", "agent": "openclaw", "model": "ollama/qwen3.5:9b", "extra_args": ["--local-model-lean"],
                     "label": "OpenClaw agent (local)", "stuck_after_s": 900, "cloud_upgrade": ["coder", "senior"],
                     "use_for": "Free autonomous local agent for multi-step coding and ops tasks in the workspace."},
        "hermes": {"provider": "cli_agent", "agent": "hermes", "model": "", "label": "Hermes agent (local)", "stuck_after_s": 900,
                   "cloud_upgrade": ["senior"],
                   "use_for": "Free autonomous local agent (Nous Hermes Agent) for research, writing and multi-step tasks."},
        # GPT on your ChatGPT plan. Every step is one message of the plan's allowance. model "" = Codex's own default,
        # which also runs when your account can't use the model named. gpt_backup_for: the Claude tiers it stands in for.
        "gpt_lead": {"provider": "codex", "model": "gpt-6.1-terra", "effort": "medium", "label": "GPT lead (ChatGPT plan)",
                     "use_for": "Leading a team or a hard judgment call, on GPT.",
                     "gpt_backup_for": ["executive", "manager"], "local_fallback": ["local_lead"]},
        "gpt_senior": {"provider": "codex", "model": "gpt-6-luna", "effort": "low", "label": "GPT senior (ChatGPT plan)",
                       "use_for": "Writing, research, reasoning and a second opinion, on GPT.",
                       "gpt_backup_for": ["senior", "junior"], "local_fallback": ["hermes", "local"]},
        "gpt_coder": {"provider": "codex_agent", "model": "gpt-6.3-astra", "effort": "medium", "label": "GPT engineer (Codex)",
                      "stuck_after_s": 900,     # Codex says nothing while a long command runs
                      "use_for": "Code, ComfyUI jobs, local models and web pages through Workforce.",
                      "gpt_backup_for": ["coder"], "local_fallback": ["openclaw", "hermes", "local"]},
    },
    "hiring": {
        "top_tier": "executive",
        "leader_tiers": ["manager", "local_lead"],
        "worker_tiers": ["senior", "junior", "local", "coder"],
        "max_depth": 5,
        "max_reports": 6,
        "ultra_max_reports": 12,   # ...while a business is in Ultra mode
        "personal_names": False,   # False: staff are named by their job title ("Copywriter 2"), not "Zoe"
    },
    "limits": {
        "ultra_rest_pct": 90,             # Ultra mode rests from this share of the Claude plan's 5-hour or weekly use (0 = never)
        "max_steps_per_task": 60,
        "max_steps_per_turn": 25,
        "leader_gather_s": 90,            # after a turn, a leader reads what can wait (reports, finished work, notes) together
                                          # after this long, instead of one turn for each (0 = off)
        "done_check_bounces": 2,          # a task whose done checks fail goes back to its assignee this many times, then fails
        "stuck_after_s": 180,
        "repeat_call_limit": 3,
        "tool_output_chars": 12000,
        "question_timeout_s": 900,
        "auto_replace_stuck": False,
        "standstill_s": 600,              # everything parked and nobody at work: tell the leader to decide after this long
        "stall_retries": 2,               # wake a leader this many times when it leaves a directive with nothing moving
        "directive_idle_after_s": 300,
        "local_outage_wait_s": 120,       # Ollama/ComfyUI down: start it if installed and wait this long before failing (0 = fail at once)
        "stale_task_s": 3600,             # a task that waited this long before starting: the worker checks it isn't already done (0 = off)
        "question_pass_s": 1800,          # a leader's question left with the Chief of Staff this long: they're reminded, and
                                          # after as long again it goes to the boss as it was asked (0 = off)
        "self_direct_after_s": 1800,      # no directive but 2+ staff idle this long: wake the top leader to pick next steps (0 = off)
        "self_direct_every_s": 7200,      # ...at most this often    # whole company idle with a directive open this long: wake its owner (0 = off)
        "directive_stale_after_s": 259200,  # ...but leave directives older than this (3 days) alone
        "plan_approval": "big",           # off | big | always: the leader's plan needs the boss's Go before work goes out
        "plan_min_chars": 400,            # "big": a directive from the boss longer than this (or ticked "Plan first")
        "roadmap_approval": True,         # a roadmap, and each real change to it, needs the boss's Go (roadmaps.py)
        "check_in_every": 12,             # finished tasks between check-ins, where staff bring the boss options to choose from; a new
                                          # business starts with one, after its research (checkins.py). 0 = off
        "research_lookups": 20,           # searches and pages one research_only task may use (0 = no limit): each is paid for again
                                          # on every later step
        "kickoff_questions": False,       # a new business also asks the boss a few questions before any research (kickoff.py)
        "claude_daily_token_budget": 0,   # 0 = unlimited; when exceeded the company switches to local-only
        "budget_counts_local": False,     # team/company budgets count only paid (Claude) tokens; true counts local too
        "spill_to_claude_queue": 2,       # Auto mode: when this many local model requests are waiting, new local work
                                          # runs on its Claude upgrade instead (0 = off). Subscription only, unless
        "spill_with_api_key": False,      # ...this is on (an API key is billed per token).
        "spill_max_plan_pct": 60,         # ...and only while the Claude plan's 5-hour and weekly use are below this %
        "claude_plan_local_pct": 0,       # 0 = off; switch to local when the Claude plan's 5-hour use reaches this %
        "fallback_on_error": True,        # if Claude errors out, run that step on the local fallback
        # Context watch (the Chief of Staff monitors it). 0 turns a check off. By share of the brain's own window: a
        # fixed size wiped paid workers at a third of their window, and they redid the work (often three times a task).
        "ctx_warn_pct": 70,               # context this full: it shows in the Chief of Staff's context watch
        "ctx_restart_pct": 85,            # this full: Workforce compacts the worker's context (summary + handoff notes)
        "ctx_warn_tokens": 0,             # ...or this many tokens of context, whichever comes first (0 = off)
        "ctx_compact_tokens": 0,          # ...or this many: compacted (0 = off)
        "max_ctx_restarts": 3,            # compactions per task, after which it's left to the Chief of Staff
        "notebook_max_chars": 6000,       # leaders' notebooks: longer ones must be summarised
        "briefing_max_items": 25,         # leaders' briefings list at most this many tasks, questions and events in full
        "runaway_steps": 40,              # model calls on a task without reporting progress: flagged as a runaway
        "runaway_token_factor": 5,        # a task using this many times the median task's tokens: flagged as a runaway
        # Memory clean-up (memory.py): merge duplicate lessons and shorten long notebooks on a free local model.
        "consolidate_idle_s": 600,        # ...once the GPU has had no model or image work for this long (0 = off)
        "consolidate_every_s": 14400,     # ...at most this often per business (4 hours)
        "consolidate_notebook_pct": 70,   # ...shortening leader notebooks over this % of notebook_max_chars
        "consolidate_model": "",          # ...on this Ollama model ("" = the local tier's model)
        # Improvement plans (pip.py): own failures in a row with health below this open a plan; its test is the next tasks.
        "pip_health_below": 50,
        "pip_after_failures": 3,
        "pip_test_tasks": 3,              # most of them must succeed (2 of 3)
        "auto_replace_after_pip": False,  # true: a failed plan fires and replaces them by itself (else the leader decides)
        # Automatic recovery (recovery.py): a worker's failed task is retried once (or on a stronger tier) before the leader hears.
        "auto_recover": True,
        "auto_recover_max": 1,            # automatic retries per task
        # Work piling up: the leader is told, and asks you before hiring the worker an assistant.
        "assist_hint_tasks": 3,           # ...when this many tasks wait for one worker (0 = off)
        "assist_hint_wait_s": 900,        # ...without a break for this long
        "assist_hint_again_s": 604800,    # ...at most this often per worker (7 days)
    },
    # A local git history of each business's folder, saved after every task (history.py).
    "history": {"enabled": True, "max_file_mb": 50},   # bigger files are left out of the history
    # require_approval: tool names or categories (shell, delete, web_post, hire, fire, spend) that wait for the boss's yes.
    "tools": {"allow_shell": True, "shell_timeout_s": 180, "require_approval": []},
    # Demo brain settings (only used with --mock)
    "mock": {"think_min_s": 1.0, "think_max_s": 3.0, "hang_chance": 0.12, "hang_first_n": 0, "stuck_after_s": 20},
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k != "tiers":
            out[k] = _merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _abs(p: str) -> str:
    path = Path(p).expanduser()
    return str(path if path.is_absolute() else (ROOT / path).resolve())


def load_config(path: str | None = None, mock: bool = False, overrides: dict | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    candidate = Path(path) if path else ROOT / "config.yaml"
    if candidate.exists():
        with open(candidate, encoding="utf-8") as f:
            cfg = _merge(cfg, yaml.safe_load(f) or {})
    if overrides:
        cfg = _merge(cfg, overrides)
    add_gpt_tiers(cfg)
    # Agents added from the Settings page live in custom_agents.yaml next to the config.
    from .installer import merge_custom_agents, read_custom_agents
    merge_custom_agents(cfg, read_custom_agents(candidate.parent / "custom_agents.yaml"))
    # Approval gates chosen on the Settings page live in approvals.yaml next to the config and win over config.yaml.
    saved_gates = read_approvals(candidate.parent / APPROVALS_FILE)
    if saved_gates is not None:
        cfg["tools"]["require_approval"] = saved_gates
    # The Settings page's "extra sources" switch lives in reach.yaml next to the config and wins over config.yaml.
    saved_reach = read_reach(candidate.parent / REACH_FILE)
    if saved_reach is not None:
        cfg["reach"]["enabled"] = saved_reach
    # Ollama models turned off or uninstalled on the Settings page (models.yaml, next to the config).
    from .local_models import CHOICES_FILE, read_choices
    cfg["ollama"].update(read_choices(candidate.parent / CHOICES_FILE))
    # Newer model versions the owner switched roles to (model_versions.yaml, next to the config).
    from .model_updates import FILE, load_choices
    load_choices(cfg, candidate.parent / FILE)
    # Everyday choices from the Settings page (preferences.yaml, next to the config).
    from . import preferences
    preferences.apply(cfg, candidate.parent / preferences.FILE)
    cfg["mock_mode"] = bool(mock)
    # Remote access switched on or off from the Settings page overrides config.yaml (saved in ~/.workforce/auth.json).
    from .auth import STORE
    saved_remote = STORE.saved_remote()
    if saved_remote is not None:
        cfg["server"]["remote_access"] = saved_remote
    if mock:
        # Demo mode: every employee runs on the scripted mock brain; no keys, GPU or network needed.
        for tier in cfg["tiers"].values():
            tier["real_provider"] = tier.get("provider")
            tier["provider"] = "mock"
        if not (overrides or {}).get("workspace_root"):
            cfg["workspace_root"] = "./workspaces/demo"
        cfg["limits"]["stuck_after_s"] = cfg["mock"]["stuck_after_s"]
        cfg["limits"]["auto_replace_stuck"] = cfg["limits"].get("auto_replace_stuck", False)
    detect_agents(cfg)
    cfg["workspace_root"] = _abs(cfg["workspace_root"])
    cfg["comfyui"]["workflows_dir"] = _abs(cfg["comfyui"]["workflows_dir"])
    validate(cfg)
    return cfg


APPROVALS_FILE = "approvals.yaml"


def approvals_path(cfg: dict) -> Path:
    p = cfg.get("config_path")
    return (Path(p).parent if p else ROOT) / APPROVALS_FILE


def read_approvals(path: Path) -> list[str] | None:
    """The approval gates saved from the Settings page, or None when there's no such file (config.yaml decides)."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    got = data.get("require_approval") if isinstance(data, dict) else None
    return [str(x) for x in got] if isinstance(got, list) else None


REACH_FILE = "reach.yaml"


def read_reach(path: Path) -> bool | None:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, yaml.YAMLError):
        return None
    got = data.get("enabled") if isinstance(data, dict) else None
    return got if isinstance(got, bool) else None


def write_reach(cfg: dict, enabled: bool) -> Path:
    p = cfg.get("config_path")
    path = (Path(p).parent if p else ROOT) / REACH_FILE
    path.write_text("# Saved from the Settings page: extra research sources. Overrides config.yaml.\n"
                    + yaml.safe_dump({"enabled": enabled}), encoding="utf-8")
    return path


def write_approvals(cfg: dict, items: list[str]) -> Path:
    path = approvals_path(cfg)
    path.write_text("# Saved from the Settings page: actions that wait for the boss's approval. Overrides config.yaml.\n"
                    + yaml.safe_dump({"require_approval": list(items)}), encoding="utf-8")
    return path


def detect_agents(cfg: dict) -> dict:
    """Find installed local agent CLIs and offer them as worker tiers. Safe to call again after an install."""
    mock = cfg.get("mock_mode")
    detected = {}
    for name, spec in cfg.get("cli_agents", {}).items():
        detected[name] = shutil.which(spec.get("bin", name)) if not mock else f"(demo) {spec.get('bin', name)}"
        if spec.get("auto_enable") and detected[name]:
            for t, tc in cfg["tiers"].items():
                if tc.get("agent") == name and t not in cfg["hiring"]["worker_tiers"]:
                    cfg["hiring"]["worker_tiers"].append(t)
    detected["claude_code"] = shutil.which(cfg["claude_code"].get("bin", "claude")) if not mock else "(demo) claude"
    cfg["detected_agents"] = detected
    from .providers import codex_login
    detected["codex"] = codex_login.find_codex(cfg) if not mock else "(demo) codex"
    offer_gpt(cfg)      # the first look at its sign-in runs in the background: Org's watchdog offers GPT a moment later
    return detected


def add_gpt_tiers(cfg: dict) -> None:
    """A config.yaml with its own `tiers:` replaces the default list, and one from before GPT has no GPT tiers: add them."""
    for name, tc in DEFAULTS["tiers"].items():
        if tc["provider"] in GPT and name not in cfg["tiers"]:
            cfg["tiers"][name] = {**copy.deepcopy(tc),
                                  "local_fallback": [x for x in tc["local_fallback"] if x in cfg["tiers"]]}


def offer_gpt(cfg: dict) -> bool:
    """Put the GPT tiers on the hiring lists while Codex is signed in with ChatGPT, and take them off when it isn't.
    True when the lists changed."""
    h = cfg["hiring"]
    before = (list(h["leader_tiers"]), list(h["worker_tiers"]))
    for name, tc in cfg["tiers"].items():
        if real_provider(tc) not in GPT or name not in DEFAULTS["tiers"]:   # your own GPT tiers go where you list them
            continue
        lst = h["leader_tiers" if name == "gpt_lead" else "worker_tiers"]
        if tier_available(cfg, name):
            if name not in lst:
                lst.append(name)
        elif name in lst and len(lst) > 1:
            lst.remove(name)
    return before != (h["leader_tiers"], h["worker_tiers"])


PAID = {"anthropic", "claude_code"}         # Claude: what the Claude plan meter and budget count
GPT = {"codex", "codex_agent"}             # GPT on the ChatGPT plan: not local, and not Claude's either
METERED = PAID | GPT                        # not local: team and company budgets count these, and local mode avoids them


def real_provider(tcfg: dict) -> str:
    return tcfg.get("real_provider", tcfg.get("provider", ""))


def tier_available(cfg: dict, tier: str) -> bool:
    tc = cfg["tiers"].get(tier)
    if not tc:
        return False
    if real_provider(tc) == "cli_agent":
        return bool(cfg.get("detected_agents", {}).get(tc.get("agent", "")))
    if real_provider(tc) == "claude_code" and "claude_code" in cfg.get("detected_agents", {}):
        return bool(cfg["detected_agents"]["claude_code"])
    if real_provider(tc) in GPT:
        from .providers.codex_login import login_ready
        return login_ready(cfg)
    return True


def context_window(cfg: dict, tier: str) -> int:
    """How many tokens a tier's brain can hold: `context_window` on the tier, else the Ollama num_ctx for local models,
    else 200K for Claude and 272K for GPT. 0 when unknown (OpenClaw and Hermes manage their own)."""
    tc = cfg["tiers"].get(tier, {})
    if tc.get("context_window"):
        return int(tc["context_window"])
    prov = real_provider(tc)
    if prov == "ollama":
        return int(tc.get("num_ctx") or cfg.get("ollama", {}).get("num_ctx", 16384))
    if prov == "cli_agent":
        return int(tc.get("num_ctx") or 0)
    return 272_000 if prov in GPT else 200_000


def resolve_local(cfg: dict, tier: str) -> str | None:
    """The first usable local fallback for a paid tier (None if the tier is already local or has none)."""
    tc = cfg["tiers"].get(tier, {})
    if real_provider(tc) not in METERED:
        return None
    fb = tc.get("local_fallback") or []
    for cand in [fb] if isinstance(fb, str) else fb:
        if tier_available(cfg, cand) and real_provider(cfg["tiers"][cand]) not in METERED:
            return cand
    return None


def cloud_ready(cfg: dict, tier: str) -> bool:
    """A paid tier that can actually run now (API key present / Claude Code installed / Codex signed in and not at
    its limit)."""
    import os
    tc = cfg["tiers"].get(tier, {})
    rp = real_provider(tc)
    if rp in PAID and cfg.get("codex", {}).get("primary"):
        from .providers.codex_login import gpt_ready
        return gpt_ready(cfg) and any(real_provider(t) in GPT and tier in t.get("gpt_backup_for", [])
                                      for t in cfg["tiers"].values())
    if rp == "anthropic":
        if cfg.get("mock_mode") or os.environ.get(cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY")):
            return True
        from .providers.claude_login import login_ready   # no key: a signed-in Claude Code runs these tiers
        return login_ready(cfg)
    if rp == "claude_code":
        return tier_available(cfg, tier)
    if rp in GPT:
        from .providers.codex_login import gpt_ready
        return gpt_ready(cfg)
    return False


def resolve_cloud(cfg: dict, tier: str) -> str | None:
    """The first usable Claude upgrade for a local tier (None if already paid or none ready)."""
    tc = cfg["tiers"].get(tier, {})
    if real_provider(tc) in METERED:
        return None
    ups = tc.get("cloud_upgrade") or []
    for cand in [ups] if isinstance(ups, str) else ups:
        if cand in cfg["tiers"] and real_provider(cfg["tiers"][cand]) in METERED and cloud_ready(cfg, cand):
            return cand
    return None


def validate(cfg: dict) -> None:
    from .tools.approval import known_names
    gates = cfg.get("tools", {}).get("require_approval") or []
    if not isinstance(gates, list):
        raise ValueError("tools.require_approval must be a list, e.g. [shell, fire]")
    unknown = [str(x) for x in gates if str(x).strip().lower() not in known_names()]
    if unknown:
        raise ValueError(f"tools.require_approval: unknown tool or category {', '.join(unknown)}. Categories: "
                         "shell, delete, web_post, hire, fire, spend; or a tool name such as write_file.")
    from .plans import norm_mode
    if norm_mode(cfg.get("limits", {}).get("plan_approval", "big")) is None:
        raise ValueError("limits.plan_approval must be off, big or always")
    from .boss_brief import norm_every
    if not isinstance(cfg.get("briefings"), dict) or norm_every(cfg["briefings"].get("every", "2h")) is None:
        raise ValueError("briefings.every must be off, 1h, 2h, 4h or daily")
    if not isinstance((cfg.get("ollama") or {}).get("env") or {}, dict):
        raise ValueError('ollama.env must be names and values, e.g. {OLLAMA_VULKAN: "0"}')
    tiers = cfg["tiers"]
    h = cfg["hiring"]
    for name in [h["top_tier"], *h["leader_tiers"], *h["worker_tiers"]]:
        if name not in tiers:
            raise ValueError(f"hiring references unknown tier '{name}'")
    for name in [h["top_tier"], *h["leader_tiers"]]:
        if tiers[name].get("real_provider", tiers[name]["provider"]) in ("claude_code", "codex_agent", "cli_agent"):
            raise ValueError(f"tier '{name}' is a leader tier but is a whole-agent backend; leaders need anthropic, codex, "
                             "ollama or mock")
    for name, tc in tiers.items():
        for fb in ([tc["local_fallback"]] if isinstance(tc.get("local_fallback"), str) else tc.get("local_fallback") or []):
            if fb not in tiers:
                raise ValueError(f"tier '{name}' has unknown local_fallback '{fb}'")
        for up in ([tc["cloud_upgrade"]] if isinstance(tc.get("cloud_upgrade"), str) else tc.get("cloud_upgrade") or []):
            if up not in tiers:
                raise ValueError(f"tier '{name}' has unknown cloud_upgrade '{up}'")
        if cfg.get("brain_mode", "auto") not in ("auto", "local", "cloud"):
            raise ValueError("brain_mode must be auto, local or cloud")
        if real_provider(tc) == "cli_agent" and tc.get("agent") not in cfg.get("cli_agents", {}):
            raise ValueError(f"tier '{name}' uses unknown cli agent '{tc.get('agent')}'")
