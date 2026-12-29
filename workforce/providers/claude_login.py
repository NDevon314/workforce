"""Claude brains on your Claude subscription, through the Claude Code CLI. No API key needed.

When there is no ANTHROPIC_API_KEY but `claude` is installed and signed in, the paid brain tiers (executive, manager,
senior, junior) run each step as one `claude -p` call:

- The Workforce system prompt replaces Claude Code's own (`--system-prompt-file`), and `--tools ""` with `lean` below
  turns off Claude Code's tools and your own CLAUDE.md, memory, skills, plugins, hooks and MCP servers, so the model
  sees only what Workforce gives it.
- Tool use goes through structured output (`--json-schema`): the model answers with {"text", "tool_calls": [{"name",
  "args"}]}, and Workforce runs those calls itself, exactly as it does for the API. The runtime's loop, step caps,
  repeat detection and budgets are unchanged. (Exposing Workforce tools as an MCP server instead would hand the whole
  loop to Claude Code and bypass all of that.)
- The conversation goes in on stdin as one user message with one text block per Workforce message, so each step's
  prefix is cacheable and the next step can read it from the prompt cache.
- Usage and `total_cost_usd` come from the result event, so token accounting and the daily Claude budget still apply.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid

from .. import infra, ultra
from .base import Provider, ProviderError, Reply, ToolCall

IS_WINDOWS = os.name == "nt"
_status_cache: dict[str, tuple[float, dict]] = {}
_sem: tuple[object, asyncio.Semaphore] | None = None
OK_TTL_S, BAD_TTL_S = 600.0, 60.0


# --------------------------------------------------------------------------- is Claude Code signed in?
def claude_path(cfg: dict) -> str | None:
    """Where the `claude` program is. Its folder is often missing from PATH (the native installer puts it in
    ~/.local/bin and only new windows see the change), so look there too."""
    cc = cfg.get("claude_code", {})
    found = cfg.get("detected_agents", {}).get("claude_code")
    if found and not str(found).startswith("("):
        return found
    path = shutil.which(cc.get("bin", "claude"))
    if not path:
        from ..installer import refresh_path
        refresh_path()
        path = shutil.which(cc.get("bin", "claude"))
    return path


def _key_envs(cfg: dict) -> set[str]:
    return {"ANTHROPIC_API_KEY", cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY")}


def subscription_env(cfg: dict) -> dict:
    """Claude Code prefers an API key over your sign-in; hide the key so it bills the subscription."""
    env = dict(os.environ)
    for k in _key_envs(cfg):
        env.pop(k, None)
    return env


# Claude Code loads its owner's own setup into every session: the personal CLAUDE.md, auto memory, skills, plugins, MCP
# servers (the claude.ai connectors too) and hooks. Staff get Workforce's instructions only. All of it is from
# `claude --help` and the environment variables page of Claude Code's docs. The sign-in isn't touched: same Claude
# folder, same credentials (so never --bare, which doesn't read the sign-in, and never another CLAUDE_CONFIG_DIR).
LEAN_FLAGS = ["--safe-mode",                 # no CLAUDE.md, skills, plugins, hooks, MCP servers, custom commands or agents
              "--strict-mcp-config",         # only MCP servers named on the command line: none
              "--disable-slash-commands"]    # no skills or commands, the ones that come with Claude Code included
LEAN_ENV = {"ENABLE_CLAUDEAI_MCP_SERVERS": "false",       # don't fetch the claude.ai account's connectors
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",       # don't load or write the owner's memory for this folder
            "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}        # no CLAUDE.md of any kind


# Claude Code asks Claude to remember what it read for an hour, which costs twice the normal input price to write. A worker's
# steps follow each other within seconds, so five minutes (1.25 times) does the same for them. Leaders' turns are further apart.
SHORT_MEMORY = {"FORCE_PROMPT_CACHING_5M": "1"}


def lean(cmd: list[str], env: dict) -> tuple[list[str], dict]:
    """A `claude` command and its environment with your own Claude Code setup switched off, for a staff run. The one
    place to change what staff runs leave out (brain steps here, Claude Code workers in runtime.py)."""
    return [*cmd, *(f for f in LEAN_FLAGS if f not in cmd)], {**env, **LEAN_ENV}


def status_for(path: str, env: dict | None = None) -> dict:
    """`claude auth status --json`: {"loggedIn": bool, "subscriptionType": ...}. {} when it can't tell."""
    try:
        out = subprocess.run([path, "auth", "status", "--json"], capture_output=True, text=True, timeout=20,
                             env=env, stdin=subprocess.DEVNULL)
        data = json.loads(out.stdout or "{}")
        return data if isinstance(data, dict) else {}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}


def login_status(cfg: dict, fresh: bool = False) -> dict:
    """Is Claude Code installed and signed in? Cached: 10 minutes when signed in, 1 minute when not."""
    if not cfg.get("claude_code", {}).get("brains_use_login", True):
        return {"loggedIn": False, "reason": "claude_code.brains_use_login is off"}
    path = claude_path(cfg)
    if not path:
        return {"loggedIn": False, "reason": "Claude Code is not installed"}
    hit = _status_cache.get(path)
    if hit and not fresh and time.monotonic() - hit[0] < (OK_TTL_S if hit[1].get("loggedIn") else BAD_TTL_S):
        return hit[1]
    st = status_for(path, subscription_env(cfg))
    st = {"loggedIn": bool(st.get("loggedIn")), "plan": st.get("subscriptionType") or st.get("planTier") or "",
          "authMethod": st.get("authMethod", ""), "path": path}
    if not st["loggedIn"]:
        st["reason"] = "Claude Code is not signed in (run `claude`, then /login)"
    _status_cache[path] = (time.monotonic(), st)
    return st


def login_ready(cfg: dict) -> bool:
    return bool(login_status(cfg).get("loggedIn"))


def route(cfg: dict) -> str | None:
    """How the Claude API tiers reach Claude right now: "api" (key), "login" (Claude Code subscription) or None."""
    from .anthropic import has_key
    if has_key() or any(os.environ.get(k) for k in _key_envs(cfg)):
        return "api"
    return "login" if login_ready(cfg) else None


# --------------------------------------------------------------------------- the provider
PROTOCOL = """

## How you act here (tool protocol)
You are running inside Workforce. The ONLY tool you can call is StructuredOutput. Never call a Workforce tool
directly: it does not exist as a callable tool and the call fails. Instead, put every Workforce tool you want to use
inside StructuredOutput, which takes:
- "text": a short note on your thinking or your message (can be empty).
- "tool_calls": the Workforce tools to run now, in order, each {"name": <tool name>, "args": {...}}, with args matching
  that tool's input schema below. Workforce runs them and shows you the results on your next step.
Leave "tool_calls" empty only when you have nothing left to do; when an end_turn or finish tool exists, call it instead.

## Workforce tools (args follow each input_schema)
"""


def reply_schema(tool_names: list[str]) -> dict:
    call = {"type": "object", "properties": {"name": {"type": "string", "enum": tool_names}, "args": {"type": "object"}},
            "required": ["name", "args"], "additionalProperties": False}
    return {"type": "object", "properties": {"text": {"type": "string"}, "tool_calls": {"type": "array", "items": call}},
            "required": ["text", "tool_calls"], "additionalProperties": False}


_steady_ok = True        # off for good once Claude refuses a cache mark: Claude Code adds its own, and the two must agree


def to_blocks(messages: list[dict], mark: bool = False) -> list[dict]:
    """Neutral messages -> text blocks of one user message (one block per message, so prefixes cache). mark: the steady
    start of a briefing gets a block and a cache mark of its own."""
    blocks = []
    for m in messages:
        if m["role"] == "user":
            text = "[Message]\n" + (m.get("content") or "(empty)")
        elif m["role"] == "assistant":
            text = "[Your earlier reply]\n" + (m.get("text") or "(no text)")
            if m.get("tool_calls"):
                text += "\nTool calls you made:\n" + "\n".join(
                    f"- {c['name']} {json.dumps(c.get('args') or {}, ensure_ascii=False, default=str)}" for c in m["tool_calls"])
        elif m["role"] == "tool":
            text = "[Tool results]\n" + "\n\n".join(
                f"### {r.get('name', '?')}{' (ERROR)' if r.get('is_error') else ''}\n{r.get('content') or '(empty)'}"
                for r in m.get("results", []))
        else:
            continue
        cut = len(text) - len(m["content"]) + m["steady"] if mark and m.get("steady") else 0
        if cut:       # Claude keeps this part for the next turn too, which starts with the same words
            blocks.append({"type": "text", "text": text[:cut], "cache_control": {"type": "ephemeral", "ttl": "1h"}})
        blocks.append({"type": "text", "text": text[cut:]})
    return blocks or [{"type": "text", "text": "(empty)"}]


def _get_sem(n: int) -> asyncio.Semaphore:
    """Caps simultaneous `claude` processes (one semaphore per event loop)."""
    global _sem
    loop = asyncio.get_running_loop()
    if _sem is None or _sem[0] is not loop:
        _sem = (loop, asyncio.Semaphore(max(1, n)))
    return _sem[1]


def kill_tree(proc) -> None:
    """Kill a `claude` process and its children (on Windows the .cmd shim starts node under cmd.exe)."""
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
        else:
            import signal
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.kill()
    except (OSError, ProcessLookupError):
        pass


def _failed(text: str, plan: dict | None) -> ProviderError:
    """The error for a failed call, marked when the cause is the plan's limit (GPT can cover for that: gpt_backup.py)."""
    e = ProviderError(text)
    rejected = (plan or {}).get("status") == "rejected"
    if rejected or infra.plan_limit(text):
        e.limit, e.resets_at = "claude", float((rejected and plan.get("resetsAt")) or infra.reset_time(text))
        window = str(plan.get("rateLimitType") or "") if rejected else ""     # "seven_day_opus": that model's own limit
        if "overage_included" in window:      # Claude Code's name for Fable's own weekly allowance
            window = "fable"
        e.limit_model = infra.limit_model(text) or next((m for m in ("fable", "opus", "sonnet", "haiku") if m in window), "")
    return e


class ClaudeLoginProvider(Provider):
    name = "claude_login"
    how_to_call = ('Answer with StructuredOutput and put the call in its "tool_calls" list: '
                   '{"name": "finish", "args": {"result": "what you did"}}. Words alone do nothing.')

    def __init__(self, tier_cfg: dict, cfg: dict, runtime=None):
        super().__init__(tier_cfg)
        self.cfg = cfg
        self.rt = runtime
        self.cc = cfg.get("claude_code", {})

    def _cmd(self, path: str, prompt_file: str, tools: list[dict]) -> list[str]:
        cmd = [path, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
               "--no-session-persistence", "--tools", "", *LEAN_FLAGS, "--system-prompt-file", prompt_file,
               "--max-turns", str(int(self.cc.get("brain_max_turns", 6)))]
        if tools:
            cmd += ["--json-schema", json.dumps(reply_schema([t["name"] for t in tools]), separators=(",", ":"))]
        if self.model:
            cmd += ["--model", str(self.model)]
            fb = str(self.cc.get("brain_fallback_model") or "")
            if fb and "fable" in str(self.model) and "opus" not in fb:
                fb = "opus," + fb           # one step down, not two
            if fb and fb not in str(self.model):
                cmd += ["--fallback-model", fb]
        return cmd

    def _beat(self, text: str) -> None:
        if self.rt:
            self.rt.agent.activity = text
            self.rt.touch()

    async def chat(self, system: str, messages: list[dict], tools: list[dict]) -> Reply:
        path = claude_path(self.cfg)
        if not path:
            raise ProviderError("Claude Code is not installed, and there is no Claude API key.")
        global _steady_ok
        mark = _steady_ok and any(m.get("steady") for m in messages)
        full_system = system
        if tools:
            full_system += PROTOCOL + json.dumps(tools, ensure_ascii=False, indent=None)
        fd, prompt_file = tempfile.mkstemp(prefix="workforce-brain-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(full_system)
            stdin = json.dumps({"type": "user", "message": {"role": "user", "content": to_blocks(messages, mark)}},
                               ensure_ascii=False) + "\n"
            cwd = str(getattr(getattr(self.rt, "org", None), "root", "") or tempfile.gettempdir())
            most = int(self.cc.get("brain_max_concurrent", 3))
            async with ultra.slot(_get_sem(most), most, self.rt):
                out, err, rc = await self._run(self._cmd(path, prompt_file, tools), stdin, cwd)
        finally:
            try:
                os.unlink(prompt_file)
            except OSError:
                pass
        try:
            return self._parse(out, err, rc, tools)
        except ProviderError as e:
            if not (mark and re.search(r"cache_control|\bttl\b", str(e))):
                raise
            _steady_ok = False
        return await self.chat(system, messages, tools)

    async def _run(self, cmd: list[str], stdin: str, cwd: str) -> tuple[str, str, int]:
        cmd, env = lean(cmd, subscription_env(self.cfg))
        if getattr(getattr(self.rt, "agent", None), "kind", "") == "worker":
            env.update(SHORT_MEMORY)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=env, limit=2 ** 24,
                start_new_session=not IS_WINDOWS)
        except OSError as e:
            raise ProviderError(f"Could not start Claude Code ({cmd[0]}): {e}") from e
        if self.rt:
            self.rt.attach_process(proc)
        job = asyncio.ensure_future(proc.communicate(stdin.encode("utf-8")))
        t0 = time.monotonic()
        timeout = float(self.cc.get("brain_timeout_s", 600))
        try:
            while True:
                done, _ = await asyncio.wait({job}, timeout=15)
                if done:
                    out, err = job.result()
                    break
                waited = time.monotonic() - t0
                if waited > timeout:
                    if self.rt:
                        self.rt.kill_process()
                    else:
                        proc.kill()
                    raise ProviderError(f"Claude Code took over {int(timeout)} s on one step; stopped it.")
                self._beat(f"Thinking, {int(waited)} seconds so far (Claude)")
        finally:
            if proc.returncode is None:   # cancelled (a stopped task, a cancelled eval) or timed out: don't orphan it
                kill_tree(proc)
            if not job.done():
                job.cancel()
            if self.rt and self.rt._proc is proc:
                self.rt.attach_process(None)
        return out.decode("utf-8", errors="replace"), err.decode("utf-8", errors="replace"), proc.returncode or 0

    def _parse(self, out: str, err: str, rc: int, tools: list[dict]) -> Reply:
        result, plan = None, None
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "result":
                result = ev
            elif ev.get("type") == "rate_limit_event" and isinstance(ev.get("rate_limit_info"), dict):
                plan = ev["rate_limit_info"]
        if result is None:
            if plan and self.rt:   # e.g. the plan's limit is reached: still worth showing
                self.rt.org.note_plan(plan)
            raise _failed(f"Claude Code exited with code {rc} without a result. {err.strip()[-600:]}", plan)
        reply = Reply(subscription=True, plan=plan)
        u = result.get("usage") or {}
        reply.tokens_in = int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) + \
            int(u.get("cache_creation_input_tokens") or 0)
        reply.cached_input_tokens = int(u.get("cache_read_input_tokens") or 0)
        reply.tokens_out = int(u.get("output_tokens") or 0)
        reply.cost_usd = float(result.get("total_cost_usd") or 0.0)
        if result.get("is_error") or result.get("subtype") not in (None, "success"):
            if plan and self.rt:
                self.rt.org.note_plan(plan)
            why = result.get("result") or result.get("subtype") or "error"
            raise _failed(f"Claude Code (subscription) failed: {str(why)[:600]}", plan)
        data = result.get("structured_output")
        if data is None and tools:
            try:
                data = json.loads(result.get("result") or "")
            except (TypeError, ValueError):
                data = None
        if isinstance(data, dict) and ("text" in data or "tool_calls" in data):   # else: JSON of its own, read as text
            reply.text = str(data.get("text") or "").strip()
            names = {t["name"] for t in tools}
            for c in data.get("tool_calls") or []:
                if isinstance(c, dict) and c.get("name") in names:
                    args = c.get("args") if isinstance(c.get("args"), dict) else {}
                    reply.tool_calls.append(ToolCall(f"cl_{uuid.uuid4().hex[:10]}", c["name"], args))
        else:
            reply.text = str(result.get("result") or "").strip()
            if tools and reply.text:
                from .ollama import parse_text_tool_calls
                reply.tool_calls = parse_text_tool_calls(reply.text, {t["name"] for t in tools})
        return reply
