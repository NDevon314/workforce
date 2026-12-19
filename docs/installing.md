# Installing and running

Getting Workforce running, then adding the agent programs and models it uses.

- [Install and start](#install-and-start)
- [Stopping Workforce](#stopping-workforce)
- [Installing agents and models from Workforce](#installing-agents-and-models-from-workforce)
- [Finding what's already installed](#finding-whats-already-installed)
- [OpenClaw and Hermes Agent](#openclaw-and-hermes-agent)

## Install and start

### Easiest: the installer and the desktop app

Windows: double-click `scripts\Workforce.bat`. Each time it runs, it fetches updates, installs anything new, and opens the dashboard. The first run also puts a **Workforce** shortcut on your Desktop and in the Start menu, so after that you only need the shortcut.

macOS / Linux:

```bash
./scripts/install.sh
```

```bash
./scripts/run.sh
```

This opens Workforce in its own window, or in your browser if the native window library isn't available. Open **⚙ Setup** to:
- paste your Claude API key, which is stored in `~/.workforce/secrets.env`
- add GPU machines
- check which local agents were found
- edit the config with validation

Your Claude API key is optional. Without one, Workforce uses a signed-in Claude Code, or local models only. See
[Brains and tokens](brains-and-tokens.md).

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

## Stopping Workforce

Click **⏻ Quit** in the dashboard header (on a phone: **More → Quit Workforce**). Everything is saved, every business stops,
and the window closes; next time you start Workforce, agents pick up where they left off. Closing the window with its X
does the same, and Workforce also saves every few seconds, so a crash or power cut loses at most a few seconds of work
(a reply a model was halfway through writing is redone). While Workforce runs, `workspaces/running.json` holds its process
id, port and start time; closing it normally removes the file and a crash leaves it, so a script of yours can tell them apart.

Starting Workforce again while it's open on the same workspaces folder opens the running one in your browser instead of
a second copy.

Quitting also closes Ollama and ComfyUI on this computer, whether or not Workforce started them, just as starting
Workforce starts them. Programs on other machines are left alone, and so are these two while another Workforce is still
open. To keep one running, set `stop_on_quit: false` under `ollama:` or `comfyui:` in `config.yaml`.

While Workforce runs it keeps the computer from going to sleep, so agents keep working overnight; the screen can still
turn off. Set `keep_awake: false` in `config.yaml` to let the computer sleep as usual.

## Installing agents and models from Workforce

Setup → **Agents and models** installs and manages everything without a terminal:

- **Agent programs:** one-click **Install** for Ollama, Claude Code, Codex, OpenClaw and Hermes Agent, using each project's official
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

**Codex** (GPT on your ChatGPT plan) installs with OpenAI's official script, or run `npm install -g @openai/codex` yourself.
If its installer asks **Start Codex now?**, answer no, then click **Sign in with ChatGPT** on its card. Limits, credits and
the Windows sandbox are in [GPT through your ChatGPT account](brains-and-tokens.md#gpt-through-your-chatgpt-account).

## Finding what's already installed

Workforce uses the Ollama and ComfyUI you already have; you don't need to install or configure them again.

- **Ollama** is looked for on its usual port (and `OLLAMA_HOST`) and as a program on disk. If it's installed but not running,
  Workforce starts it when it starts (turn off with `ollama: autostart: false`). `ollama: env:` sets environment variables
  for the Ollama that Workforce starts, and a blank value removes one (not for the macOS app).
- **ComfyUI** is looked for on port 8188 (portable and manual installs), 8000 (ComfyUI Desktop) and 8189, on `COMFYUI_URL`,
  and as ComfyUI Desktop or a ComfyUI folder in your home folder, Desktop, Downloads, Documents and the top of each drive
  (portable, git, Stability Matrix and Pinokio installs). Setup's **Found on this computer** has a **Start ComfyUI** button.
- **ComfyUI starts by itself too.** Whenever Workforce starts and finds ComfyUI running, it saves exactly how it was started
  (`~/.workforce/comfyui_start.json`: same Python, flags, model folders and output folder). If ComfyUI isn't running the next
  time Workforce starts, it starts it that way, in the background (log: `~/.workforce/logs/comfyui.log`). If it has never seen
  ComfyUI running, it uses the first install it found on disk. Turn off with `comfyui: autostart: false`.
- **Models already downloaded are used.** If a tier's Ollama model isn't installed, the closest installed one stands in (same
  family first, then the largest that isn't bigger), and the configured model comes back as soon as it's downloaded. Likewise,
  images use an installed checkpoint when the configured one isn't there. With no checkpoints at all but Krea 2 Turbo
  installed (`krea2_turbo_fp8_scaled`, `qwen3vl_4b_fp8_scaled`, `qwen_image_vae`), images use the built-in
  `krea2_turbo.json` workflow. `config.yaml` is never changed; Setup lists what
  stands in for what.

## OpenClaw and Hermes Agent

Install either one from Setup ([above](#installing-agents-and-models-from-workforce)) or normally. If its binary is on your `PATH`, Workforce detects it and adds its tier (`openclaw` or `hermes`) to the hireable worker tiers.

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
