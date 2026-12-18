# Workforce

A self-managing AI company you run on your own machine. You give directives to a CEO agent. Leaders design the org (hire, fire, restructure, to any depth), delegate, review and report back. Workers do the hands-on work on whichever brain fits:

- **Claude API**: Opus, Sonnet and Haiku
- **Ollama**: free local models, on one or more machines
- **Claude Code**: headless engineers
- **OpenClaw** and **Hermes Agent**: free local agents

They can also generate images through **ComfyUI**. A live dashboard shows every agent: what it's doing, whether it's stuck, and what it costs. You can fire or replace anyone.

```
You ──rough request──▶ Chief of Staff ──clear brief──▶ CEO ──▶ VP / Head of … ──▶ Team lead ──▶ Workers
   ◀──plain summary───                ◀──report──          ◀── complete_task ◀──             ◀── finish
```

Workers run on Claude, Ollama, Claude Code, OpenClaw or Hermes. It runs as its own application: a desktop window or a
browser tab, with a Setup screen, and no dependency on Claude Desktop.

## Quick start

### Easiest: the installer and the desktop app

macOS / Linux:

```bash
./scripts/install.sh
```

```bash
./scripts/run.sh
```

Windows: double-click `scripts\Workforce.bat`. Each time it runs, it fetches updates, installs anything new, and opens the dashboard. The first run also puts a **Workforce** shortcut on your Desktop and in the Start menu, so after that you only need the shortcut.

This opens Workforce in its own window, or in your browser if the native window library isn't available. Open **⚙ Setup** to:
- paste your Claude API key, which is stored in `~/.workforce/secrets.env`
- add GPU machines
- check which local agents were found
- edit the config with validation

### Manual

```bash
pip install -r requirements.txt
```

Demo mode uses scripted brains, so it needs no keys, GPU or network:

```bash
python -m workforce --mock
```

Open http://127.0.0.1:8765 and send a directive.

A real run:

```bash
cp config.example.yaml config.yaml
```

```bash
export ANTHROPIC_API_KEY=...
```

```bash
python -m workforce
```

| Flag | Effect |
|---|---|
| `--app` | Desktop app: a native window, or the browser if pywebview isn't installed. |
| `--local` | Local brain mode: every paid Claude tier runs on its local fallback. |
| `--cloud` | Cloud brain mode: everything runs on Claude for speed, and local tiers are upgraded. |
| `--fresh` | Ignore saved state and start a new company. |
| `--config PATH` | Use a config file other than `./config.yaml`. |
| `--workspace DIR` | Override the company's workspace folder. |
| `--remote` | Let your phone and other devices connect (they must sign in). Same as the Setup toggle. |
| `--host`, `--port` | Change where the dashboard is served. |

State is saved to `<workspace>/.workforce/state.json` (plus `events.jsonl`). A restart resumes where the company left off: interrupted worker tasks are re-queued with handoff notes.

## How it works

**Leaders** (CEO, VPs, managers) are event-driven:
- Each event wakes the leader for a bounded *turn*. Events include a directive, an assignment, a report from below, a question, or a stuck alert.
- Every turn starts from a fresh **briefing**: its charter, its **notebook** (its memory between turns), its live subtree, its open assignments, and the work it has delegated.
- The leader acts with tools, then calls `end_turn`. Because context never grows without bound, a leader can run for days.
- Leaders don't do hands-on work. Their tools:
  - staffing: `hire`, `fire` (with `replace`/`new_tier`), `insert_layer`, `move`, `promote`
  - work: `assign_task`, `reassign_task`, `cancel_task`, `complete_task`, `answer_question`, `send_message`, `ask_boss`,
    `withdraw_question`
  - oversight: `team_status`, `read_file`, `list_files`, `update_notebook`, `end_turn`
  - reporting to you: `report_to_boss`
- **Any depth.** A leader can hire sub-leaders, who build their own teams, up to `hiring.max_depth`, with at most `max_reports` direct reports each.
  - `insert_layer` puts a new head over existing teams.
  - To add a level above the CEO, hire a new top-level leader from the dashboard and **Move** the CEO under it.
- **Questions.** Each leader (and the Chief of Staff) sees its own open questions (id, age, first line) in every
  briefing. Any agent can take one back with `withdraw_question` and a short reason, or pass `replaces: [ids]` to
  `ask_boss`, `ask_manager` or `report_to_boss` (with `needs_reply`) so older questions on the same topic are withdrawn
  in the same step. A worker waiting on a withdrawn question carries on with its best judgment. Answering one question
  never closes the asker's other questions; the agent decides.
- **Pictures.** `report_to_boss` and `ask_boss` take `images: [workspace paths]` and `pairs: [[before, after]]` (files
  named `x_before.png` / `x_after.png` pair up by themselves). Image paths named in the text are attached too. Each path
  must be an image file inside the business's workspace. The card shows thumbnails above the answer buttons; click one
  for full size, ←/→ (or swipe) to page through. With `approval_of_images: true` the images are required, and the
  agents' rule is never to ask you to approve art or visual changes without them, describing each change against its
  picture. A leader's images reach the Chief of Staff, who passes them on.
- **Directives** go to the CEO by default. You can also give a *direct order* to any leader; the top executive is told for awareness.

**Workers** take tasks one at a time and run a tool loop until they call `finish`. Their tools:
- files: `list_files`, `read_file`, `write_file`, `edit_file`, `search_files`
- shell: `run_command`, run inside the workspace
- local models: `ask_local_model`, `list_local_models` (Ollama)
- images: `generate_image`, `list_image_models`, `list_workflows` (ComfyUI). Leaders can also call `list_image_models`
  and `list_workflows`, to plan art around what's installed.
- communication: `report_progress`, `ask_manager` (blocks until answered, with a timeout), `withdraw_question`

Claude Code, OpenClaw and Hermes workers run as subprocesses instead. Their output streams into the dashboard, and they're killed when fired. Pause sends SIGSTOP/SIGCONT.

**Supervision.** An agent is flagged *stuck* when any of these happens:
- no activity for `stuck_after_s` while thinking or acting
- the same tool call `repeat_call_limit` times in a row
- persistent provider errors
- hitting its step cap
- a leader stalling on an open directive (below)

A leader is also caught when it *stalls*: it holds an open directive, nothing is moving for it (no open tasks in its
team, no briefs out with other leaders, no question waiting for an answer, nobody below it busy), and it ends its turn
without reporting or assigning the next tasks. An empty reply (a local model ending its turn with nothing) counts too.
Workforce wakes it again with a note: report to its boss or the Chief of Staff, or assign the next tasks. After
`limits.stall_retries` (default 2) wake-ups it's flagged stuck. A leader on a local model also gets a suggestion to move
it to a stronger tier; nothing is upgraded automatically.

A whole-company check covers what slips past that: if a directive is open but there are no open tasks, no open
questions and nobody busy for `limits.directive_idle_after_s` (default 300; 0 = off), the leader holding the oldest
such directive is woken once. If nothing moves after another interval, one alert goes to your feed. Directives older
than `limits.directive_stale_after_s` (3 days) are left alone.

When the Chief of Staff sends the boss's directive straight to someone below the CEO, the CEO is told too, so it
doesn't keep waiting for an approval that was already given.

The alert goes to its direct leader's inbox (or to you, for a top-level agent). The leader then messages it, reassigns the work, or fires and replaces it, possibly on a stronger tier. With `auto_replace_stuck: true` the system replaces stuck agents itself.

**Firing:**
- A replacement inherits the fired agent's open work (with handoff notes from its last actions), its notebook and its team.
- Firing without a replacement returns the work, unassigned, to the boss, and moves the team up a level.

**Infrastructure isn't the worker's fault.** Some failures come from the setup, not the agent:
- Ollama or ComfyUI being down, or ComfyUI needing a restart (it answers HTTP 500 after a GPU crash)
- waiting for the shared GPU, or for a local model to load
- the Claude plan's rate limit
- an OpenClaw or Hermes run that ends because Ollama is unreachable

Workforce recognizes these from the error text and handles them differently:
1. The task is marked **blocked**, not failed. It counts as "blocked by infrastructure", not as a failure: fail rate, times stuck and health
   are unchanged, and there's no auto-replace.
2. The leader is told it isn't the worker's fault and is not woken for it, so no Claude usage is spent on it. The feed
   gets a line too.
3. The task is retried by itself when the service is back: Ollama or ComfyUI on the next health check that finds it up,
   the rate limit after `limits.infra_retry_claude_s` (default 600 s), anything else after `limits.infra_retry_s` (60 s).
   After `limits.infra_max_retries` (3) it fails, still not counted against the worker.
4. Leaders can't fire or replace someone whose recent failures or stuck reason are only infrastructure, or when their
   reason is infrastructure ("Ollama was unreachable"). They get, for example: "Ike's failures were Ollama being
   unreachable, not Ike: retry when it's back". For a real problem with the agent's own work, they pass
   `override_reason`, which is shown in the feed. You can always fire anyone from the dashboard.
5. Leaders can't change someone's tier "to avoid the GPU" (the scheduler already makes Ollama and ComfyUI take turns), or
   move the same person back and forth between tiers more than twice in 30 minutes. Each move to a Claude tier spends
   Claude usage.

**Budgets.** You can set a token budget on any leader. When its whole subtree goes over budget, the leader gets an alert and hiring under it freezes. Each agent also keeps a record: tasks done and failed, times stuck, tokens, and Claude Code cost.

## Stopping Workforce

Click **⏻ Quit** in the dashboard header (on a phone: **More → Quit Workforce**). Everything is saved, every business stops,
and the window closes; next time you start Workforce, agents pick up where they left off. Closing the window with its X
does the same, and Workforce also saves every few seconds, so a crash or power cut loses at most a few seconds of work
(a reply a model was halfway through writing is redone).

While Workforce runs it keeps the computer from going to sleep, so agents keep working overnight; the screen can still
turn off. Set `keep_awake: false` in `config.yaml` to let the computer sleep as usual.

## Running several businesses

The business menu at the top left (next to the Workforce logo) switches between businesses and starts new ones:

- **+ New business** creates a separate company with its own CEO, Chief of Staff, staff, tasks, playbook and workspace
  folder (`workspaces/<name>`). You can give it a first directive right away.
- Every business keeps running while you look at another. The menu shows each one's working, stuck and
  question counts, and a red dot on the menu button means another business needs your attention.
- All businesses share your GPU machines (one queue, so two busy businesses don't overload a graphics card, and image
  jobs and local models take turns on a shared card), the
  Claude daily budget (when it's reached, every business switches to Local), installed agents and settings. Each has its
  own brain mode switch.
- **Rename** and **Archive** are in the same menu. Archiving stops a business's staff and keeps its files and memory;
  restore it from the menu's *Archived* list any time.
- Businesses are listed in `workspaces/companies.json`. Your original workspace is the first business.

Inside one business, **+ New division** still adds another top-level leader (a division with its own head).

## Talking to the company: the Chief of Staff

You don't need to write good prompts. Your directives go to the **Chief of Staff**, a communications office beside the
CEO. It:
- interprets what you meant, using its notebook of your preferences
- writes a structured brief (objective, deliverables, constraints, success criteria, assumptions) and sends it to the CEO
  or to the department that owns the work
- asks you one short question, with a proposed default, only when an ambiguity would really change the outcome
- withdraws its questions that events have settled, and replaces an old question with a new one instead of adding
  another. Withdrawn questions leave your panel; the feed shows "Withdrawn" with the reason
- turns the CEO's reports back into plain summaries: outcome first, where the files are, what needs your decision

You can see each brief in the feed. You can still give a direct order to any leader from the directive box or the drawer.
To turn the Chief of Staff off, set `comms.enabled: false`.

## Brain modes: local, cloud, or let the company decide

A switch in the header (or `--local` / `--cloud`) sets how the whole company thinks:

| Mode | What happens |
|---|---|
| **Auto** (default) | Everyone runs on their own tier. Leaders are shown what's ready *right now* (machines, pulled models, installed agents) and pick free local brains when they're good enough, Claude when quality or judgment matters. |
| **Local** | Every paid tier runs on its local fallback (below). Saves Claude tokens. |
| **Cloud ⚡** | Fastest. Local tiers are upgraded to Claude (`local` → Haiku, `local_lead` → Sonnet manager, OpenClaw/Hermes → Claude Code or Sonnet). Needs an API key or a signed-in Claude Code. |

**Claude without an API key.** The Claude tiers (`executive`, `manager`, `senior`, `junior`) reach Claude in this order:

1. `ANTHROPIC_API_KEY` set: the Claude API, billed per token. Nothing else changes.
2. No key, Claude Code installed and signed in (`claude`, then `/login`): your Claude Pro/Max subscription. Each step is one `claude -p` call with Claude Code's own tools, CLAUDE.md, plugins and MCP servers switched off. The model answers in structured JSON naming the Workforce tools to call, and Workforce runs them, so step caps, stuck detection and budgets work as with the API. Usage counts against your plan's limits. The dashboard shows these brains as `claude-login`.
3. Neither: the company starts in Local mode and every paid tier runs on its local fallback.

If Local mode was switched on only because Claude was unreachable, it switches back to Auto once a key or a Claude Code sign-in appears: at the next start, or when the Setup page sees the sign-in. Local mode you chose yourself stays on. To keep these tiers off your subscription, set `claude_code.brains_use_login: false`. More settings, under `claude_code`:

| Setting | Default | What it does |
|---|---|---|
| `brain_max_concurrent` | `3` | How many `claude -p` brain calls run at once |
| `brain_timeout_s` | `600` | Longest one step may take before it's stopped |
| `brain_fallback_model` | `sonnet` | Model Claude Code switches to when the tier's model is busy or not on your plan |

**Brain advisor.** Ask "which agents or models should I use for X?":
- through the Chief of Staff in the directive box
- in the Insights tab's advisor panel
- with `GET /api/recommend?task=...`

It checks your actual capacity (Ollama machines and the models they have pulled, ComfyUI machines, OpenClaw, Hermes, Claude Code, your API key), then recommends a free local option and a Claude option for each kind of work: code, images, research, writing, bulk work, leadership. It also says what isn't ready and how to fix it, e.g. `ollama pull qwen2.5:32b`. Leaders have the same advisor as a tool (`recommend_brains`).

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

- **No API key?** If Claude Code is installed and signed in, the Claude tiers run on your subscription (see "Claude without an API key" above). If it isn't, the company starts in Local mode and tells you so.
  With `claude_code.use_subscription: true` (the default), the API key is hidden from Claude Code workers, so they bill your
  Pro or Max plan rather than the API.
- **Subscription usage is still counted.** Tokens from `claude -p` count toward `limits.claude_daily_token_budget` like API
  tokens. The dollar figure is Claude Code's list-price estimate (`total_cost_usd`); a subscription isn't billed per token.

## Internet research

Workers have `web_search` and `fetch_url`. Fetched pages are cleaned to readable text, and long pages can be read in chunks.

| Search backend (`web.search`) | Notes |
|---|---|
| `duckduckgo` (default) | Free, no key. Can be rate-limited. |
| `searxng` | Self-hosted, private, unthrottled: `docker run -p 8080:8080 searxng/searxng`. Set `web.searxng_url` and enable the JSON format in its settings. |
| `brave` | Needs `BRAVE_API_KEY`. |

Fetching private or LAN addresses is blocked unless `web.allow_private: true`. OpenClaw and Hermes workers use their own web tools.

## Seeing what's going on

- **Org chart.** Choose what the card colours show with *Colour by*: status, health, utilization, success rate or cost. Every card
  shows a health score, how busy the agent is, and its success rate. Leader cards also roll up their department: staff,
  busy %, success %, open work, stuck count.
- **Insights tab.** Company KPIs, and a sortable departments table: health, utilization, success, throughput per hour,
  paid vs local tokens, stuck count. Also directive progress bars, tier economics, an agent leaderboard, and the brain advisor.
- **Feed.** Briefs, reports, alerts and HR events, with filters.

## Self-improvement

- **Performance reviews.** Every `improvement.review_every_tasks` completed tasks, a leader gets a scorecard of their
  team, with suggestions:
  - coach people who fail often
  - move reliable people from paid to free tiers
  - upgrade or replace people who keep getting stuck

  Leaders act with `coach`, `set_tier`, `fire` and restructuring.
- **Retrospectives.** When a directive is delivered, the owning leader records lessons and adjusts the org.
- **Playbook.** Lessons from workers (`finish(lesson=...)`), leaders and you are stored in the company playbook, which is
  also saved as `PLAYBOOK.md` in the workspace. The most relevant lessons are injected into each agent's prompt for every
  task, so the company gets better at the kinds of work it does often.
- **Coaching notes.** Standing instructions a manager (or you, from the drawer) gives someone. They persist, and a
  replacement inherits them.

## Adding a second GPU machine (e.g. an RTX 2070 Super)

An RTX 2070 Super has 8 GB of VRAM:
- **Ollama:** 7–8B models at Q4 quantization, such as `qwen2.5-coder:7b`, `llama3.1:8b` or `qwen3:8b`.
- **ComfyUI:** SD 1.5 runs fast. SDXL works; try `--lowvram` if you hit out-of-memory errors.

Keep larger models on your main machine.

1. On the box, make Ollama listen on the network:

   ```bash
   OLLAMA_HOST=0.0.0.0 ollama serve
   ```

   Then pull the models you want:

   ```bash
   ollama pull qwen2.5-coder:7b
   ```

2. Start ComfyUI listening on the network (from its install folder):

   ```bash
   python main.py --listen 0.0.0.0
   ```

3. Open ports 11434 and 8188 to your LAN only. Neither service has authentication.
4. In `config.yaml`, list both machines:

   ```yaml
   ollama:
     hosts:
       - {name: main,    url: http://localhost:11434,    max_concurrent: 1}
       - {name: gpu-box, url: http://192.168.1.50:11434, max_concurrent: 1}
   comfyui:
     hosts:
       - {name: gpu-box, url: http://192.168.1.50:8188, max_concurrent: 1}
   ```

How requests are routed:
- Each request goes to a machine that has the model, preferring the least busy one.
- When every slot is full, agents queue. They show "Waiting for a free GPU", which doesn't count as stuck.
- An unreachable machine is marked down and the request fails over to another machine. Machines are health-checked every 20 seconds, and the dashboard header shows their status.
- To pin a tier to one machine, set `host: gpu-box` on it. For ComfyUI, set `comfyui.host`.

OpenClaw and Hermes use their own model settings. Point their Ollama provider at the box, `http://192.168.1.50:11434`, so they use its GPU too.

## Images: models, LoRAs and samplers

`list_image_models` shows what each ComfyUI machine has: LoRAs, diffusion models, checkpoints, text encoders, VAEs,
samplers and schedulers. It only reads. Agents are told to check it before planning art that needs a particular LoRA or
model. Agents never download LoRAs or models themselves, and there's no download tool for them. When one they need
isn't installed, they ask their boss once, naming the exact file, where it comes from and its size. They suggest only a
LoRA they'll actually use, so your disk doesn't fill with unused ones, and when unsure they try without it first.

`generate_image` takes these optional settings on top of the prompt, size, steps and seed:
- `sampler`, `scheduler`, `cfg`: set on the workflow's sampler nodes (`KSampler`, `KSamplerAdvanced`, `KSamplerSelect`,
  `BasicScheduler`, `CFGGuider`). Left out, the workflow's own values are used.
- `loras`: a list of `{name, strength}`, strength 1.0 by default. Workforce adds the LoRA loaders to any workflow, right
  after the model loader: `LoraLoaderModelOnly` for a diffusion model (`UNETLoader`), or `LoraLoader` when the
  workflow's prompt takes its CLIP from a checkpoint. No separate template is needed per LoRA.
- A LoRA name can leave out its folder and extension (`coloring_book` finds `styles/coloring_book.safetensors`). A LoRA,
  sampler or scheduler that isn't installed is an error that lists the installed ones, before anything is rendered.

Workflow templates can give placeholders a default: `"{{sampler|er_sde}}"` uses `er_sde` when no sampler is given, and
`"{{cfg|1.0}}"` becomes the number 1.0. The built-in `txt2img.json` and `krea2_turbo.json` use this, and templates
without defaults work as before.

## Ollama and ComfyUI on one graphics card

Ollama and ComfyUI each try to fill the graphics card. On one card (for example a 16 GB RX 9070 XT), an image model
such as Krea 2 (about 12.5 GB plus its 5 GB text model) and a 12B Ollama model (about 11.5 GB) don't fit together, and
ComfyUI crashes. Workforce makes them take turns:

1. When an Ollama and a ComfyUI run on the same machine, they share one GPU lease. Local-model work (Ollama requests,
   OpenClaw and Hermes runs) or image jobs hold it, never both.
2. Before an image job, Workforce waits for running model requests to finish, holds new ones back, and unloads Ollama's
   models from the card. Ollama loads them again on the next request. Unloading also ends Ollama's model process, which
   frees its system RAM as well (about 12 GB for a 12B model, even with the model fully on the GPU). That leaves room
   for Windows to keep ComfyUI's model files cached, so a big image model isn't read from disk again for every job.
3. Before model work resumes, Workforce asks ComfyUI to free its memory. If that fails, the work runs anyway.
4. An OpenClaw or Hermes run holds the model side for its whole run. Image jobs wait for it, and it waits for a running
   image job.
5. Once an image job is waiting, new model requests queue behind it, so queued image jobs run back to back and the
   image model loads once per batch, not once per image. After 3 images in a row (or 5 minutes of images), waiting
   model work goes first. Raise `max_image_batch` if you'd rather have longer image batches.

Waiting agents show it on their card, for example "Waiting for the GPU: an image job is running". This doesn't count as
stuck. The dashboard header shows who holds each shared card and what's waiting, for example
"GPU local · image job: Iris (2 image jobs waiting)". The same is in `/api/state` under `compute[].gpu_lease`.

If ComfyUI is down, or answers with HTTP 500 (it does after a GPU driver crash, until restarted), image jobs fail in
seconds with "ComfyUI needs a restart" instead of waiting for the timeout. Models aren't unloaded for a job that can't run.

Settings in `config.yaml` (defaults shown):

```yaml
gpu:
  share: auto              # off: never take turns
  max_image_batch: 3       # images in a row before waiting model work goes first
  image_batch_s: 300       # or this many seconds of images
  unload_ollama: true      # unload Ollama's models before an image job
  free_comfyui: true       # ask ComfyUI to free its memory before model work resumes
```

Hosts are on the same card when they're on the same machine (`localhost`, `127.0.0.1` and `0.0.0.0` all count as this
computer). For machines with several cards, or two addresses for one machine, set the same `gpu_group` on the hosts that
share a card:

```yaml
ollama:
  hosts:
    - {name: main, url: http://localhost:11434, gpu_group: rx9070}
comfyui:
  hosts:
    - {name: main, url: http://127.0.0.1:8188, gpu_group: rx9070}
```

OpenClaw and Hermes take turns on this computer's card (the one under a local Ollama).

## Installing agents and models from Workforce

Setup → **Agents and models** installs and manages everything without a terminal:

- **Agent programs:** one-click **Install** for Ollama, Claude Code, OpenClaw and Hermes Agent, using each project's official
  installer. On a desktop the installer opens in its own window, so you can follow it and answer its questions; on a machine
  with no desktop it runs in the background with its output shown on the page. Workforce notices the program as soon as it's
  installed (no restart), makes its tier hireable, and tells the company in the feed. OpenClaw and Hermes are then set up
  on your local Ollama automatically (see below). **Run first-time setup** opens an agent's own setup wizard (sign-in for
  Claude Code; `openclaw onboard` or `hermes setup` if you want to change how OpenClaw or Hermes is set up).
- **Models:** download Ollama models with a progress bar: the models your tiers use, a recommended list sized by GPU
  memory, or any model from `ollama.com/library`. Downloads go to this computer by default, or to any Ollama machine you've added.
- **Add another agent program:** any command-line agent that takes a task and prints an answer becomes a new worker tier.
  Give its command and arguments (`{prompt}`, `{workspace}`, `{model}` are filled in per task), optionally with install and
  setup commands. These are saved in `custom_agents.yaml` next to `config.yaml`.

Installs only ever run the fixed official commands, or commands you typed for your own agents. Install requests from other
websites open in your browser are refused.

## Importing Claude Code, Nimbalyst and claude.ai sessions

The **Import** tab brings earlier work into the company.

- **Claude Code sessions** are read from the transcripts Claude Code saves on the computer running Workforce
  (`~/.claude/projects`, or `%USERPROFILE%\.claude\projects` on Windows; `CLAUDE_CONFIG_DIR` moves it). Nimbalyst runs
  Claude Code underneath, so Claude sessions started in Nimbalyst appear in the same list (its own board data isn't imported).
  Sessions are grouped by project folder, newest first, with a search box. For each one:
  - **Continue as a task** sends it to the company as a directive: the original goal, where it left off, the files it
    touched and the project folder. It includes a `[resume-claude-session: <id> cwd: <folder>]` line. A Claude Code (coder)
    worker whose task carries that line runs `claude --resume <id>` in that folder, so it continues the exact session with
    its history. Only the first coding task of that directive resumes it.
  - **Lessons…** suggests lessons from the corrections you made in the session (and how it ended). Tick and edit them, then
    save them to the playbook.
  - **Copy transcript** saves a readable Markdown copy under `imports/claude-code/` in the workspace.
- **Nimbalyst share links:** paste a link from Nimbalyst's Share menu
  (`https://share.nimbalyst.com/share/…#key=…`) and choose **Preview**. Nimbalyst encrypts a share on the sharer's
  computer, and the `#key=…` part of the link is the key. Workforce downloads the encrypted share from Nimbalyst and
  decrypts it on the computer running Workforce. The key is never sent to Nimbalyst or anywhere else, and Workforce
  doesn't log or save it; only the share id is kept. A shared session (or file) offers the same actions as a local
  session: **Continue as a task** (with the transcript copied to `imports/nimbalyst-share/`; it can't be resumed with
  `claude --resume`, since the session isn't on this computer), **Lessons…**, **Save transcript** and **Start a business**.
  This needs Workforce to reach `share.nimbalyst.com`. Deleted or expired shares, and a link copied without its key, get a
  plain error.
- **claude.ai conversations:** on claude.ai, open Settings, then Privacy, and choose Export data. Upload the `.zip` you're
  emailed (or the `conversations.json` inside it). Each conversation can be copied to `imports/claude-ai/` or mined for lessons.

Everything shown or saved passes through secret redaction, session ids are checked before any file is read, and only
files inside the Claude projects folder are opened.


**Start a business from a session.** Every Claude Code session, Nimbalyst share and claude.ai conversation on the Import tab has a
**Start a business** button. Workforce creates a new business, copies the full (redacted) transcript into its
`imports/` folder, and briefs its Chief of Staff to turn it into a plan that fits Workforce:

- `BUSINESS_PLAN.md`: the goal and offer, 30- and 90-day targets, risks and a cheap first test, and what it needs from
  you (money, accounts, decisions)
- an org design: departments, leaders, teams and each role's tier, checked against what's installed
  (`recommend_brains`) and within your hiring limits and Claude budget
- a phased roadmap with first tasks per department

By default the business reports the plan and waits for your approval before hiring beyond its CEO and Chief of
Staff; choose *Start working right away* to skip that. For a Claude Code session, the brief also carries the resume
line, so the original coding work can continue as part of the plan.

## Finding what's already installed

Workforce uses the Ollama and ComfyUI you already have; you don't need to install or configure them again.

- **Ollama** is looked for on its usual port (and `OLLAMA_HOST`) and as a program on disk. If it's installed but not running,
  Workforce starts it when it starts (turn off with `ollama: autostart: false`).
- **ComfyUI** is looked for on port 8188 (portable and manual installs), 8000 (ComfyUI Desktop) and 8189, on `COMFYUI_URL`,
  and as ComfyUI Desktop or a ComfyUI folder in your home folder, Desktop, Downloads, Documents and the top of each drive
  (portable, git, Stability Matrix and Pinokio installs). Setup's **Found on this computer** has a **Start ComfyUI** button.
- **Models already downloaded are used.** If a tier's Ollama model isn't installed, the closest installed one stands in (same
  family first, then the largest that isn't bigger), and the configured model comes back as soon as it's downloaded. Likewise,
  images use an installed checkpoint when the configured one isn't there. With no checkpoints at all but Krea 2 Turbo
  installed (`krea2_turbo_fp8_scaled`, `qwen3vl_4b_fp8_scaled`, `qwen_image_vae`), images use the built-in
  `krea2_turbo.json` workflow. `config.yaml` is never changed; Setup lists what
  stands in for what.

## OpenClaw and Hermes Agent

Install either one from Setup (above) or normally. If its binary is on your `PATH`, Workforce detects it and adds its tier (`openclaw` or `hermes`) to the hireable worker tiers.

**Workforce sets them up for you.** When Workforce starts, and right after either one is installed, it checks whether
OpenClaw and Hermes have a model configured (`~/.openclaw/openclaw.json`, `~/.hermes/config.yaml`). One that isn't set up gets
set up on your local Ollama, starting Ollama and downloading the model first if needed. One that is already set up is left
alone. Progress shows on its card in Setup, which also has **Set up automatically** / **Set up again** buttons. Turn this off with
`auto_setup_agents: false`. What it runs:

- OpenClaw: `openclaw onboard --non-interactive --accept-risk --skip-health --mode local --auth-choice ollama --custom-base-url <ollama> --custom-model-id <model>`
  (`--accept-risk` acknowledges that OpenClaw's agent can run commands; Workforce keeps it in the business's workspace).
- Hermes: `hermes config set` for `model.provider custom`, `model.base_url <ollama>/v1`, `model.default` and
  `model.context_length 65536`. Hermes needs a 64K context window and Ollama gives less by default, so Workforce first
  makes a 64K copy of the model in Ollama (`<model>-ctx64k`, no extra download). A 64K window uses a lot of GPU memory; on
  an 8 GB card Hermes runs, but slowly.

Details of each:

- **OpenClaw:** Workforce runs it headless:

  ```bash
  openclaw agent exec --message-file - --cwd <workspace> --model ollama/qwen3.5:9b --local-model-lean --json
  ```

  The prompt goes in on stdin, and the final answer is extracted from the JSON.
- **Hermes Agent:** Workforce runs:

  ```bash
  hermes -z "<prompt>"
  ```

  This is one-shot mode, and stdout is the final answer. If it stalls waiting for command approval, add `--yolo` to `cli_agents.hermes.args`. Hermes then runs commands unattended.

Any other CLI agent can be added the same way under `cli_agents:` (`bin`, `args` with `{prompt}`/`{workspace}`/`{model}`, `prompt_via: stdin|arg`, `output: json|text`) plus a tier with `provider: cli_agent`.

## Nimbalyst?

Nimbalyst is a desktop app for running and steering Claude Code and Codex sessions side by side. It complements Workforce rather than replacing it: it's a cockpit for a human, not an orchestrator where agents hire and manage agents. Open the company workspace folder in it to read, edit and review what your agents produce.

## Dashboard

- **Header:**
  - staff, working, waiting, stuck and fired counts
  - tokens and Claude Code cost
  - questions waiting for you
  - the local-only toggle and the Claude usage meter
  - GPU machine status, and who holds each card that Ollama and ComfyUI share
  - **+ New division**, to hire a top-level leader
- **Org chart:** a collapsible tree of any depth. Each card shows status, tier and brain, current activity and task, progress, tokens, and time since last activity. Stuck cards pulse red. Fired agents are listed under *Former staff*.
- **Agent drawer** (click a card): live activity log, assignments, notebook and task history. Actions:
  - pause/resume, message
  - give a directive (leaders only), hire report, insert a layer above the team, budget
  - move, promote
  - fire, or fire & replace with a choice of tier
- **Tasks:** a board of unassigned, queued, in-progress, blocked (waiting on Ollama, ComfyUI or the Claude limit; retried by itself), done and failed tasks. Click a task to see its brief, result and handoff notes, or cancel it.
- **Files:** manage the company workspace:
  - browse folders, preview text and images (ComfyUI output)
  - upload with the Upload button or by dropping files onto the list; download files, or any folder as a zip
  - new folder, new file, rename, move (or drag a file onto a folder), and edit text files in place
  - delete to *Deleted*, where items can be restored for 30 days
  - *Show in folder* opens File Explorer at that file (on the PC running Workforce)
- **Right panel:**
  - the directive box, with a choice of target (the Chief of Staff by default, the CEO, or a direct order to any leader)
  - questions for you at the top, newest first: who asked and when, the question in bold, the details folded to three lines (Show more), one-tap buttons when it offers A/B/C options or a "reply approve all", and an answer box. The feed is one line per item (time, who, a coloured icon for the kind), click to expand. The directive box sends to the Chief of Staff by default ("Send to Zoe"). "⇔ Wide" widens the panel; it's remembered
  - the red "Questions for you" bubble in the header (and the count on the phone's Talk button) opens a panel with only
    the open questions, from any tab: one card each, with the answer box and one-tap buttons. Answered cards drop out as
    you go. If other businesses have questions too, a link there switches to them. Close it with ×, Esc or Back
  - the feed of directives, reports, alerts and HR events, with filters

## API

| Method | Path | Body / notes |
|---|---|---|
| GET | `/api/state` | full snapshot |
| WS | `/ws` | snapshot, then batched live events |
| POST | `/api/directives` | `{text, to_id?}` |
| POST | `/api/hire` | `{kind, tier?, title, specialty, name?, parent_id?, first_task?}` |
| POST | `/api/insert_layer` | `{over: [ids], title, specialty, tier?}` |
| POST | `/api/agents/{id}/message` | `{text}` |
| POST | `/api/agents/{id}/fire` | `{reason, replace, tier?}` |
| POST | `/api/agents/{id}/pause` · `/resume` | resume also retries an agent in error |
| POST | `/api/agents/{id}/move` | `{new_parent_id}` (null = top level) |
| POST | `/api/agents/{id}/promote` | `{title, tier?}` |
| POST | `/api/agents/{id}/budget` | `{tokens}` |
| GET | `/api/agents/{id}/log` | full activity log |
| POST | `/api/settings` | `{brain_mode?: auto/local/cloud, local_only?, claude_daily_token_budget?}` |
| GET | `/api/recommend?task=` | brain advisor: capacity, tier readiness, recommendations |
| GET | `/api/metrics` | agent, department, directive, tier and company metrics |
| GET | `/api/playbook` · POST `/api/lessons` | the playbook; `{topic, text}` adds a lesson |
| POST | `/api/agents/{id}/guidance` | `{text}` sets coaching notes |
| POST | `/api/agents/{id}/tier` | `{tier, reason}` changes the tier without firing |
| GET/POST | `/api/setup/...`, `/setup` | setup: API key, machines, config editor |
| POST | `/api/questions/{id}/answer` | `{answer}` |
| POST | `/api/tasks/{id}/cancel` | `{text}` (reason) |
| GET | `/api/files?path=` · `/api/file?path=` | workspace browser and raw files |

## Keeping API keys out of GitHub

- **Where keys live.** Keys are stored in environment variables or in `~/.workforce/secrets.env` (mode 600, outside the
  repo; this is where the Setup page saves them). `config.yaml`, `.env*`, `*.pem`, `*.key` and the workspaces are all
  gitignored. Put keys in your environment, never in `config.yaml`: it only names the env var (`api_key_env`).
- **Git hooks.** `scripts/install.sh` / `install.ps1` run `git config core.hooksPath .githooks`. After that, every
  commit and every push is scanned by `scripts/check_secrets.py`. It catches well-known key formats (Anthropic, OpenAI,
  GitHub, AWS, Google, Hugging Face, Slack, private keys) and the exact values of the keys on your machine. A failed scan
  stops the commit or push. In a fresh clone, run `git config core.hooksPath .githooks` once.
- **GitHub Action.** `.github/workflows/secret-scan.yml` scans every push, and the full history, on GitHub's side too.
- **Agents can't leak them.**
  - Shell commands that agents run get no credential environment variables.
  - OpenClaw and Hermes get none of Workforce's keys; they use their own configured providers.
  - Any real key value, or anything that looks like a key, is replaced with `[REDACTED]` in tool output, agent logs, the feed, the playbook, saved state, the event log, and in files agents write.
- **Deliberate fakes.** Test fixtures that look like keys are allowed only by fingerprint in `.secretscan-allow`, which
  holds SHA-256 hashes and never the values. You can also add `secret-scan: allow` on a line.
- **GitHub's own protection.** Also turn on GitHub's push protection if your plan has it: repo Settings → Code security.

Manual checks: `python scripts/check_secrets.py --all` (tracked files) and `--history` (every commit).

## Using Workforce from your phone

Workforce works in your phone's browser (Android or iPhone). On a narrow screen it switches to a phone layout with a bottom bar: **Org, Tasks, Files, Talk** (the directive box and feed) and **More** (Insights, Playbook, Import, brain mode, Setup, sign out). The business switcher stays at the top, so you can change business from the phone too.

Only this PC can open Workforce until you turn on remote access. Other devices then have to sign in with a password.

### At home, on the same Wi-Fi

1. On the PC, open **Setup → 4 · Phone and remote access**.
2. Choose a password (8 or more characters).
3. Click **Turn on remote access**, then restart Workforce. Workforce now listens on your network at port 8765. With `--app` the port is fixed at 8765 so the address doesn't change.
4. Windows asks whether to allow Workforce through the firewall: choose **Private networks** only. If you missed that prompt, click **Allow through Windows Firewall** in Setup.
5. On the phone, open the **On the same Wi-Fi** address that Setup shows (for example `http://192.168.1.20:8765`) and sign in.
6. Optional: in Chrome's menu, choose **Add to Home screen**.

### Away from home, with Tailscale

[Tailscale](https://tailscale.com/download) links your own devices into a private network, so you never have to open your router.

1. Install Tailscale on the PC and on the phone, and sign in to the same account on both.
2. Turn on remote access in Setup (the steps above). Setup then shows the PC's Tailscale address, such as `http://my-pc:8765` or `http://100.x.y.z:8765`.
3. Open that address on the phone, with Tailscale switched on, and sign in.

For https, which a full app install needs (offline shell, no browser bar), run this on the PC:

```bash
tailscale serve --bg 8765
```

Then open `https://my-pc.<your-tailnet>.ts.net` on the phone. Requests that come through `tailscale serve` still have to sign in.

### Security

- **Never port-forward Workforce on your router.** Workers can run commands on this PC. Use Tailscale to reach it from outside.
- A password is always required for other devices. It is stored only as a salted PBKDF2 hash in `~/.workforce/auth.json`. After 5 wrong passwords in 5 minutes, sign-in is blocked for a while.
- Sign-ins last 30 days. If you lose a phone, click **Sign out all devices** in Setup. Changing the password does the same.
- To turn phone access off, use the toggle in Setup and restart.

## Security notes

- Workers run real shell commands (`run_command`) and edit files inside the workspace, on your machine. Set `tools.allow_shell: false` to disable this.
- The PC running Workforce needs no sign-in. Every other device, and anything coming through a proxy (including `tailscale serve`), must sign in with the password from Setup. See [Using Workforce from your phone](#using-workforce-from-your-phone).
- `claude_code.permission_mode: acceptEdits` is the conservative setting. `bypassPermissions` lets Claude Code run any command unattended. Hermes with `--yolo` is similar.
- Ollama and ComfyUI on a second machine are unauthenticated. Expose them to your LAN only.

## Tests

```bash
python -m pytest tests
```

The tests run offline. They cover mock companies end to end (nesting, stuck → fire → replace, HR actions, restarts), plus the Claude API, Ollama, Claude Code, OpenClaw, Hermes, GPU-pool and ComfyUI code paths, using stub clients, fake binaries and mock HTTP servers.

## Roadmap

- A git worktree per `coder` worker, with the manager merging the work back
- The Claude Agent SDK as an alternative to the Claude Code CLI
- Remote orgs: one Workforce server acting as a department inside another, for nesting across machines
- Per-department budgets in dollars
