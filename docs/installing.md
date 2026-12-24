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

State is saved to `<workspace>/.workforce/state.json` (plus `events-recent.jsonl`, a history of dashboard events that is capped in size). A restart resumes where the company left off: interrupted worker tasks are re-queued with handoff notes.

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
  Installed ones show what they take, with a switch and an **Uninstall** button ([below](#installed-models-space-graphics-memory-turning-off-uninstalling)).
- **Add another agent program:** any command-line agent that takes a task and prints an answer becomes a new worker tier.
  Give its command and arguments (`{prompt}`, `{workspace}`, `{model}` are filled in per task), optionally with install and
  setup commands. These are saved in `custom_agents.yaml` next to `config.yaml`.

Installs only ever run the fixed official commands, or commands you typed for your own agents. Install requests from other
websites open in your browser are refused.

**Codex** (GPT on your ChatGPT plan) installs with OpenAI's official script, or run `npm install -g @openai/codex` yourself.
If its installer asks **Start Codex now?**, answer no, then click **Sign in with ChatGPT** on its card. Limits, credits and
the Windows sandbox are in [GPT through your ChatGPT account](brains-and-tokens.md#gpt-through-your-chatgpt-account).

### Installed models: space, graphics memory, turning off, uninstalling

Setup → **Agents and models** → **Installed on this computer** shows for each Ollama model:

- **Space on disk.** Copies that share one download (such as the `-ctx64k` ones Workforce makes for Hermes) say so, and the
  total counts that download once.
- **Graphics memory.** An estimate of what it needs to run, from its size, its shape and the context size it runs with here
  (`num_ctx` of the tier or of `ollama:`, or the one saved in the model). While a model is loaded you see the real figure from
  Ollama instead, except when that is clearly wrong (Ollama sometimes leaves out the model's weights). When Ollama doesn't say
  how much the context takes, you see "at least" and the size without it.
- **Whether it fits this computer's graphics card:** fits, tight, or too big, which means part of it runs in slower system
  memory. Not shown for other machines, or when the card's size or the memory for the context isn't known.

**The On/Off switch:** a model that is off stays on disk, but no staff use it, in any business: tiers move to another installed
model (the page says which), leaders aren't offered it, and its `-ctx64k` copy is off too. It can't be turned off while a tier
would have no local model left, or while Hermes is set up to run on it: first
[choose another model on the Hermes card](#openclaw-and-hermes-agent). After a restart with Ollama closed, a tier whose model
is off starts Ollama, or waits for it, like any other, then uses the other model.

**Uninstall** first says how much space it frees (nothing while a copy still shares the download), what your tiers will use
instead and whether Hermes runs on it. If you had turned the model off, its `-ctx64k` copy stays off, with its
own switch. It's refused while running work uses the model or it's being downloaded. Afterwards Workforce never downloads that
model again by itself; click **Download** to get it back.

Both choices are saved in `models.yaml` next to `config.yaml`, which isn't changed.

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
  an 8 GB card Hermes runs, but slowly. It also saves Ollama in Hermes as a named provider
  (`providers.workforce-ollama`: name, address and a 64K window), unless Hermes already has one for that address.

**Choose Hermes' model.** The Hermes card in Setup lists every chat model installed in this computer's Ollama, including
ones from Hugging Face (`hf.co/...`). Pick one and click **Use this model**: Workforce makes its 64K copy and points Hermes
at it. Under the list you see a warning when the model probably won't fit your graphics card with a 64K window, or only just (an 8B
Llama needs about 13 GB that way, so on a 12 GB card it runs partly from normal memory and is slow), when it can't remember 64K of
text, or when it can't use tools. You can use it anyway. The size is the same estimate as in the
[list of installed models](#installed-models-space-graphics-memory-turning-off-uninstalling); no size warning means it should
fit, or that Ollama or the card doesn't tell enough to say. Models you turned off are marked **turned off** and can't be chosen, and
Workforce's own pick skips them. The choice is kept in Hermes' own settings, so it stays after a restart and after **Set up
again**.

Hermes' own list (`hermes model`, or `/model` in a chat) shows the same models under **Ollama (this computer)**. If Hermes was
set up by an older Workforce, click **Set up again** once to add it. Prefer the Setup page for changing the model: a model
picked inside Hermes has no 64K copy, so Ollama usually gives it a much shorter memory. The Hermes card says so, and **Use this
model** there fixes it. In Hermes' list, the `-ctx64k` names are the copies that have it.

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
