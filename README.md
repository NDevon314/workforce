# Workforce

A self-managing AI company that runs on your own machine. You say what you want; AI leaders hire a team, hand out the
work, check it and report back.

<p align="center">
  <img src="docs/images/dashboard.png" alt="Simple view: the Inbox with a question about paper from Willow Studio, a made-up business" width="900">
</p>

## What it does

- **Runs a company of agents.** A CEO and the leaders under it hire, fire and restructure their own teams, to any
  depth. Workers write files, run commands, search the web and generate images.
- **Takes plain requests.** A Chief of Staff turns what you type into a clear brief, and turns the reports back into
  short summaries.
- **Lets you steer.** Staff look into things first, then bring you 2 to 4 real options at the choices that matter. Answer
  with one tap or in your own words; what you decide reaches everyone it affects.
- **Uses whatever brains you have.** The Claude API (Opus, Sonnet, Haiku), your Claude Pro/Max subscription through
  Claude Code, GPT through your ChatGPT account, free local models on Ollama (on one or more machines), Claude Code as a headless engineer, and the free
  local agents OpenClaw and Hermes Agent. Images come from ComfyUI.
- **Watches its staff.** Stuck or stalled agents are caught and re-woken, replaced or reported. Failures caused by your
  setup (Ollama down, GPU busy, rate limit) are retried instead of blamed on the worker.
- **Keeps Claude usage in check.** Local mode, a daily token budget, a plan meter for your subscription's 5-hour and
  weekly limits, and an automatic switch to local models near the limit.
- **Shows everything live.** Every agent's activity, health and cost on an org chart; your questions with one-tap
  answers and the pictures they're about; works from your phone.
- **Runs several businesses at once,** each with its own staff and workspace, sharing your GPUs and budget.

## Quick start

1. **Get it.** On this page click **Code**, then **Download ZIP**, and unzip it where you want to keep it. If you use git,
   clone it instead: then Workforce also updates itself each time it opens.
2. **Open it.** The first time takes a few minutes.
3. **Follow the welcome page.** Connect one AI (Claude, ChatGPT, or a free one on your computer), then say what your
   business is in a sentence.

**Windows:** double-click **Start Workforce**. If Python is missing, it offers to install it. You also get a **Workforce**
shortcut on your Desktop and in the Start menu. If Windows warns about a downloaded file, choose **More info**, then
**Run anyway**.

**Mac:** double-click **Start Workforce.command**. The first time, macOS blocks it, because it comes from the internet: the
steps to allow it are in [Installing and running](docs/installing.md#mac). Mac support is new, so please report what goes wrong.

**Linux** (needs Python 3.11 or newer):

```bash
./scripts/install.sh
```

```bash
./scripts/run.sh
```

Workforce opens in its own window, or in your browser. It doesn't need Claude Desktop. Everything you connect can be changed
later in **⚙ Settings**.

New here? Read [Getting started](docs/getting-started.md), one page.

**Try the demo first.** Demo mode uses scripted brains, so it needs no keys, GPU or network:

```bash
pip install -r requirements.txt
```

```bash
python -m workforce --mock
```

Then open http://127.0.0.1:8765 and ask for something.

No API key? If Claude Code is installed and signed in, the Claude tiers run on your subscription. If not, the company
runs on local models. Manual install, command-line flags and stopping Workforce are in
[Installing and running](docs/installing.md).

## How it works

```
You ──rough request──▶ Chief of Staff ──clear brief──▶ CEO ──▶ VP / Head of … ──▶ Team lead ──▶ Workers
   ◀──plain summary───                ◀──report──          ◀── complete_task ◀──             ◀── finish
```

- **Leaders** (CEO, VPs, managers) wake up for an event: a directive, a report from below, a question, an alert. Each
  turn starts from a fresh briefing and a notebook, so a leader can run for days. Leaders don't do hands-on work: they
  hire, assign, review and report.
- **Workers** take one task at a time and use tools (files, shell, web, local models, image generation) until they
  call `finish`. Claude Code, OpenClaw and Hermes workers run as separate programs.
- **Questions** come to you as cards with A/B/C buttons, and with the images when they're about art.
- **Supervision** flags agents that go quiet, loop, error or stall, and tells their leader, who can message, reassign or
  fire and replace them. A replacement inherits the open work, notes and team.
- **State is saved** every few seconds. A restart picks up where the company left off.

More in [How it works](docs/how-it-works.md).

## Configuration

Settings live in `config.yaml`. Start from the example:

```bash
cp config.example.yaml config.yaml
```

Or edit it in **⚙ Settings**, under **Advanced settings**, which checks it before saving. Everyday choices made in
Settings are saved in `preferences.yaml`, which wins over `config.yaml`. The settings people change most:

| Setting | What it does | More |
|---|---|---|
| `brain_mode` | `auto`, `local` or `cloud` | [Brains and tokens](docs/brains-and-tokens.md) |
| `limits.claude_daily_token_budget` | Switch to local models when the day's Claude tokens reach this | [Saving Claude tokens](docs/brains-and-tokens.md#saving-claude-tokens) |
| `ollama.hosts`, `comfyui.hosts` | Your GPU machines | [GPUs and images](docs/gpu-and-images.md) |
| `tools.allow_shell` | Let workers run shell commands | [Security](docs/security.md) |
| `comms.enabled` | The Chief of Staff | [How it works](docs/how-it-works.md#talking-to-the-company-the-chief-of-staff) |

## Features and docs

**[Getting started →](docs/getting-started.md)**: one page on starting a business and steering it.

**[Every feature explained →](docs/features.md)**: every button, number and setting in the dashboard, and what it does.

**[How it compares →](docs/comparison.md)**: Workforce next to Paperclip, CrewAI, MetaGPT, Devin and others.

| Topic | Page |
|---|---|
| Leaders, workers, supervision, stalls, firing, infrastructure failures, budgets, the Chief of Staff, several businesses, self-improvement | [How it works](docs/how-it-works.md) |
| Auto, Local and Cloud brain modes; Claude through your subscription; GPT through your ChatGPT account; the brain advisor; saving tokens; the plan meter | [Brains and tokens](docs/brains-and-tokens.md) |
| A second GPU machine; Ollama and ComfyUI sharing one card; image models, LoRAs and samplers | [GPUs and images](docs/gpu-and-images.md) |
| Installing; flags; installing agents and models from Settings; OpenClaw and Hermes Agent | [Installing and running](docs/installing.md) |
| Claude Code sessions, Nimbalyst share links and claude.ai exports; starting a business from a session | [Importing earlier work](docs/importing.md) |
| Header, org chart, agent drawer, tasks, files, questions, insights | [The dashboard](docs/dashboard.md) |
| Same Wi-Fi, Tailscale, sign-in | [Using Workforce from your phone](docs/phone.md) |
| Endpoints | [HTTP API](docs/api.md) |
| Keys, the secret scan, what agents can reach | [Security](docs/security.md) |

All docs: [docs/](docs/README.md).

## Phone access

Workforce works in your phone's browser, with a phone layout (Updates, Inbox, Tasks, Messages, Docs, Org, More).

1. On the PC, open **⚙ Settings → Phone and remote access**, choose a password and turn on remote access.
2. Restart Workforce.
3. On the same Wi-Fi, open the address Settings shows and sign in. Away from home, use
   [Tailscale](https://tailscale.com/download).

Never port-forward Workforce on your router. Full steps: [Using Workforce from your phone](docs/phone.md).

## Security

- Workers run real shell commands and edit files inside the workspace, on your machine. Set
  `tools.allow_shell: false` to turn that off.
- Keys live in environment variables or `~/.workforce/secrets.env`, outside the repo. Commands that agents run get no keys,
  and key-like text is replaced with `[REDACTED]` in logs, the feed and files agents write.
- Git hooks and a GitHub Action scan every commit and push for keys. In a fresh clone, run
  `git config core.hooksPath .githooks` once.
- Devices other than this PC must sign in with a password.

More in [Security](docs/security.md).

## Tests

```bash
python -m pytest tests
```

The tests run offline. They cover mock companies end to end (nesting, stuck → fire → replace, HR actions, restarts),
plus the Claude API, Claude login, Ollama, Claude Code, OpenClaw, Hermes, GPU-pool and ComfyUI code paths, using stub
clients, fake binaries and mock HTTP servers.

## Roadmap

- A git worktree per `coder` worker, with the manager merging the work back
- The Claude Agent SDK as an alternative to the Claude Code CLI
- Remote orgs: one Workforce server acting as a department inside another, for nesting across machines
- Per-department budgets in dollars
