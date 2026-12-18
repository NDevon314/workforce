# Brains and tokens

Which model each agent thinks with, how Workforce reaches Claude (API key or your Claude subscription), and how to
keep Claude usage down.

- [Brain modes: local, cloud, or let the company decide](#brain-modes-local-cloud-or-let-the-company-decide)
- [Claude without an API key](#claude-without-an-api-key)
- [Brain advisor](#brain-advisor)
- [Saving Claude tokens](#saving-claude-tokens)

## Brain modes: local, cloud, or let the company decide

A switch in the header (or `--local` / `--cloud`) sets how the whole company thinks:

| Mode | What happens |
|---|---|
| **Auto** (default) | Everyone runs on their own tier. Leaders are shown what's ready *right now* (machines, pulled models, installed agents) and pick free local brains when they're good enough, Claude when quality or judgment matters. |
| **Local** | Every paid tier runs on its local fallback (below). Saves Claude tokens. |
| **Cloud ⚡** | Fastest. Local tiers are upgraded to Claude (`local` → Haiku, `local_lead` → Sonnet manager, OpenClaw/Hermes → Claude Code or Sonnet). Needs an API key or a signed-in Claude Code. |

## Claude without an API key

The Claude tiers (`executive`, `manager`, `senior`, `junior`) reach Claude in this order:

1. `ANTHROPIC_API_KEY` set: the Claude API, billed per token. Nothing else changes.
2. No key, Claude Code installed and signed in (`claude`, then `/login`): your Claude Pro/Max subscription. Each step is one `claude -p` call with Claude Code's own tools, CLAUDE.md, plugins and MCP servers switched off. The model answers in structured JSON naming the Workforce tools to call, and Workforce runs them, so step caps, stuck detection and budgets work as with the API. Usage counts against your plan's limits. The dashboard shows these brains as `claude-login`.
3. Neither: the company starts in Local mode and every paid tier runs on its local fallback.

If Local mode was switched on only because Claude was unreachable, it switches back to Auto once a key or a Claude Code sign-in appears: at the next start, or when the Setup page sees the sign-in. Local mode you chose yourself stays on. To keep these tiers off your subscription, set `claude_code.brains_use_login: false`. More settings, under `claude_code`:

| Setting | Default | What it does |
|---|---|---|
| `brain_max_concurrent` | `3` | How many `claude -p` brain calls run at once |
| `brain_timeout_s` | `600` | Longest one step may take before it's stopped |
| `brain_fallback_model` | `sonnet` | Model Claude Code switches to when the tier's model is busy or not on your plan |

## Brain advisor

Ask "which agents or models should I use for X?":
- through the Chief of Staff in the directive box
- in the Insights tab's advisor panel
- with `GET /api/recommend?task=...`

It checks your actual capacity (Ollama machines and the models they have pulled, ComfyUI machines, OpenClaw, Hermes, Claude Code, your API key), then recommends a free local option and a Claude option for each kind of work: code, images, research, writing, bulk work, leadership. It also says what isn't ready and how to fix it, e.g. `ollama pull qwen2.5:32b`. Leaders have the same advisor as a tool (`recommend_brains`).

## Claude takes over when the local models are backed up

The graphics card runs one local model request at a time, so local staff often queue behind each other while Claude
staff sit idle. In **Auto** mode, when 2 or more local model requests are already waiting, the next task (or leader
turn) of a local agent runs on its Claude upgrade instead (`local` → Haiku, `local_lead` → Sonnet, OpenClaw/Hermes →
Claude Code or Sonnet). It goes back to local on its next task. The agent's log says when this happens and why.

It only happens when:
- Claude comes through your subscription. With an API key it's off, because every token is billed, unless you set `limits.spill_with_api_key: true`.
- the plan's 5-hour and weekly use are both below `limits.spill_max_plan_pct` (60%).
- the day's Claude token budget, if you set one, is less than 80% used.
- the boss hasn't chosen Local mode.

Set `limits.spill_to_claude_queue` to change the threshold, or `0` to turn this off.

## Saving Claude tokens

Free tiers are `local`, `local_lead`, `openclaw` and `hermes`. Paid tiers are `executive`, `manager`, `senior`, `junior` and `coder`. Leaders see which is which and are told to prefer local tiers where quality allows.

- **Local mode:** use the header switch, `--local`, or `brain_mode: local`. Every paid tier runs on the first *installed* entry of its `local_fallback` list:

  | Tier | Falls back to |
  |---|---|
  | `executive`, `manager` | `local_lead` |
  | `senior` | `hermes`, then `local` |
  | `junior` | `local` |
  | `coder` | `openclaw`, then `hermes`, then `local` |

  Agents keep their job grade, so switching back restores Claude. Cards show the brain each agent is actually running on.
- **Daily Claude budget:** set `limits.claude_daily_token_budget` (or set it from the dashboard). When the day's Claude tokens reach it, the company switches to local-only automatically and posts an alert.
- **Claude plan meter:** when Workforce runs on your subscription, the header shows the plan's own limits next to
  "Claude today", e.g. `Plan 5h 42% (resets 23:10) · week 18% · Workforce 123.4k`. The percentages come from
  Claude Code (its `rate_limit_event`) and cover everything on your Claude account: Workforce, Claude Code, claude.ai
  and other chats. "Workforce" is only its own staff's tokens in the current 5-hour window; hover for the weekly figure.
  The reading updates each time Workforce calls Claude Code, so it can lag while the company is idle. Phones show it
  under the header.
- **Switch to Local near the plan limit:** click the plan meter, or set `limits.claude_plan_local_pct` (default `0` =
  off). When the 5-hour use reaches that %, every company switches to Local mode. It doesn't switch back on its own
  when the window resets: press Auto.
- **Fallback on error:** with `limits.fallback_on_error: true`, a Claude call that keeps failing (rate limit, no credit) runs that step on the local fallback instead of stalling.
- **Hand bulk work to local models:** Claude workers can call `ask_local_model` to push drafting and variations to Ollama.

- **No API key?** If Claude Code is installed and signed in, the Claude tiers run on your subscription (see [Claude without an API key](#claude-without-an-api-key)). If it isn't, the company starts in Local mode and tells you so.
  With `claude_code.use_subscription: true` (the default), the API key is hidden from Claude Code workers, so they bill your
  Pro or Max plan rather than the API.
- **Subscription usage is still counted.** Tokens from `claude -p` count toward `limits.claude_daily_token_budget` like API
  tokens. The dollar figure is Claude Code's list-price estimate (`total_cost_usd`); a subscription isn't billed per token.
