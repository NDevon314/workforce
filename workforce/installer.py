"""Install agents and download models from inside Workforce.

- Agent programs (Ollama, Claude Code, Codex, OpenClaw, Hermes Agent, plus agents you add) install with their
  official one-line installers. On a desktop the installer opens in its own terminal window, so you can
  see it and answer any questions it asks; elsewhere it runs in the background with its output logged.
- Ollama models download through Ollama's own API, with progress.
- Any other command-line agent can be added from the Settings page; it's saved in custom_agents.yaml.

Only the fixed catalog commands, or commands you typed for your own agents, are ever run.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import yaml

from . import net
from .secrets import redact, scrubbed_env

IS_WINDOWS = os.name == "nt"
OS_KEY = "windows" if IS_WINDOWS else "unix"

# Official installers, as each project's README gives them.
CATALOG: dict[str, dict] = {
    "ollama": {
        "name": "Ollama", "bin": "ollama", "tier": None,
        "what": "Runs free AI models on this computer. Needed for the free local tiers (local, local_lead).",
        "windows": "irm https://ollama.com/install.ps1 | iex",
        "unix": "curl -fsSL https://ollama.com/install.sh | sh",
        "setup": None, "setup_note": "After installing, download a model below.",
        "docs": "https://ollama.com",
    },
    "claude_code": {
        "name": "Claude Code", "bin": "claude", "tier": "coder",
        "what": "Anthropic's coding agent. Engineer workers use it, billed to your Claude subscription.",
        "windows": "irm https://claude.ai/install.ps1 | iex",
        "unix": "curl -fsSL https://claude.ai/install.sh | bash",
        "setup": "claude", "setup_note": "Sign in with your Claude account, then type /exit.",
        "docs": "https://code.claude.com/docs/en/setup",
    },
    "codex": {
        "name": "Codex", "bin": "codex", "tier": "gpt_coder",
        "what": "OpenAI's coding agent. GPT staff use it, on your ChatGPT plan (not an API key).",
        "windows": "irm https://chatgpt.com/codex/install.ps1 | iex",
        "unix": "curl -fsSL https://chatgpt.com/codex/install.sh | sh",
        "setup": "codex login", "setup_note": "Sign in to ChatGPT yourself in the browser page it opens.",
        "docs": "https://learn.chatgpt.com/docs/codex/cli",
    },
    "openclaw": {
        "name": "OpenClaw", "bin": "openclaw", "tier": "openclaw",
        "what": "Free autonomous agent for multi-step coding and ops work, running on a local Ollama model.",
        "windows": "iwr -useb https://openclaw.ai/install.ps1 | iex",
        "unix": "curl -fsSL https://openclaw.ai/install.sh | bash",
        "setup": "openclaw onboard", "setup_note": "Workforce sets it up on your local Ollama by itself; the wizard is only needed to change that.",
        "docs": "https://docs.openclaw.ai/start/getting-started",
    },
    "hermes": {
        "name": "Hermes Agent", "bin": "hermes", "tier": "hermes",
        "what": "Free autonomous agent from Nous Research for research, writing and multi-step tasks.",
        "windows": "iex (irm https://hermes-agent.nousresearch.com/install.ps1)",
        "unix": "curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash",
        "setup": "hermes setup; hermes model", "setup_note": "Workforce sets it up on your local Ollama by itself; the wizard is only needed to change that.",
        "docs": "https://github.com/NousResearch/hermes-agent",
    },
}

# Local models worth having, best first, "gb" is the download. The order is from Workforce's own test on a 16 GB card
# (Dec 2026): read files, follow a rule in a note, write a result, check it and finish. gemma4:12b got all three tries
# right, as did qwen3.5:9b. The Settings page shows only the ones that fit your card.
RECOMMENDED_MODELS = [
    {"model": "gemma4:12b", "gb": 7.7, "good_for": "Got every try right in Workforce's test of multi-step work, and it's quick"},
    {"model": "qwen3.5:9b", "gb": 6.6, "good_for": "Got every try right in Workforce's test, and takes less memory"},
    {"model": "qwen3.5:4b", "gb": 3.3, "good_for": "For smaller cards. Workforce hasn't tested this size"},
]
# Ones that did badly in the same test, and what they did wrong.
WEAK_MODELS = {
    "qwen2.5-coder:14b": "In Workforce's test it made up what a file said instead of reading it, every time.",
    "mimo-v2.6:9b": "In Workforce's test it finished multi-step work with a wrong result, every time.",
}

MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")
AGENT_NAME = re.compile(r"^[a-z][a-z0-9_-]{1,30}$")


# --------------------------------------------------------------------------- jobs
@dataclass
class Job:
    id: str
    kind: str            # agent | setup | model
    target: str          # catalog key or model name
    title: str
    status: str = "running"   # running | window | done | failed
    progress: float | None = None
    log: list[str] = field(default_factory=list)
    started: float = field(default_factory=time.time)
    finished: float | None = None
    host: str | None = None

    def note(self, line: str) -> None:
        line = redact(line.rstrip())
        if line:
            self.log.append(line[:500])
            del self.log[:-200]

    def end(self, ok: bool, line: str = "") -> None:
        if line:
            self.note(line)
        self.status = "done" if ok else "failed"
        self.finished = time.time()
        if ok and self.progress is not None:
            self.progress = 100.0

    def to_dict(self) -> dict:
        return {"id": self.id, "kind": self.kind, "target": self.target, "title": self.title, "status": self.status,
                "progress": self.progress, "log": self.log[-40:], "started": self.started, "finished": self.finished,
                "host": self.host}


class Jobs:
    def __init__(self, refuse=None) -> None:
        self.refuse = refuse or (lambda model: "")   # why Workforce mustn't download this model by itself, or ""
        self.items: dict[str, Job] = {}
        self._n = 0
        self._tasks: set[asyncio.Task] = set()

    def new(self, kind: str, target: str, title: str, host: str | None = None, asked: bool = False) -> Job:
        """asked: the boss clicked Download. Any other model download ends at once, failed, if it's refused."""
        self._n += 1
        job = Job(f"job{self._n}", kind, target, title, host=host)
        self.items[job.id] = job
        for old in sorted(self.items.values(), key=lambda j: j.started)[:-30]:
            if old.status != "running":
                self.items.pop(old.id, None)
        if kind == "model" and not asked and (why := self.refuse(target)):
            job.end(False, why)
        return job

    def spawn(self, coro) -> None:
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    def running(self, kind: str, target: str) -> Job | None:
        return next((j for j in self.items.values() if j.kind == kind and j.target == target
                     and j.status in ("running", "window")), None)

    def list(self) -> list[dict]:
        return [j.to_dict() for j in sorted(self.items.values(), key=lambda j: j.started, reverse=True)]


# --------------------------------------------------------------------------- PATH and detection
def refresh_path() -> None:
    """Installers change PATH for new windows only; pick up their folders so this process can find the programs."""
    home = Path.home()
    extra: list[str] = []
    if IS_WINDOWS:
        try:
            import winreg
            for root, sub in ((winreg.HKEY_CURRENT_USER, "Environment"),
                              (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment")):
                try:
                    with winreg.OpenKey(root, sub) as k:
                        val, _ = winreg.QueryValueEx(k, "Path")
                        extra += os.path.expandvars(val).split(os.pathsep)
                except OSError:
                    pass
        except ImportError:
            pass
        la, ad = os.environ.get("LOCALAPPDATA", ""), os.environ.get("APPDATA", "")
        extra += [str(home / ".local" / "bin"), os.path.join(ad, "npm"), os.path.join(la, "Programs", "Ollama"),
                  os.path.join(la, "hermes", "bin"), os.path.join(la, "Programs", "OpenAI", "Codex", "bin")]
    else:
        extra += [str(home / ".local" / "bin"), str(home / ".npm-global" / "bin"), str(home / ".hermes" / "bin"),
                  "/usr/local/bin", "/opt/homebrew/bin",
                  str(home / ".claude" / "local")]
    cur = os.environ.get("PATH", "").split(os.pathsep)
    add = [p for p in dict.fromkeys(extra) if p and p not in cur and os.path.isdir(p)]
    if add:
        os.environ["PATH"] = os.pathsep.join(cur + add)


def catalog(cfg: dict) -> dict[str, dict]:
    """Built-in installers plus agents you added that came with an install command."""
    out = {k: dict(v) for k, v in CATALOG.items()}
    for name, spec in (cfg.get("custom_agents") or {}).items():
        out[name] = {"name": spec.get("label") or name, "bin": spec.get("bin", name), "tier": name, "custom": True,
                     "what": spec.get("use_for", "An agent you added."), "windows": spec.get("install_windows") or None,
                     "unix": spec.get("install_unix") or None, "setup": spec.get("setup") or None,
                     "setup_note": "", "docs": spec.get("docs", "")}
    return out


def installed_path(cfg: dict, key: str) -> str | None:
    if cfg.get("mock_mode"):
        return f"(demo) {catalog(cfg).get(key, {}).get('bin', key)}"
    if key == "claude_code":
        return cfg.get("detected_agents", {}).get("claude_code") or shutil.which(cfg["claude_code"].get("bin", "claude"))
    if key == "codex":
        from .providers.codex_login import codex_path, find_codex
        return codex_path(cfg) or find_codex(cfg)
    item = catalog(cfg).get(key)
    return shutil.which(item["bin"]) if item else None


# --------------------------------------------------------------------------- running installers
def open_terminal(command: str, title: str) -> bool:
    """Run a command in a new, visible terminal window. False when there's no desktop to open one on."""
    env = scrubbed_env()
    try:
        if IS_WINDOWS:
            # The command gets a PowerShell of its own inside the window. A window that stays open loads PSReadLine, whose
            # old copy of a Windows class breaks Codex's installer; and an installer's `exit` would close the window.
            inner = base64.b64encode(command.encode("utf-16-le")).decode()
            ps = (f"$host.UI.RawUI.WindowTitle = '{title}'; Write-Host 'Workforce: {title}'; Write-Host ''; "
                  f"powershell -NoProfile -ExecutionPolicy Bypass -OutputFormat Text -EncodedCommand {inner}; $ok = $?; Write-Host ''; "
                  "if ($ok) { Write-Host 'Finished. You can close this window and go back to Workforce.' } "
                  "else { Write-Host 'That did not work. The reason is above.' -ForegroundColor Yellow }")
            subprocess.Popen(["powershell", "-NoProfile", "-NoExit", "-ExecutionPolicy", "Bypass", "-Command", ps],
                             creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0), env=env)
            return True
        sh = f"echo 'Workforce: {title}'; echo; {command}; echo"
        if sys.platform == "darwin":
            # Terminal types this into your own shell, usually zsh, where `read -p` is an error. Its window stays anyway.
            done = sh + "; echo 'Finished. You can close this window and go back to Workforce.'"
            script = done.replace("\\", "\\\\").replace('"', '\\"')
            subprocess.Popen(["osascript", "-e", f'tell application "Terminal" to do script "{script}"',
                              "-e", 'tell application "Terminal" to activate'], env=env)
            return True
        sh += "; read -p 'Finished. Press Enter to close this window.' _"
        if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            for term, pre in (("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]), ("konsole", ["-e"]),
                              ("xfce4-terminal", ["-x"]), ("xterm", ["-e"])):
                if shutil.which(term):
                    subprocess.Popen([term, *pre, "bash", "-lc", sh], env=env)
                    return True
    except OSError:
        return False
    return False


async def run_background(job: Job, command: str) -> None:
    """Run an installer with no window (servers, or when asked), streaming its output into the job log."""
    argv = (["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command] if IS_WINDOWS
            else ["bash", "-lc", command])
    try:
        proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT, env=scrubbed_env())
    except OSError as e:
        job.end(False, f"Couldn't start the installer: {e}")
        return
    assert proc.stdout is not None
    async for raw in proc.stdout:
        job.note(raw.decode(errors="replace"))
    code = await proc.wait()
    job.end(code == 0, "Finished." if code == 0 else f"The installer stopped with exit code {code}.")


async def simulate(job: Job, seconds: float = 2.0) -> None:
    """Demo mode: pretend to install so the page can be tried without changing the computer."""
    job.progress = 0.0
    for i in range(1, 5):
        await asyncio.sleep(seconds / 4)
        job.progress = i * 25.0
        job.note(f"(demo) step {i} of 4")
    job.end(True, "(demo) Nothing was actually installed.")


# --------------------------------------------------------------------------- models
async def pull_model(job: Job, url: str, model: str) -> None:
    """Download a model through Ollama's API, tracking progress from its streamed status lines."""
    job.progress = 0.0
    last = ""
    try:
        async with net.client(timeout=httpx.Timeout(None, connect=5)) as c:
            async with c.stream("POST", f"{url.rstrip('/')}/api/pull",
                                json={"model": model, "name": model, "stream": True}) as r:
                if r.status_code >= 400:
                    body = (await r.aread()).decode(errors="replace")
                    job.end(False, f"Ollama refused: {body[:300]}")
                    return
                async for line in r.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if d.get("error"):
                        job.end(False, f"Ollama: {d['error']}")
                        return
                    status = str(d.get("status", ""))
                    if d.get("total") and d.get("completed") is not None:
                        job.progress = round(100.0 * d["completed"] / d["total"], 1)
                    if status and status != last:
                        job.note(status)
                        last = status
    except httpx.HTTPError as e:
        job.end(False, f"Couldn't reach Ollama at {url}: {type(e).__name__}. Is Ollama running?")
        return
    job.end(last == "success", "Downloaded." if last == "success" else "The download didn't finish.")


def tier_models(cfg: dict) -> list[dict]:
    """Ollama models your tiers are set to use."""
    seen: dict[str, dict] = {}
    strip = lambda m: m.split("/", 1)[1] if m.startswith("ollama/") else m   # noqa: E731 - OpenClaw's ollama/<model>
    for name, tc in cfg["tiers"].items():
        prov = tc.get("real_provider", tc.get("provider"))
        model = str(tc.get("wanted_model") or tc.get("model") or "")   # what's configured, even while a stand-in runs
        if prov == "cli_agent" and model.startswith("ollama/"):
            model = strip(model)                                        # e.g. OpenClaw's ollama/qwen3.5:9b
        elif prov != "ollama":
            continue
        if model:
            row = seen.setdefault(model, {"model": model, "tiers": [], "using": {}})
            row["tiers"].append(name)
            if tc.get("wanted_model"):                                  # a downloaded model stands in for it
                row["using"][name] = strip(str(tc.get("model") or ""))
    return list(seen.values())


def tiers_using(cfg: dict) -> dict[str, list[str]]:
    """Which tiers each Ollama model is actually running (stand-ins included)."""
    out: dict[str, list[str]] = {}
    for name, tc in cfg["tiers"].items():
        prov = tc.get("real_provider", tc.get("provider"))
        m = str(tc.get("model") or "")
        if prov == "cli_agent" and m.startswith("ollama/"):
            m = m.split("/", 1)[1]
        elif prov != "ollama":
            continue
        if m:
            out.setdefault(m, []).append(name)
    return out


# --------------------------------------------------------------------------- agents you add
def custom_agents_path(cfg: dict) -> Path:
    from .config import ROOT
    p = cfg.get("config_path")
    return (Path(p).parent if p else ROOT) / "custom_agents.yaml"


def read_custom_agents(path: Path) -> dict:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


def write_custom_agents(path: Path, agents: dict) -> None:
    header = "# Agents added from Workforce's Settings page. Edit there, or carefully here.\n"
    path.write_text(header + yaml.safe_dump(agents, sort_keys=True, allow_unicode=True), encoding="utf-8")


def normalize_agent(name: str, body: dict, builtin: set[str]) -> dict:
    """Check and tidy a new agent definition; raises ValueError with a plain message."""
    import shlex
    if not AGENT_NAME.match(name or ""):
        raise ValueError("Name must be 2-31 characters: lowercase letters, digits, - or _, starting with a letter.")
    if name in builtin:
        raise ValueError(f"'{name}' is already a built-in tier or agent. Choose another name.")
    binary = (body.get("bin") or "").strip()
    # A full path to a program may contain spaces (C:\Users\First Last\...); a bare name may not.
    if not binary or (any(c.isspace() for c in binary) and not Path(binary).is_file()):
        raise ValueError("Command must be the program's name, such as aider (no spaces; put options under Arguments).")
    args = body.get("args")
    if isinstance(args, str):
        args = shlex.split(args, posix=not IS_WINDOWS) if args.strip() else []
    args = [str(a) for a in (args or [])]
    prompt_via = body.get("prompt_via", "arg")
    if prompt_via not in ("arg", "stdin"):
        raise ValueError("prompt_via must be arg or stdin.")
    if prompt_via == "arg" and not any("{prompt}" in a for a in args):
        raise ValueError("Arguments must include {prompt} where the task goes, or choose 'sent on standard input'.")
    output = body.get("output", "text")
    if output not in ("text", "json"):
        raise ValueError("output must be text or json.")
    model_args = body.get("model_args") or []
    if isinstance(model_args, str):
        model_args = shlex.split(model_args, posix=not IS_WINDOWS) if model_args.strip() else []
    spec = {"bin": binary, "args": args, "prompt_via": prompt_via, "output": output,
            "model": str(body.get("model") or ""), "model_args": [str(a) for a in model_args],
            "label": str(body.get("label") or name)[:60], "use_for": str(body.get("use_for") or "")[:300]}
    for k in ("install_windows", "install_unix", "setup", "docs"):
        if body.get(k):
            spec[k] = str(body[k]).strip()[:500]
    return spec


def merge_custom_agents(cfg: dict, agents: dict) -> None:
    """Add agents you defined to the config as CLI agents with a worker tier of their own."""
    cfg["custom_agents"] = agents
    for name, spec in agents.items():
        cfg.setdefault("cli_agents", {})[name] = {
            "bin": spec["bin"], "args": spec.get("args", []), "model_args": spec.get("model_args", []),
            "prompt_via": spec.get("prompt_via", "arg"), "output": spec.get("output", "text"), "auto_enable": True}
        tier = {"provider": "cli_agent", "agent": name, "model": spec.get("model", ""),
                "label": spec.get("label") or name, "use_for": spec.get("use_for") or "An agent you added.",
                "stuck_after_s": 900, "cloud_upgrade": ["senior"]}
        if cfg.get("mock_mode"):
            tier["real_provider"], tier["provider"] = "cli_agent", "mock"
        cfg["tiers"][name] = tier


def remove_custom_agent(cfg: dict, name: str) -> None:
    cfg.get("custom_agents", {}).pop(name, None)
    cfg.get("cli_agents", {}).pop(name, None)
    cfg["tiers"].pop(name, None)
    cfg.get("detected_agents", {}).pop(name, None)
    wt = cfg["hiring"]["worker_tiers"]
    if name in wt:
        wt.remove(name)
