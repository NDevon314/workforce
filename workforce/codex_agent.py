"""GPT engineers: one task handed whole to OpenAI's Codex program, on your ChatGPT sign-in. The GPT counterpart of the
Claude Code worker in runtime.py.

It always runs in Codex's own sandbox (it can change files in the workspace only), never without one, and can't ask
anything mid-run. Codex reads files through its shell, so while shell commands are off or need your yes, Codex isn't
used at all: the task runs in Workforce's own tool loop on a GPT brain, where each command can ask."""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime
from typing import TYPE_CHECKING

from . import prompts
from .models import ACTING
from .providers import codex_login
from .secrets import scrubbed_env
from .tools import approval as gates

if TYPE_CHECKING:
    from .models import Task
    from .runtime import WorkerRuntime

BRAIN_TIER = "gpt_senior"      # runs the task when Codex may not use a shell

_LIMIT = re.compile(r"you.{1,3}ve hit your usage limit", re.I)     # its apostrophe is a curly one
_RESET = re.compile(r"try again at (?:([A-Z][a-z]{2}) (\d{1,2})[a-z]{2}, (\d{4}) )?(\d{1,2}:\d{2} [AP]M)")
_NO_MODEL = re.compile(r"\bmodel\b[^\n]{0,160}(?:not supported|unsupported|does(?:n.t| not) exist|not found"
                       r"|not (?:currently )?available|not have access|requires a newer version)", re.I)
_SIGNED_OUT = re.compile(r"refresh token|\b401\b|unauthorized|not (?:signed|logged) in|(?:sign|log) ?in again", re.I)
_SANDBOX = re.compile(r"windows[ -]sandbox|\bmxc\b", re.I)
# Extra arguments that could loosen the sandbox or the approvals: refused, wherever they come from.
_UNSAFE = re.compile(r"danger|yolo|sandbox_mode|approv|trust|permission|^-s|^--sandbox", re.I)

_turn: tuple[object, asyncio.Lock] | None = None


def _lock() -> asyncio.Lock:
    """One GPT engineer at a time (one lock per event loop)."""
    global _turn
    loop = asyncio.get_running_loop()
    if _turn is None or _turn[0] is not loop:
        _turn = (loop, asyncio.Lock())
    return _turn[1]


def may_use_shell(cfg: dict) -> bool:
    return bool(cfg.get("tools", {}).get("allow_shell", True)) and not gates.shell_gated(cfg)


def resets_at(text: str) -> float:
    """When the limit message says to try again (unix seconds), or 0 when it doesn't say."""
    m = _RESET.search(text)
    if not m:
        return 0.0
    month, day, year, clock = m.groups()
    date = f"{month} {day} {year}" if month else datetime.now().strftime("%b %d %Y")
    try:     # it's rounded down to the minute, so wait one more
        return max(datetime.strptime(f"{date} {clock}", "%b %d %Y %I:%M %p").timestamp(), time.time()) + 60
    except (ValueError, OSError, OverflowError):
        return 0.0


def command(cfg: dict, tier: dict, path: str, root: str, model: str) -> list[str]:
    cx = cfg.get("codex", {})
    cmd = [path, "exec", *[str(x) for x in cx.get("extra_args") or []],
           "--json", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
           "--sandbox", "workspace-write", "-C", root]
    if model:
        cmd += ["--model", model]
    # No quotes in the values: they don't survive a .cmd launcher on Windows, and Codex takes a bare word as text.
    settings = ["approval_policy=never", "project_doc_max_bytes=0",
                "features.hooks=false", "features.apps=false", "features.plugins=false"]
    if tier.get("effort"):
        settings.append(f"model_reasoning_effort={tier['effort']}")
    if cx.get("windows_sandbox"):
        settings += [f"windows.sandbox={cx['windows_sandbox']}", "features.prefer_mxc=true"]
    for s in settings:
        cmd += ["-c", s]
    return [*cmd, "-"]       # "-": the prompt comes on stdin


async def run(rt: "WorkerRuntime", t: "Task", tier_name: str) -> None:
    if not may_use_shell(rt.cfg):
        if BRAIN_TIER not in rt.cfg["tiers"]:
            return _fail(rt, t, f"Codex needs a shell, which is off or needs your approval, and there is no {BRAIN_TIER} "
                                "tier to run this task instead.")
        rt.org.log(rt.agent, "system", f"Shell commands are off or need your approval, so {t.id} runs on {BRAIN_TIER} "
                                       "with Workforce's own tools instead of Codex.")
        rt._pinned_tier = BRAIN_TIER
        return await rt._run_tool_loop(t)
    lock = _lock()
    while True:
        await rt.checkpoint()
        if lock.locked():
            rt.note_wait("Waiting for another GPT engineer to finish")
        try:
            await asyncio.wait_for(lock.acquire(), 15)
        except asyncio.TimeoutError:
            continue
        if not rt.paused:
            break
        lock.release()      # paused while waiting: let the others go first
    try:
        await _run_codex(rt, t, tier_name)
    finally:
        lock.release()


def _fail(rt: "WorkerRuntime", t: "Task", why: str, flag: str = "") -> None:
    if rt._cover_err:       # it was only covering for Claude: the task waits as Claude's limit left it (gpt_backup.py)
        rt.org.log(rt.agent, "error", f"GPT couldn't cover: {why}")
        why, flag = str(rt._cover_err), ""
    if flag:
        rt.org.flag_stuck(rt.agent, flag)
    rt.org.complete(t.id, by=rt.agent.id, result=why, ok=False)


def _limited(rt: "WorkerRuntime", t: "Task", said: str = "") -> None:
    back = codex_login.limited_until()
    when = f" It's back around {datetime.fromtimestamp(back).strftime('%b %d, %H:%M')}." if back else ""
    _fail(rt, t, f"The ChatGPT plan's usage limit was reached.{when}" + (f"\n{said}" if said else ""))


async def _run_codex(rt: "WorkerRuntime", t: "Task", tier_name: str) -> None:
    cfg, tier = rt.cfg, rt.cfg["tiers"][tier_name]
    cx = cfg.get("codex", {})
    if not cx.get("enabled", True):
        return _fail(rt, t, "GPT is switched off in Setup, so this GPT worker can't run.", "GPT is switched off")
    path = codex_login.codex_path(cfg)
    if not path:
        return _fail(rt, t, "Codex (the program GPT runs through) is not installed. Install it from Setup.",
                     "Codex is not installed")
    if any(_UNSAFE.search(str(x)) for x in cx.get("extra_args") or []):
        return _fail(rt, t, "codex.extra_args in the config changes Codex's sandbox or approvals. Workforce only runs "
                            "Codex sandboxed: remove that argument.", "codex.extra_args isn't allowed")
    if codex_login.limited_until():
        return _limited(rt, t)
    if not (await asyncio.to_thread(codex_login.login_status, cfg)).get("loggedIn"):
        return _fail(rt, t, "Codex is not signed in with ChatGPT. Sign in from Setup.", "Codex is not signed in")

    notes = rt.take_notes()
    prompt = prompts.claude_code_prompt(rt.org, rt.agent, t, notes)
    model = str(tier.get("model") or "")
    limit_s = float(cx.get("agent_timeout_s") or 0)
    deadline = time.monotonic() + limit_s if limit_s else None
    rt.set_status(ACTING, f"Codex: {t.title}")
    rt.agent.progress = None
    while True:
        turn = _Turn(rt, tier_name, model)
        try:
            await turn.go(command(cfg, tier, path, str(rt.org.root), model), prompt, deadline)
        except FileNotFoundError:
            return _fail(rt, t, f"Codex ('{path}') is not installed. Install it from Setup.", "Codex is not installed")
        except asyncio.TimeoutError:
            rt.kill_process()
            return _fail(rt, t, f"Codex was still working after {limit_s / 60:.0f} minutes, so Workforce stopped it.")
        if rt._hold:         # stopped on purpose (a budget ran out): it goes back in the queue, not failed
            return
        if not (model and not turn.done and not turn.worked and _NO_MODEL.search(turn.error)):
            break
        rt.org.log(rt.agent, "system", f"Your ChatGPT account can't use {model} in Codex; trying Codex's own default model.")
        model = ""

    if turn.done:
        ok = bool(turn.reply) and not turn.reply.upper().startswith("FAILED")
        result = turn.reply or "Codex finished without a reply."
        if not ok and turn.sandbox_error:
            return _no_sandbox(rt, t, f"{result}\n{turn.sandbox_error}")
        rt.org.complete(t.id, by=rt.agent.id, result=result, ok=ok)
    elif _LIMIT.search(turn.error):
        codex_login.note_limit(resets_at(turn.error))
        rt.pending_notes[0:0] = notes        # the retry is a new run: it needs these messages again
        _limited(rt, t, turn.error)
    elif _SANDBOX.search(turn.error):
        _no_sandbox(rt, t, turn.error)
    elif _SIGNED_OUT.search(turn.error):
        _fail(rt, t, f"Codex is not signed in with ChatGPT any more. Sign in again from Setup.\n{turn.error}",
              "Codex is not signed in")
    else:
        _fail(rt, t, f"Codex stopped without a result (exit code {turn.rc}): {turn.error or 'no error message'}")


def _no_sandbox(rt: "WorkerRuntime", t: "Task", said: str) -> None:
    _fail(rt, t, "Codex couldn't start its Windows sandbox, and Workforce never runs it without one. Choose another "
                 f"sandbox for GPT in Setup.\n{said[:1500]}", "Codex's sandbox can't start")


class _Turn:
    """One `codex exec` run: its events go to the agent's log, its outcome stays here."""

    def __init__(self, rt: "WorkerRuntime", tier_name: str, model: str):
        self.rt, self.tier, self.model = rt, tier_name, model
        self.done = self.worked = False     # worked: it used a tool or answered
        self.reply = self.error = self.sandbox_error = ""
        self.rc: int | None = None

    async def go(self, cmd: list[str], prompt: str, deadline: float | None) -> None:
        # Codex must only ever bill the ChatGPT plan, and its commands get none of the other keys on this computer.
        safe = scrubbed_env()
        env = {k: v for k, v in codex_login.subscription_env(self.rt.cfg).items() if k in safe}
        async with codex_login.start_turn() as self.starting:   # one Codex starts at a time: they share a sign-in file
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=str(self.rt.org.root), env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=2 ** 24)
            self.rt.attach_process(proc)
            stderr = asyncio.create_task(proc.stderr.read())     # read as it runs: a full pipe would stall Codex
            try:
                try:
                    proc.stdin.write(prompt.encode())
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass                                          # it already quit; its output says why
                proc.stdin.close()
                while await self._line(proc, deadline):
                    pass
                self.rc = await proc.wait()
                if not self.done and not self.error:
                    self.error = (await stderr).decode(errors="replace").strip()[-2000:]
            finally:
                stderr.cancel()
        self.rt.attach_process(None)

    async def _line(self, proc, until: float | None) -> bool:
        """Handle the next line of output. False when there are no more."""
        left = None if until is None else max(0.01, until - time.monotonic())
        raw = await asyncio.wait_for(proc.stdout.readline(), left)
        line = raw.decode(errors="replace").strip()
        if line:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                ev = None
            if isinstance(ev, dict):
                self.rt.touch()
                self._event(ev)
                self.rt.org.emit_agent(self.rt.agent)
            else:
                self.rt.org.log(self.rt.agent, "note", line[:500])
        return bool(raw)

    def _event(self, ev: dict) -> None:
        rt, a, kind = self.rt, self.rt.agent, ev.get("type")
        if kind == "thread.started":
            self.starting()       # it has its sign-in: the next Codex may start
            rt.org.log(a, "system", f"Codex session started (model {self.model or 'default'})")
        elif kind == "turn.completed":
            self.done = rt._finished = True   # the work is done: a budget stop now must not throw it away and redo it
            u = ev.get("usage") or {}         # the whole turn's total (cached input included), not one call's context
            rt.add_usage(int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0), tier=self.tier)
            rt.org.note_model_call(a, 0, self.tier)
        elif kind == "turn.failed":
            self.error = str((ev.get("error") or {}).get("message") or "the turn failed")
            rt.org.log(a, "error", self.error[:800])
        elif kind == "error":                 # also sent while it reconnects and carries on
            self.error = str(ev.get("message") or "")
            rt.org.log(a, "note", self.error[:800])
        elif kind in ("item.started", "item.updated", "item.completed") and isinstance(ev.get("item"), dict):
            self._item(ev["item"], kind.split(".")[1])

    def _item(self, item: dict, stage: str) -> None:
        rt, a, kind, over = self.rt, self.rt.agent, item.get("type"), stage == "completed"
        if kind == "agent_message":
            text = str(item.get("text") or "").strip()
            if over and text:
                self.worked, self.reply = True, text
                rt.org.log(a, "thought", text)
                a.activity = text.splitlines()[0][:200]
        elif kind == "command_execution":
            if stage == "started":
                self._tool("shell", {"command": item.get("command")})
            elif over:
                out = str(item.get("aggregated_output") or "")
                bad = item.get("status") != "completed" or bool(item.get("exit_code"))
                if bad and _SANDBOX.search(out):
                    self.sandbox_error = out[:500]
                rt.org.log(a, "error" if bad else "result", out[:800] or f"exit code {item.get('exit_code')}")
        elif kind == "file_change" and over:
            files = [f"{c.get('kind')} {os.path.relpath(c['path'], rt.org.root) if _inside(c['path'], rt) else c['path']}"
                     for c in item.get("changes") or [] if isinstance(c, dict) and c.get("path")]
            self._tool("edit", {"path": ", ".join(files)})
            if item.get("status") == "failed":
                rt.org.log(a, "error", "The file change was not applied.")
        elif kind == "web_search" and over:
            self._tool("web_search", {"query": item.get("query")})
        elif kind == "mcp_tool_call" and stage == "started":
            self._tool(f"{item.get('server')}.{item.get('tool')}", item.get("arguments"))
        elif kind == "tool_call" and stage == "started":
            self._tool(str(item.get("tool")), {})
        elif kind == "todo_list":
            items = [x for x in item.get("items") or [] if isinstance(x, dict)]
            if items:
                a.progress = round(100 * sum(bool(x.get("completed")) for x in items) / len(items))
        elif kind == "error":
            rt.org.log(a, "note", str(item.get("message") or "")[:800])

    def _tool(self, name: str, args) -> None:
        from .runtime import describe_call
        args = args if isinstance(args, dict) else {"input": args}
        self.worked = True
        self.rt.agent.steps += 1
        self.rt.org.log(self.rt.agent, "tool", f"{name} {json.dumps(args, default=str)[:600]}")
        self.rt.set_status(ACTING, describe_call(name, args))


def _inside(path: str, rt: "WorkerRuntime") -> bool:
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(rt.org.root)]) == os.path.abspath(rt.org.root)
    except ValueError:      # another drive
        return False
