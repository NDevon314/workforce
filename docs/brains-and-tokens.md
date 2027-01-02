# Brains and tokens

Which model each of your staff thinks with, and how to keep your usage down.

- [Claude without an API key](#claude-without-an-api-key)
- [Choosing a person's model](#choosing-a-persons-model)
- [Brain modes: local, cloud, or let the company decide](#brain-modes-local-cloud-or-let-the-company-decide)
- [GPT through your ChatGPT account](#gpt-through-your-chatgpt-account)
- [Ultra mode](#ultra-mode)
- [Saving Claude tokens](#saving-claude-tokens)
- [Brain advisor](#brain-advisor)

The brain mode switch and the usage meters are in **Advanced** view (top of the dashboard). In Simple view a meter shows only when it needs attention.

## Claude without an API key

Workforce reaches Claude in this order:

1. **API key.** If `ANTHROPIC_API_KEY` is set (or saved in Settings), it uses the Claude API, billed per token.
2. **Your Claude Pro or Max subscription.** With no key, install Claude Code and sign in (run `claude`, then `/login`). Use counts against your plan's limits. Staff don't get your own Claude Code files, plugins or connectors.
3. **Neither, but signed in to ChatGPT.** The Claude roles run on [GPT](#gpt-through-your-chatgpt-account) until Claude is connected.
4. **None of these.** The company starts in Local mode.

If Local mode was turned on only because Claude couldn't be reached, it returns to Auto once a key, a Claude sign-in or a ChatGPT sign-in is found. A Local mode you chose yourself stays.

Settings under `claude_code:` in `config.yaml`:

| Setting | Default | What it does |
|---|---|---|
| `brains_use_login` | `true` | `false` keeps leaders, seniors and juniors off your subscription |
| `use_subscription` | `true` | Engineers (Claude Code workers) bill your plan, not the API key |
| `lean` | `true` | Staff ignore your own `CLAUDE.md`, memory, skills, plugins, MCP servers and hooks. `false` gives Claude Code workers your setup back |
| `resume` | `true` | An engineer cut off by a restart or pause carries on where they stopped (needs `lean`). Claude Code keeps the session in your Claude folder while the task runs or waits, so other apps may list it until Workforce deletes it. `false` starts the task over and saves no session |
| `brain_max_concurrent` | `3` | Claude calls at once on the subscription, in all businesses together. When cards often say "Waiting for a turn on Claude", raise it: each call takes about 120 MB of memory |
| `brain_timeout_s` | `600` | Longest one step may take, in seconds |
| `brain_fallback_model` | `sonnet` | Used when the chosen model is busy or not on your plan |

With an API key, `anthropic.max_concurrent` (default `4`) limits calls at once.

## Choosing a person's model

Each role has a default model, set under `tiers:` in `config.yaml`. You can give one person a different one:

- **On their profile:** click **Change model**. The list shows what that person can use: Claude models, GPT, local models, or **Use default**.
- **By asking your Chief of Staff:** for example "give the designer Haiku" or "put everyone on Claude on Opus 5.6". It changes only what your own words ask for. If that isn't clear, it asks you first. It then tells you who changed, from what to what. Asked in Messages, it does this right away.

The change applies from their next step or task.

### New model versions

Once a day Workforce checks which newer models and agent programs are out. Nothing switches by itself. Click **AI models** to see each role's model and what's recommended:

- **Switch** moves the role to the new model. A Claude role on your API or plan sign-in is tested first.
- **Go back** returns to the previous one.
- **Not now** dismisses it.

Choices are saved in `model_versions.yaml`, until you name a different model for that role in `config.yaml`. To turn the daily check off:

```yaml
updates: {check: false}
```

## Brain modes: local, cloud, or let the company decide

Use the header switch, start with `--local` or `--cloud`, or set `brain_mode`.

| Mode | What happens |
|---|---|
| **Auto** (default) | Everyone uses their own model. Leaders pick free local models when they're good enough, and Claude when quality matters. |
| **Local** | Claude and GPT roles run on a local model instead. |
| **Cloud ⚡** | Fastest. Local roles are moved up to Claude. Needs an API key or a signed-in Claude Code. |

In Local mode, each role uses the first of these that's installed:

| Role | Falls back to |
|---|---|
| `executive`, `manager` | `local_lead` |
| `senior` | `hermes`, then `local` |
| `junior` | `local` |
| `coder` | `openclaw`, then `hermes`, then `local` |

People keep their job grade, so switching back restores their usual model. In Cloud mode, `local` becomes `junior` (Haiku), `local_lead` becomes `manager` (Sonnet), `openclaw` becomes `coder` or `senior`, and `hermes` becomes `senior`.

## GPT through your ChatGPT account

Optional. GPT staff run through OpenAI's `codex` program on your ChatGPT sign-in, never on an API key.

1. In **⚙ Settings → Agents and models**, click **Install** on the Codex card.
2. Click **Sign in with ChatGPT** and sign in yourself. Workforce never sees your password.
3. Choose GPT as your primary cloud provider or let it cover for Claude.

**GPT engineers** can code, run ComfyUI jobs, ask local models and read web pages through Workforce.
They can’t control app windows, manage downloads or installs, or run GPU scripts directly.

| Role | Default model | Covers for |
|---|---|---|
| `gpt_lead` | `gpt-6.1-terra` | `executive`, `manager` |
| `gpt_senior` | `gpt-6-luna` | `senior`, `junior` |
| `gpt_coder` | `gpt-6.3-astra` (your account may not have it yet) | `coder` |

While you're signed in, leaders can hire GPT or Claude, whichever suits the job. Tell your Chief of Staff if you want more of one.

**Sharing the two plans.** While your Claude plan is fuller than your ChatGPT plan, leaders give new code and script tests to GPT engineers. Workforce compares the fullest window of each plan and steps in from 5 percentage points. A leader can still use a Claude engineer by saying why, for example for a download or a look at pictures. The reason is in their log. The same goes for hiring one, or moving a GPT engineer to Claude. Work that failed on GPT can be handed to Claude freely. Nobody's model changes by itself.

**Optional backup.** When backup is on and your Claude plan hits its limit, work on it moves to the GPT role above until Claude resets. If only one Claude model is limited, only that model's work moves. Nobody's own setting changes. Cover needs Codex signed in, and doesn't happen in Local mode or for work billed to an API key.

**Making the ChatGPT week last.** GPT may use 5% of your plan's week at once and about 13% more each day, up to 95% at the reset. Above that line Workforce eases GPT off:

- New tasks of GPT staff run on the Claude role beside theirs, and leaders no longer have to say why they use Claude. Nobody's own setting changes.
- While Claude is at its limit too, GPT does a few tasks at a time, in all businesses together: 8 just above the line, one fewer for each percentage point further up, and never fewer than 2. Work sent back for a fix goes first, then one task for each open request that stands still, the longest wait first. Leaders' turns for open requests go on. A free local model can take writing and research. The rest waits in line until Claude resets. Waiting isn't a failure.
- Whatever you write is answered at once, by GPT too, and a task you give someone yourself doesn't wait. What runs on GPT finishes there. Work that waits belongs to neither plan: who does it is chosen when it starts, also after a pause or a restart. A GPT model you picked for someone stays. The last 5% is kept for these.
- It ends by itself once use is 2 percentage points below the line.

OpenAI sometimes resets the week early. When two readings in a row show it, the line starts again and the feed says so. This only happens with a Claude plan connected, never with GPT alone or as your primary provider. Everything you run in Codex counts, also outside Workforce. `codex.pace: false` turns it off.

**When Claude is preferred but unavailable.** A ChatGPT plan is enough. With no Claude key or sign-in, the Claude roles run on the GPT roles above, and the feed says so once. Choose **Local** to keep your plan out of it.

- Sign in to Claude later and work moves back to Claude. Sign out of ChatGPT and the company goes Local.
- At the ChatGPT limit, a local model takes over if one is ready. If not, work waits until the limit resets.
- With the cover switch off, GPT doesn't do Claude's work, so the company runs Local.
- Without Claude Code installed, new engineers are hired on `gpt_coder`, not `coder`.

**Limits.** Workforce and your own Codex sessions share your plan limits. Check the ChatGPT meter for remaining time.

**Spending.** After the limit, Codex spends any ChatGPT credits you already bought. To spend nothing, hold no credits and leave automatic reload off.

**Meter.** The header shows, for example, `ChatGPT 5h 37% (resets 14:20) · week 12% of 18% so far`: 12% used, where 18% would still last the week. It adds "eased off" when GPT holds back. It updates about every 10 minutes and uses none of your plan. It turns red from 90%, or says the limit is reached and when GPT is back.

**Your own setup stays out.** Staff don't use your personal Codex skills, plugins or MCP servers. Codex can't switch off a personal `AGENTS.md`, so Workforce tells GPT it isn't meant for it.

**Windows.** Codex limits which files it can touch with a sandbox. If `gpt_coder` fails with a sandbox error, change `codex.windows_sandbox`:

| Value | What it means |
|---|---|
| `unelevated` (default) | No admin rights needed; weaker network isolation |
| `mxc` | No admin rights; needs a recent Windows 11. Used by itself where available |
| `elevated` | One-time setup as administrator |
| `""` | Codex decides |

**Other settings** under `codex:`: `enabled` (`true`; `false` never uses GPT), `backup` (`true`; the Settings switch wins), `pace` (`true`; `false` never eases GPT off), `brain_max_concurrent` and `agent_max_concurrent` (`3` each), `brain_timeout_s` (`600`), `agent_timeout_s` (`3600`), `resume_agents` (`false`; `true` lets an engineer cut off by a restart carry on where they stopped, but Codex then keeps those sessions on this computer).

**Terms.** As we read OpenAI's pages, this suits one person's own local use with their own sign-in, not selling, hosting or sharing it. This isn't legal advice; check [OpenAI's terms](https://openai.com/policies/row-terms-of-use/).

## Ultra mode

The **Ultra** button turns on faster, deeper work for one business, at a much higher token cost. It asks you to confirm and stays on until you turn it off.

With Ultra on, more work runs side by side, leaders can have 12 direct reports instead of 6 (`hiring.ultra_max_reports`), tasks can take more steps, and staff think harder and check more. Budgets, approvals, plans and each person's model stay the same.

It does nothing in Local mode. It rests when a budget has stopped the business, or your Claude plan reaches `limits.ultra_rest_pct` (default `90`%, `0` = never).

On automatic (`ultra_auto`), it shares the plan out over the time until each reset, and rests while more than this is used:

| Limit | At the start | Then | Comes back |
|---|---|---|---|
| 5-hour | 20% | 15% more each hour, 95% at the reset | 5% below that line |
| Weekly | 12%, about one full session | about 12% more each day, and never past `ultra_rest_pct` | 2% below that line |

What's above the line is kept for normal work and your own Claude chats. Normal work goes on while Ultra rests, so a very
busy session can still run out early. A week holds far fewer full sessions than it has hours for: when the weekly line is
reached, Ultra rests even if the session is nearly unused. With a lower `ultra_rest_pct`, both lines are lower too.

## Saving Claude tokens

Free roles are `local`, `local_lead`, `openclaw` and `hermes`. The Claude roles are `executive`, `manager`, `senior`, `junior` and `coder`.

- **Local mode:** use the header switch.
- **Daily budget:** click **Claude today**, or set `limits.claude_daily_token_budget` (`0` = no limit). When reached, businesses switch to Local mode and alert you.
- **Plan meter:** on a subscription, the header shows for example `Plan 5h 42% (resets 23:10) · week 18% · Workforce 123.4k`. The percentages cover everything on your Claude account. The last figure is Workforce's tokens in this 5-hour window. It updates when Workforce calls Claude.
- **Switch to Local near the limit:** click the plan meter, or set `limits.claude_plan_local_pct` (default `0` = off). Press **Auto** to switch back after the reset.
- **If Claude fails:** with `limits.fallback_on_error: true` (default), a step that keeps failing runs on a local model.
- **Bulk work:** workers can hand drafts and variations to a local model.

Subscription use counts toward the daily budget too. The dollar figure shown is a list-price estimate, not a bill.

### Claude takes over when the local models are backed up

This one spends more Claude. A graphics card usually handles one request at a time, so local staff can queue. In **Auto** mode, when 2 local requests are waiting, the next task or leader turn runs on Claude instead, then goes back. The person's log says why.

It happens only when:

- you use a subscription (with an API key, you must set `limits.spill_with_api_key: true`)
- your plan's 5-hour and weekly use are below `limits.spill_max_plan_pct` (default `60`)
- your daily budget, if set, is less than 80% used
- you haven't picked a model for that person

`limits.spill_to_claude_queue` sets the number waiting (default `2`, `0` = off).

## Brain advisor

To ask which models suit a job:

- ask your Chief of Staff
- use **Model advisor** in the **Insights** tab
- or call `GET /api/recommend?task=...`

It looks at what you actually have, suggests a local and a Claude option, and says what's missing and how to get it.
