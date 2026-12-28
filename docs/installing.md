# Installing and running

How to start and stop Workforce, and how to add the agent programs and models it uses.

- [Install and start](#install-and-start)
- [Mac](#mac)
- [Stopping Workforce](#stopping-workforce)
- [Installing agents and models from Workforce](#installing-agents-and-models-from-workforce)
- [Finding what's already installed](#finding-whats-already-installed)
- [OpenClaw and Hermes Agent](#openclaw-and-hermes-agent)

## Install and start

### Easiest: the installer and the desktop app

Workforce needs Python 3.11 or newer.

**Windows:** double-click **Start Workforce**. If Python is missing, it offers to install it. The first run takes a few minutes and adds a **Workforce** shortcut to your Desktop and Start menu. After that, use the shortcut.

Each start also fetches updates, if you got Workforce with git. A copy you downloaded as a ZIP doesn't update itself.

**macOS:** see [Mac](#mac) below.

**Linux** (also works on a Mac, from a terminal):

```bash
./scripts/install.sh
./scripts/run.sh
```

Workforce opens in its own window, or in your browser if it can't make one. Open **⚙ Settings** to:

- paste a Claude API key (saved in `~/.workforce/secrets.env`)
- add GPU machines
- install agent programs and models

The API key is optional. Without one, Workforce uses Claude Code if you're signed in to it, otherwise local models only. See [Brains and tokens](brains-and-tokens.md).

## Mac

Double-click **Start Workforce.command** in the Workforce folder. It installs what's needed and opens the dashboard; the first run takes a few minutes. Use the same file every time.

**You need Python 3.11 or newer.** The one that comes with a Mac is too old. If it's missing, the file says so: with [Homebrew](https://brew.sh) it offers to install it, otherwise it opens [python.org](https://www.python.org/downloads/). Run that installer, then double-click the file again.

**If you downloaded a ZIP** (GitHub's **Code → Download ZIP**), macOS blocks the file the first time, because it came from the internet and isn't signed by Apple's rules:

1. Double-click the ZIP to unpack it, then move the folder to where you want to keep it.
2. Double-click **Start Workforce.command**. macOS says it can't open it. Click **Done** (not **Move to Trash**).
3. Open the Apple menu → **System Settings** → **Privacy & Security**, scroll down, and click **Open Anyway**.
4. Click **Open Anyway** (or **Open**) again, and type your Mac password if asked.

After that, double-clicking works. On macOS 14 or older, right-click the file, choose **Open**, then **Open**.

**If it still won't open**, or says you don't have permission to run it: open **Terminal**, type `bash` and a space, drag **Start Workforce.command** into the window, and press Enter.

A ZIP copy doesn't update itself. To get updates, use git: `git clone` the repository (macOS doesn't block a cloned copy).

**On an Intel Mac,** use Claude or ChatGPT: free models run slowly there, so Settings doesn't suggest any. You can still download
one by name.

**While it runs:** keep the Terminal window open, as closing it stops Workforce. If macOS asks whether Terminal may control other apps or open a folder, allow it, so Workforce can open installer windows and close Ollama. With git, each start also fetches updates.

## Stopping Workforce

Click **⏻ Quit** at the top of the dashboard. On a phone: **More → Quit Workforce**. Everything is saved, every business stops, and agents carry on where they left off next time. Workforce also saves every few seconds, so a crash loses very little.

Quitting also closes Ollama and ComfyUI on this computer, even if Workforce didn't start them. Other computers are left alone. To keep one running, turn off its switch in **⚙ Settings**, or set `stop_on_quit: false` under `ollama:` or `comfyui:` in `config.yaml` (a choice made in Settings wins).

While Workforce runs, the computer doesn't go to sleep, so agents can work overnight. The screen can still turn off. Set `keep_awake: false` to allow sleep.

Starting Workforce while it's already open shows the running one in your browser. It doesn't start a second copy.

## Installing agents and models from Workforce

**⚙ Settings → Agents and models** does this without a terminal.

- **Agent programs:** click **Install** for Ollama, Claude Code, Codex, OpenClaw or Hermes Agent. It runs each project's official installer. On a desktop it opens in its own window, so you can answer its questions. No restart is needed afterwards.
- **First-time setup:** use the setup or sign-in button on the card. OpenClaw and Hermes are set up for you (see below).
- **Models:** download Ollama models that your settings use, recommended ones for your graphics card, or any name from `ollama.com/library`.

**Codex** is for GPT on your ChatGPT plan. If its installer asks **Start Codex now?**, answer no, then click **Sign in with ChatGPT** on its card. See [GPT through your ChatGPT account](brains-and-tokens.md#gpt-through-your-chatgpt-account).

### Installed models: space, graphics memory, turning off, uninstalling

The list of installed models shows, for each one:

- the space it takes on disk
- roughly how much graphics memory it needs
- on this computer, whether it fits your card: fits, tight, or too big (too big runs partly in slower normal memory)

**On/Off switch.** A model that is off stays on disk, but no staff use it, in any business. Their jobs move to another installed model, and the page says which. You can't turn off the last local model a role can use, or the one Hermes runs on ([change Hermes' model](#openclaw-and-hermes-agent) first).

**Uninstall** first tells you how much space it frees and what will be used instead. It's refused while the model is in use or downloading. Workforce won't download that model again by itself.

Both choices are saved in `models.yaml`, next to `config.yaml`.

## Finding what's already installed

Workforce uses the Ollama and ComfyUI you already have.

- **Ollama** is found on its usual port, through `OLLAMA_HOST`, or as an installed program. If it isn't running, Workforce starts it. Turn that off with `autostart: false` under `ollama:`.
- **ComfyUI** is found on ports 8188, 8000 and 8189, through `COMFYUI_URL`, or as an install on disk. If it isn't running, Workforce starts it the way it last ran, else from an install it found. Turn that off with `autostart: false` under `comfyui:`. The log is `~/.workforce/logs/comfyui.log` (on Windows it may open in its own window instead).
- **Models you already have are used.** If a configured model isn't downloaded, the closest installed one stands in until it is. Images work the same way with checkpoints. With only Krea 2 Turbo installed, Workforce uses its built-in workflow for it.

`config.yaml` is never changed by this. To set environment variables for the Ollama that Workforce starts, use `env:` under `ollama:` (a blank value removes one).

**If something goes wrong,** Workforce writes its own errors to `~/.workforce/logs/errors.log`. For a bug report, open `/api/problem-report` on the dashboard's address: it gives a short text with no keys, names or folders in it. Read it through before you send it.

## OpenClaw and Hermes Agent

These are free agent programs that work with your local models. Install them from Settings ([above](#installing-agents-and-models-from-workforce)) or yourself. Once Workforce finds one, your team can hire it.

**Workforce sets them up.** If one has no model configured, Workforce points it at your local Ollama, downloading a model if needed. One that is already set up is left alone. Its card in Settings shows progress and has **Set up automatically** or **Set up again**. To turn this off, set `auto_setup_agents: false`.

Setting up OpenClaw accepts its warning that the agent can run commands.

**Hermes' model.** On the Hermes card, pick a model and click **Use this model**. Hermes needs a long memory (64K), so Workforce makes a copy of the model ending in `-ctx64k`. It takes no extra disk space, but much more graphics memory. The card warns you if the model probably won't fit, or can't do the job. On an 8 GB card Hermes runs, but slowly.

Change the model on this page, not inside Hermes. A model picked inside Hermes usually gets a much shorter memory.

### How they're run

```bash
openclaw agent exec --message-file - --cwd <workspace> --model ollama/qwen3.5:9b --local-model-lean --json
```

```bash
hermes -z "<prompt>"
```

If Hermes stalls waiting for you to approve a command, add `--yolo` to `cli_agents.hermes.args`. It then runs commands without asking.

## Other ways to run

### Manual install

```bash
pip install -r requirements.txt
```

To try the demo, with no keys, graphics card or network:

```bash
python -m workforce --mock
```

Then open http://127.0.0.1:8765. For a real run:

```bash
cp config.example.yaml config.yaml
export ANTHROPIC_API_KEY=...
python -m workforce
```

On a Mac or Linux, `python` may be called `python3`, and `pip` `pip3`.

### Start options

You can add these after `python -m workforce`, `scripts\Workforce.bat`, `"./Start Workforce.command"` or `./scripts/run.sh`.

| Flag | Effect |
|---|---|
| `--app` | Open in its own window, or the browser. The scripts add this. |
| `--mock` | Demo mode with scripted replies. |
| `--local` | Use local models instead of Claude and GPT. |
| `--cloud` | Run everything on cloud models, for speed. |
| `--fresh` | Ignore saved state and start a new company. |
| `--config PATH` | Use a different config file. |
| `--workspace DIR` | Use a different company folder. |
| `--remote` | Let your phone and other devices connect (they must sign in). |
| `--host`, `--port` | Change where the dashboard is served. |

Your work is saved in `<workspace>/.workforce/`. Interrupted tasks are picked up again after a restart.

### Making a release

Raise `__version__` in `workforce/__init__.py`, and add a `## version - date` section with plain lines about what people will notice at the top of `CHANGELOG.md`. A test checks that the two match.

### Other command-line agents

Under **Add another agent program** in Settings, you can add any program that takes a task and prints an answer. Give its command and arguments. `{prompt}`, `{workspace}` and `{model}` are filled in for each task. These are saved in `custom_agents.yaml`, next to `config.yaml`.

You can also list them under `cli_agents:` in `config.yaml` (`bin`, `args`, `prompt_via: stdin|arg`, `output: json|text`) and add a tier with `provider: cli_agent`.
