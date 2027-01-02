"""GPT engineers: one task handed whole to OpenAI's Codex program, on your ChatGPT sign-in. The GPT counterpart of the
Claude Code worker in runtime.py.

It always runs in Codex's own sandbox (it can change files in the workspace only), never without one, and can't ask
anything mid-run. Codex reads files through its shell, so while shell commands are off or need your yes, Codex isn't
used at all: the task runs in Workforce's own tool loop on a GPT brain, where each command can ask."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from . import cover_failures, cover_review, daily_tokens, gpt_pace, gpt_plan, gpt_tools, plain, prompts, resume, ultra
from .models import ACTING
from .providers import ProviderError, codex_login
from .secrets import redact, scrubbed_env
from .tools import approval as gates

if TYPE_CHECKING:
    from .models import Task
    from .runtime import WorkerRuntime

BRAIN_TIER = "gpt_senior"      # runs the task when Codex may not use a shell
CLOSE_S = 5.0                  # how long Codex may take to close once its work is done
LOCAL_MODE = "Local mode is on, so GPT isn't used."

_SANDBOX = re.compile(r"windows[ -]sandbox|\bmxc\b", re.I)

def _turns(cfg: dict) -> asyncio.Semaphore:
    """How many GPT engineers work at once, across every business (codex.agent_max_concurrent)."""
    return codex_login._per_loop("agents", lambda: asyncio.Semaphore(
        max(1, int(cfg.get("codex", {}).get("agent_max_concurrent", 6)))))


def may_use_shell(cfg: dict) -> bool:
    return bool(cfg.get("tools", {}).get("allow_shell", True)) and not gates.shell_gated(cfg)


def command(cfg: dict, tier: dict, path: str, root: str, extra: list[str], *, subagents: bool = False) -> list[str]:
    """The whole `codex exec` line. base_args also keeps your own Codex setup out (codex_login.OWN_OFF): the engineer
    gets Workforce's prompt and no list of your skills, and is told that your personal AGENTS.md isn't meant for it."""
    sub, *shared = codex_login.base_args(cfg, tier, "workspace-write", root)
    cmd = [path, sub, *extra, *shared]   # ours last: they win
    for s in ("project_doc_max_bytes=0", "features.hooks=false", "features.apps=false", "features.plugins=false"):
        cmd += ["-c", s]
    # Only Ultra asks for nested Codex workers. Workforce delegation stays available.
    if not subagents:
        cmd += ["-c", "agents.enabled=false"]
    return [*cmd, "-"]       # "-": the prompt comes on stdin


async def run(rt: "WorkerRuntime", t: "Task", tier_name: str) -> None:
    if rt.org.local_only:
        return _fail(rt, t, LOCAL_MODE)
    if not may_use_shell(rt.cfg):
        if BRAIN_TIER not in rt.cfg["tiers"]:
            return _fail(rt, t, f"Codex needs a shell, which is off or needs your approval, and there is no {BRAIN_TIER} "
                                "tier to run this task instead.")
        rt.org.log(rt.agent, "system", f"Shell commands are off or need your approval, so {t.id} runs on {BRAIN_TIER} "
                                       "with Workforce's own tools instead of Codex.")
        rt._pinned_tier = rt._base_tier = BRAIN_TIER
        return await rt._run_tool_loop(t)
    resume.drop(rt.org, t.id)       # Codex starts fresh
    turns = _turns(rt.cfg)
    try:
        while True:
            await rt.checkpoint()
            if turns.locked():
                rt.gpt_short = True         # others may use the plan meanwhile (gpt_pace.turns)
                rt.note_wait("Waiting for another GPT engineer to finish")
            try:
                async with asyncio.timeout(15):      # not wait_for: on 3.11 it can swallow a Stop
                    await turns.acquire()
            except asyncio.TimeoutError:
                continue
            rt.queued = False
            try:
                may = not rt.paused and await rt.memory_allows()
            except BaseException:       # a Stop during that look: the turn goes back
                turns.release()
                raise
            if may:
                break
            turns.release()      # paused, or short of memory: let the others go first
            if not rt.paused:
                await asyncio.sleep(gpt_pace.LOOK_S)
        try:
            await _run_codex(rt, t, tier_name)
        finally:
            turns.release()
    finally:
        rt.org.compute.run_over(rt)


def _access_stop(rt, t, report):
    if rt._cover_err:
        t.needs_claude = True
        t.handoff_notes += "\nGPT cover stopped at a sandbox restriction. Check partial work before continuing.\n" + redact(report)[:1800]
        return _fail(rt, t, report)
    rt.org.complete(t.id, by=rt.agent.id, ok=False, result=(
        "This task needs access outside the Codex sandbox. Use an authorized Claude Code engineer (coder tier) "
        "if available. Workforce manages the graphics card queue itself. No external support team is needed.\n"
        + redact(report)[:1800]))


def _fail(rt: "WorkerRuntime", t: "Task", why: str, flag: str = "") -> None:
    if rt._cover_err:       # it was only covering for Claude: the task waits as Claude's limit left it (gpt_backup.py)
        rt.org.log(rt.agent, "error", f"GPT couldn't cover: {why}")
        why, flag = str(rt._cover_err), ""
    if flag:
        rt.org.flag_stuck(rt.agent, flag)
    rt.org.complete(t.id, by=rt.agent.id, result=why, ok=False)


# Opt-in only: without --ephemeral the signed-in Codex profile keeps the transcript
# independently of Workforce's one-day deadline. Never trust a thread ID from the workspace.
def _digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def _claim_path(rt, t, store="codex-resume"):
    """claude_sessions.py keeps its references the same way, in a folder of its own."""
    key = _digest(str(rt.org.root.resolve()), t.id)
    return Path.home() / ".workforce" / store / (key + ".json")


def _identity(rt, t, cmd, handoff):
    return _digest(rt.agent.id, t.assignee_id, t.id, t.title, t.instructions, t.done_checks, handoff,
                   rt.agent.guidance, cmd, os.environ.get("CODEX_HOME"))


def _remember(rt, t, identity, thread, store="codex-resume", program="Codex"):
    if not thread or not rt.stopped or not t.open or rt.agent.current_task_id != t.id or rt._hold:
        return False
    try:
        path = _claim_path(rt, t, store)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ts": time.time(), "identity": identity, "thread": thread}), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        rt.org.log(rt.agent, "system", f"Could not save the {program} session reference. Next run starts fresh.")
        return False


def _claim(rt, t, cmd, enabled, store="codex-resume", identify=None):
    try:
        path = _claim_path(rt, t, store)
        taken = path.with_suffix(".taken")
        os.replace(path, taken)
        try:
            if not enabled or taken.stat().st_size > 1024:
                return None
            data = json.loads(taken.read_text(encoding="utf-8"))
            if not 0 <= time.time() - data["ts"] <= resume.MAX_AGE_S:
                return None
            for marker in (resume.RESTARTED, resume.PAUSED_MID):
                if t.handoff_notes.endswith(marker):
                    before = t.handoff_notes[:-len(marker)].removesuffix("\n\n")
                    if data["identity"] == (identify or _identity)(rt, t, cmd, before):
                        return str(UUID(data["thread"]))
        finally:
            taken.unlink(missing_ok=True)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


async def _run_codex(rt: "WorkerRuntime", t: "Task", tier_name: str) -> None:
    cfg, tier = rt.cfg, rt.cfg["tiers"][tier_name]
    cx = cfg.get("codex", {})
    if rt.org.local_only:        # switched on while this one waited its turn
        return _fail(rt, t, LOCAL_MODE)
    try:
        extra = codex_login.extra_args(cfg)
    except ProviderError as e:
        return _fail(rt, t, str(e), "codex.extra_args isn't allowed")
    status = await asyncio.to_thread(codex_login.login_status, cfg)
    if not status.get("loggedIn"):
        why = status.get("reason") or "Codex is not signed in with ChatGPT"
        return _fail(rt, t, f"{why}. This GPT worker needs it: see Setup.", why)
    back = codex_login.limited_until()
    if back:
        return _fail(rt, t, "The ChatGPT plan's usage limit was reached. It's back around "
                            f"{datetime.fromtimestamp(back).strftime('%b %d, %H:%M')}.")

    notes = rt.take_notes()
    subagents = ultra.active(rt.org)
    prompt = prompts.claude_code_prompt(rt.org, rt.agent, t, notes, subagents=subagents, sandboxed=True)
    run_tier = ultra.codex_tier(rt.org, tier)
    limit_s, started = float(cx.get("agent_timeout_s") or 0), time.time()
    deadline = time.monotonic() + limit_s if limit_s else None
    if limit_s:
        prompt += (f"\n\nTIME LIMIT\nWorkforce stops this run {limit_s / 60:.0f} minutes after it starts. Look at the clock now and "
                   "plan for that: save results as you go, and don't start a long test you can't finish. When about ten minutes are "
                   "left, stop and finish with what's done, what you checked and what's left. If the goal isn't reached, start with FAILED:.")
    rt.set_status(ACTING, f"Working on: {t.title}")
    rt.agent.progress = None
    # Rebuild the normal command on every retry so policy and model settings still apply.
    persistent = cx.get("resume_agents") is True and not rt._cover_err
    first = True
    while True:
        cmd = command(cfg, run_tier, status["path"], str(rt.org.root), extra, subagents=subagents)
        if persistent:
            cmd.remove("--ephemeral")
        thread = _claim(rt, t, cmd, persistent) if first else None
        first = False
        identity = _identity(rt, t, cmd, t.handoff_notes) if persistent else None
        turn = _Turn(rt, tier_name)
        try:
            if thread:
                cmd[-1:] = ["resume", thread, "-"]
            async with gpt_tools.server(rt, f"Working on: {t.title}") as (settings, turn.env):
                cmd[2:2] = settings
                await turn.go(cmd, (resume.CARRY_ON + "\n\n" if thread else "") + prompt, deadline)
        except asyncio.CancelledError:
            if persistent and not turn.done:
                _remember(rt, t, identity, turn.thread_id)
            raise
        except FileNotFoundError:
            return _fail(rt, t, f"Codex ('{status['path']}') is not installed. Install it from Setup.", "Codex is not installed")
        except asyncio.TimeoutError:
            rt.kill_process()
            last = next((l.text for l in reversed(list(rt.agent.log)[-40:]) if l.kind == "thought" and l.ts >= started), "")
            return _fail(rt, t, f"Codex was still working after {limit_s / 60:.0f} minutes, so Workforce stopped it. That's a time "
                                "limit, not a fault in the work: what it saved is in the workspace, so continue from there with a "
                                "smaller task." + (f"\nThe last thing it said: {last[:600]}" if last else ""))
        if rt._hold:         # stopped on purpose (a budget ran out): it goes back in the queue, not failed
            return
        if thread and not turn.thread_id and not turn.worked and not turn.done and "no rollout found for thread id" in turn.error:
            rt.org.log(rt.agent, "system", "Codex no longer has this session. Starting fresh.")
            continue
        if turn.done or turn.worked or not codex_login.model_refused(tier, turn.error):
            break
        rt.org.log(rt.agent, "system", f"Your ChatGPT account can't use {tier['model']} in Codex; trying Codex's own "
                                       "default model.")

    if turn.done:
        gpt_plan.after_step(rt.org)
        ok = bool(turn.reply) and not turn.reply.upper().startswith("FAILED")
        result = turn.reply or "Codex finished without a reply."
        if not ok and cover_failures.lacks_access(result):
            return _access_stop(rt, t, result)
        if not ok and turn.sandbox_error:
            return _no_sandbox(rt, t, f"{result}\n{turn.sandbox_error}")
        rt.org.complete(t.id, by=rt.agent.id, result=result, ok=ok)
    elif _SANDBOX.search(turn.error):
        _no_sandbox(rt, t, turn.error)
    else:
        try:
            codex_login.raise_error(cfg, turn.error or f"it stopped without a result (exit code {turn.rc})")
        except codex_login.GPTLimit as e:
            gpt_plan.after_step(rt.org, limit=True)
            rt.pending_notes[0:0] = notes        # the retry is a new run: it needs these messages again
            _fail(rt, t, str(e))
        except ProviderError as e:
            _fail(rt, t, str(e), "" if codex_login.login_ready(cfg) else "Codex is not signed in")


def _no_sandbox(rt: "WorkerRuntime", t: "Task", said: str) -> None:
    _fail(rt, t, "Codex couldn't start its Windows sandbox, and Workforce never runs it without one. Choose another "
                 f"sandbox for GPT in Setup.\n{said[:1500]}", "Codex's sandbox can't start")


def _left(until: float | None) -> float | None:
    return None if until is None else max(0.01, until - time.monotonic())


class _Turn:
    """One `codex exec` run: its events go to the agent's log, its outcome stays here."""

    def __init__(self, rt: "WorkerRuntime", tier_name: str):
        self.rt, self.tier = rt, tier_name
        self.done = self.worked = False     # worked: it used a tool or answered
        self.reply = self.error = self.sandbox_error = ""
        self.thread_id = None
        self.rc: int | None = None
        self.env: dict = {}                 # what Workforce's own tools for this run need (gpt_tools.py)
        self.close_by: float | None = None  # set when the work is done

    async def go(self, cmd: list[str], prompt: str, deadline: float | None) -> None:
        # Codex must only ever bill the ChatGPT plan, and its commands get none of the other keys on this computer.
        safe = scrubbed_env()
        env = {k: v for k, v in codex_login.subscription_env(self.rt.cfg).items() if k in safe} | self.env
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
                try:
                    while await self._line(proc, self.close_by or deadline):
                        pass
                    async with asyncio.timeout(_left(self.close_by or deadline)):     # as in _line
                        self.rc = await proc.wait()
                except asyncio.TimeoutError:
                    if not self.done:
                        raise
                    self.rt.org.log(self.rt.agent, "note", "Codex finished but stayed open; closed it.")
                    self.rt.kill_process()
                if not self.done and not self.error:
                    async with asyncio.timeout(_left(deadline)):
                        self.error = (await stderr).decode(errors="replace").strip()[-600:]
            finally:
                stderr.cancel()
        self.rt.attach_process(None)

    async def _line(self, proc, until: float | None) -> bool:
        """Handle the next line of output. False when there are no more."""
        async with asyncio.timeout(_left(until)):     # not wait_for: a line already there swallows a Stop (3.11)
            raw = await proc.stdout.readline()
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
            try:
                self.thread_id = str(UUID(str(ev.get("thread_id"))))
            except ValueError:
                self.thread_id = None
            self.starting()       # it has its sign-in: the next Codex may start
            rt.org.log(a, "system", "Codex session started (model "
                          f"{codex_login.wants_model(rt.cfg['tiers'][self.tier]) or 'default'})")
        elif kind == "turn.completed":
            self.done = rt._finished = True   # the work is done: a budget stop now must not throw it away and redo it
            self.close_by = time.monotonic() + CLOSE_S
            u = ev.get("usage") or {}         # the whole turn's total (cached input included), not one call's context
            rt.add_usage(int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0), tier=self.tier,
                         cached=int(u.get("cached_input_tokens") or 0))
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
                if rt._covering_code:
                    cover_review.record(rt, text)
                self.worked, self.reply = True, text
                rt.org.log(a, "thought", text)
                a.activity = text.splitlines()[0][:200]
        elif kind == "command_execution":
            if stage == "started":
                self._tool("shell", {"command": item.get("command")})
            elif over:
                out = str(item.get("aggregated_output") or "")
                daily_tokens.observe(rt, output=out)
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
        elif kind == "mcp_tool_call" and item.get("server") == gpt_tools.SERVER:
            if stage == "started":          # exec_tool logs it and shows it
                self._used(str(item.get("tool")))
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
        args = args if isinstance(args, dict) else {"input": args}
        daily_tokens.observe(self.rt, name, args)
        self._used(name)
        self.rt.org.log(self.rt.agent, "tool", f"{name} {json.dumps(args, default=str)[:600]}")
        self.rt.set_status(ACTING, plain.doing(self.rt.org, name, args))


    def _used(self, name: str) -> None:
        if self.rt._covering_code:
            cover_review.record(self.rt, tools=[name])
        self.worked = True
        self.rt.agent.steps += 1


def _inside(path: str, rt: "WorkerRuntime") -> bool:
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(rt.org.root)]) == os.path.abspath(rt.org.root)
    except ValueError:      # another drive
        return False
