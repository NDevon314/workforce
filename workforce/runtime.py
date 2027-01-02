"""Agent runtimes: how leaders take turns, how workers run tasks, how Claude Code workers run as subprocesses."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import signal
import subprocess
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from . import (claude_sessions, codex_agent, cover_review, daily_tokens, errorlog, gpt_backup, gpt_pace, infra, guardrails, hermes_run, local_models, model_picker, plain, plan_share, prompts,
               research, resume, ultra, winjob)
from .compute import RUN_WAIT_TEXT
from .config import GPT, METERED, real_provider, resolve_cloud, resolve_local
from .models import ACTING, ACTIVE_STATES, BLOCKED, ERROR, IDLE, PAUSED, THINKING, WAITING
from .providers import ProviderError, claude_login, make_provider
from .roadmaps import holds_start
from .secrets import keep_start, redact, scrubbed_env
from .tools import ToolError, tools_for
from .tools import approval as gates
from .tools.workspace import kill_tree

IS_WINDOWS = os.name == "nt"
MEMORY_LOOK_S = 2.0   # how often an engineer waiting for memory looks again
CLI_LOOK_S = 5.0      # how often a whole local agent's run is looked at (hermes_run.py)


def resolve_bin(name: str) -> str:
    """Full path of a program (on Windows this finds npm's .cmd shims, e.g. claude.cmd)."""
    return shutil.which(name) or name

if TYPE_CHECKING:
    from .models import Agent, Task
    from .org import Org


LOOKING = ("read_", "search_", "list_", "view_", "team_status", "company_overview", "recommend_",
           "table_list", "table_query")   # tools that only look
LOOKUPS = ("web_search", "fetch_url",      # what a research task has a set number of (prompts.lookups)
           "youtube_search", "youtube_video", "youtube_transcript", "read_feed")
UNSEEN_RETRIES = 2      # times in a row an ending is held back because a call sent along with it failed
NOT_REPEATED = ("ERROR: The boss said no", "ERROR: The boss didn't answer", "ERROR: unknown tool")   # repeating is pointless
SLOW_CALL_S = 60
BENIGN_REPEATS = {"end_turn", "report_progress", "update_notebook", "team_status", "list_files", "finish",
                  "command_status"}


def describe_call(name: str, args: dict) -> str:
    key = next((args[k] for k in ("path", "output_path", "command", "title", "agent_id", "question", "message", "prompt")
                if k in args and isinstance(args[k], str)), "")
    key = key.replace("\n", " ")
    return f"{name}({key[:70]}{'…' if len(key) > 70 else ''})"


class ChooseAgain(Exception):
    """A program was about to start, but by now another brain should do the task (gpt_pace.py)."""


class BaseRuntime:
    _looked = _failed_looks = 0      # searches and pages of this run of a research task; those that failed
    def __init__(self, org: "Org", agent: "Agent"):
        self.org = org
        self.agent = agent
        self.cfg = org.cfg
        self.wake_evt = asyncio.Event()
        self.resume_evt = asyncio.Event()
        self.resume_evt.set()
        self.paused = False
        self.stopped = False
        self.main: asyncio.Task | None = None
        self.job: asyncio.Task | None = None
        self.task_notes: list[str] = []    # notes read during the current task: gone with it if it's interrupted
        self.result_for_log: str | None = None   # set by a tool whose result the activity log keeps masked (tables)
        self.recent_sigs: deque = deque(maxlen=40)
        self.shadow_status = agent.status if agent.status not in (PAUSED,) else IDLE
        self._providers: dict = {}
        self._pinned_tier: str | None = None   # brain is fixed for a whole turn/task
        self._covering_code = False
        self._whole_tier: str | None = None    # the Claude Code (or covering GPT) run going on right now
        self._base_tier: str | None = None     # ...as it would be without GPT's pace (gpt_pace.place)
        self._program: tuple | None = None     # (task, tier) of the program that waits to start
        self.gpt_asks = self.gpt_short = False      # waits for a turn on GPT in the middle of a task; found no memory (gpt_pace.turns)
        self.gpt_wait = False                  # work in line waits while GPT is eased off (gpt_pace.tick wakes them)
        self._cover_err: ProviderError | None = None   # ...and the Claude limit error GPT is covering for in it
        self._proc: asyncio.subprocess.Process | None = None
        self._held: list[tuple] = []     # (process, job object) of its runs, while anything they started is still open
        self.tools = {t.name: t for t in tools_for(agent.kind, self.cfg, agent.role_tag)}
        if cmd := self.tools.get("run_command"):
            self.tools[cmd.name] = replace(cmd, description=cmd.description.replace(
                "{limit}", str(int(self.cfg["tools"]["shell_timeout_s"]))))
        self.jobs: dict = {}             # background commands of the current task (tools/workspace.py)
        self.jobs_warned = False         # finish was refused once because one was running
        self.queued = False              # waiting for its turn on the graphics card or a program
        self.held = False                # stopped between steps for a restart (restart.py)

    # ---- lifecycle ----
    def start(self) -> None:
        self.main = asyncio.get_running_loop().create_task(self._main_guarded(), name=f"agent-{self.agent.id}")
        self.wake()

    def stop(self) -> None:
        self.stopped = True
        self.kill_process()
        self.end_leftovers()
        self.end_jobs()
        for t in (self.job, self.main):
            if t and not t.done():
                t.cancel()

    def unfinished_events(self) -> list[dict]:
        """What this agent took from its inbox and hasn't finished dealing with (leaders)."""
        return []

    @property
    def pending_notes(self) -> list[str]:
        return self.agent.notes

    @pending_notes.setter
    def pending_notes(self, value: list[str]) -> None:
        self.agent.notes = value

    def take_notes(self) -> list[str]:
        notes, self.pending_notes = self.pending_notes, []
        self.task_notes += notes
        return notes

    def wake(self) -> None:
        self.wake_evt.set()

    def pause(self) -> None:
        self.paused = True
        self.resume_evt.clear()
        self.agent.status = PAUSED
        self._signal_proc(getattr(signal, "SIGSTOP", None))
        self.org.emit_agent(self.agent)

    def resume(self) -> None:
        self._signal_proc(getattr(signal, "SIGCONT", None))
        self.paused = False
        self.resume_evt.set()
        self.agent.status = self.shadow_status
        self.org.touch(self.agent)
        self.wake()

    def _signal_proc(self, sig) -> None:
        # Windows has no SIGSTOP/SIGCONT: the agent still pauses at its next step, the subprocess keeps running.
        if sig is None or IS_WINDOWS:
            return
        if self._proc and self._proc.returncode is None:
            try:
                os.killpg(self._proc.pid, sig)
            except OSError:
                pass

    # ---- brains ----
    def effective_tier(self) -> str:
        """The tier to work on: the agent's own, or its local fallback in local-only mode. The card shows the GPT tier
        while GPT covers for Claude; llm() makes that choice again at each step."""
        tier = self.agent.tier
        eff = self.org.effective_for(model_picker.route(self.cfg, self.agent))
        gpt = gpt_backup.cover(self.org, eff, agent=self.agent)
        shown = self._whole_tier or gpt or eff
        new = None if shown == tier else shown
        if self.agent.effective_tier != new:
            self.agent.effective_tier = new
            why = f"{self.org.brain_mode} mode"
            if new and new == gpt and gpt_backup.primary(self.org):
                why = "GPT selected in Settings"
            elif new and new == gpt:
                why = ("GPT is covering for Claude" if real_provider(self.cfg["tiers"][gpt]) in GPT else
                       "the ChatGPT plan's limit is reached")
            elif new and new == self._whole_tier and real_provider(self.cfg["tiers"].get(tier, {})) in GPT:
                why = "GPT use is eased off"
            self.org.log(self.agent, "system", f"Now running on {shown}" + (f" ({why})" if new else ""))
            self.org.emit_agent(self.agent)
        return eff

    def spill_tier(self, tier: str) -> str:
        """Auto mode: run this task or turn on the tier's Claude upgrade when the local models are backed up and the
        Claude plan has plenty of room, so idle Claude capacity takes work off the queue instead of everyone waiting."""
        org, lim = self.org, self.cfg["limits"]
        need, boost = int(lim.get("spill_to_claude_queue") or 0), ultra.active(org)
        if self.agent.model_choice or not (need or boost) or org.brain_mode != "auto" or self.is_paid(tier):
            return tier
        via = getattr(org, "claude_via", None)
        if via != "login" and not (via == "api" and lim.get("spill_with_api_key")):
            return tier                      # an API key is billed per token: only spill when asked to
        up = resolve_cloud(self.cfg, tier)
        if not up or gpt_backup.cover(org, up) or gpt_backup.limited_until(org, tier=up) and gpt_backup.on_plan(org, up):
            return tier                      # Claude is at its limit: GPT covers for Claude's work, not local work
        if boost:
            org.log(self.agent, "system", f"Running this on {up} instead of {tier} (Ultra mode).")
            return up
        hosts = [h for h in getattr(org.compute, "hosts", []) if h.kind == "ollama" and h.up is not False]
        if not hosts:
            return tier
        backlog = min(h.queued for h in hosts)
        if backlog < need:
            return tier
        cap = float(lim.get("spill_max_plan_pct") or 0)
        try:
            windows = org.ledger.plan_view()["windows"]
        except Exception as e:  # noqa: BLE001
            errorlog.note("reading the Claude plan limits", e)
            windows = {}
        used = max([float(w["pct"]) for w in windows.values() if w.get("pct") is not None] or [0.0])
        if cap and used >= cap:
            return tier
        budget = int(lim.get("claude_daily_token_budget") or 0)
        if budget and org.claude_usage.get("tokens", 0) >= 0.8 * budget:
            return tier
        org.log(self.agent, "system", f"Running this on {up} instead of {tier}: {backlog} local model requests are "
                                      f"waiting and the Claude plan is at {used:.0f}%.")
        org.spilled = getattr(org, "spilled", 0) + 1
        return up

    def paced_tier(self, tier: str) -> str:
        """For a leader's turn: `tier`, or what does it in its place while GPT is eased off (gpt_pace.py)."""
        return self._work_on(gpt_pace.place(self.org, self.agent, tier) or tier, tier)

    def _work_on(self, tier: str, usual: str) -> str:
        self._whole_tier = tier if tier != usual else None
        self.effective_tier()
        return tier

    def _brain(self, t: "Task") -> str | None:
        """The tier that should do this task if it started right now, or None: it waits for its turn on GPT. A program does
        the whole task, so GPT covering for Claude is settled here too."""
        tier = gpt_pace.choose(self.org, self.agent, self._base_tier, t)
        if tier and real_provider(self.cfg["tiers"][tier]) == "claude_code":
            tier = gpt_backup.cover(self.org, tier, agent=self.agent, task=t) or tier
        return tier

    async def _next_brain(self, t: "Task", tier: str | None = None) -> str:
        """Who does this task's next step: `tier`, where it is now, as long as that works. It waits while nobody may."""
        self._base_tier = self._base_tier or tier
        try:
            while not (tier and gpt_pace.can_go_on(self.org, self.agent, tier, t)):
                if new := self._brain(t):
                    if new != tier:
                        self._pinned_tier = self._work_on(new, self._base_tier)
                    if tier:                 # a step starts now: it takes its place while it's still in the line
                        use = gpt_backup.cover(self.org, new, agent=self.agent, task=t) or new
                        gpt_pace.mark(self.org, t, real_provider(self.cfg["tiers"][use]) in GPT)
                    return new
                if not self.gpt_asks:
                    self.gpt_asks, self.org.ledger.gpt_turns = True, None      # now it's in the line: look again
                    continue
                self.note_wait(gpt_pace.WAITING)
                await asyncio.sleep(gpt_pace.LOOK_S)
                await self.checkpoint()
            return tier
        finally:
            self.gpt_asks = self.queued = False

    def provider_for(self, tier: str, usual: bool = False):
        """usual: without Ultra's stronger model."""
        base = model_picker.settings(self.cfg, self.agent, tier)
        tc = base if usual else ultra.upgrade(self.org, self.agent, base)
        key = tier if tc is base else (tier, tc.get("model"), tc.get("effort"))
        if key not in self._providers:
            self._providers[key] = make_provider(tc, self.cfg, self)
        return self._providers[key]

    @property
    def provider(self):
        return self.provider_for(self._pinned_tier or self.effective_tier())

    def is_paid(self, tier: str | None = None) -> bool:
        return real_provider(self.cfg["tiers"][tier or self.effective_tier()]) in METERED

    # ---- helpers used by tools ----
    def set_status(self, status: str, activity: str | None = None) -> None:
        self.shadow_status = status
        if status not in ACTIVE_STATES:
            self.leave_gpt()
        if not self.paused:
            self.agent.status = status
        if activity:
            self.agent.activity = activity[:300]
        self.org.touch(self.agent)

    def leave_gpt(self) -> None:
        """A task that Workforce runs step by step waits for something: GPT doesn't work on it meanwhile. A program goes on."""
        t = self.org.tasks.get(getattr(self, "_loop_task_id", None) or "")
        if t:
            gpt_pace.mark(self.org, t, False)

    def note_activity(self, text: str) -> None:
        self.agent.activity = text[:300]
        self.org.log(self.agent, "note", text)
        self.org.touch(self.agent)

    def touch(self) -> None:
        self.org.touch(self.agent)

    def note_wait(self, text: str) -> None:
        """Queued for a GPU: show it, and count it as activity so the watchdog doesn't call it stuck."""
        self.queued = True
        self.agent.activity = text[:300]
        self.org.touch(self.agent)

    def card_note(self, text: str, passing: bool = False) -> None:
        """A word about their job on the graphics card: in their log, and read before their next step or run."""
        self.org.log(self.agent, "note", text)
        if text not in self.pending_notes:
            self.pending_notes.append(text)

    def add_usage(self, tin: int, tout: int, local: bool = False, cost: float = 0.0, tier: str | None = None,
                  subscription: bool = False, cached: int = 0) -> None:
        self.org.told_system(self.agent)
        self.org.add_usage(self.agent, tin, tout, cost, paid=(not local) and self.is_paid(tier), subscription=subscription,
                           gpt=real_provider(self.cfg["tiers"].get(tier or "", {})) in GPT, cached=cached)

    def attach_process(self, proc) -> None:
        self._proc = proc
        self._finished = False   # set when the run reports its final result
        self._held = [(p, job) for p, job in self._held if winjob.active(job) or winjob.end(job)]
        held = winjob.hold(proc.pid) if getattr(proc, "pid", None) else None
        if held:
            self._held.append((proc, held))

    def memory_used(self) -> float | None:
        """GB that their program, with everything it started, has reserved now. None when that isn't known."""
        known = [gb for _, job in self._held if (gb := winjob.memory(job)) is not None]
        return sum(known) if known else None

    def kill_process(self) -> None:
        """End the run that's going, with everything it started. What a finished run left open stays (end_leftovers)."""
        proc, held = self._proc, getattr(self, "_held", [])     # one call to a model (evals.OneShot) holds nothing
        going = proc is not None and proc.returncode is None
        kill_tree(proc)
        for one in [x for x in held if going and x[0] is proc]:
            held.remove(one)
            winjob.end(one[1])

    def end_leftovers(self) -> None:
        """End what finished runs left open: it would keep the business's folder in use after Workforce closes."""
        for _, job in self._held:
            winjob.end(job)
        self._held = []

    def end_jobs(self) -> None:
        """The task is over, however it ended: end its background commands and everything they started."""
        for job in self.jobs.values():
            job.end()
        self.jobs.clear()
        self.jobs_warned = False

    async def checkpoint(self, messages: list | None = None) -> None:
        while True:
            if self.paused:
                self.leave_gpt()
                await self.resume_evt.wait()
            if not (self.org.ledger.restarting and self.agent.kind == "worker"):
                break
            await self._hold_for_restart()
        if self.pending_notes and messages is not None:
            notes = self.take_notes()
            text = "\n".join(notes)
            messages.append({"role": "user", "content": f"[New message(s) arrived]\n{text}"})
            self.org.log(self.agent, "note", f"Received: {text}")

    async def wait_for_memory(self) -> None:
        """Before an engineer's program starts (compute.may_start_run). The caller calls compute.run_over afterwards."""
        while True:
            await self.checkpoint()
            if await self.memory_allows():
                return
            await asyncio.sleep(MEMORY_LOOK_S)

    async def memory_allows(self) -> bool:
        """One look: whether the program may start now. When not, their activity says what they wait for."""
        pool = self.org.compute
        await pool.sample_memory()
        self.queued = False
        t, tier = getattr(self, "_program", None) or (None, None)
        if t:                               # who does it, its place at GPT and its memory: all settled in this one step
            new = self._brain(t)
            if new is None:
                self.gpt_short = False
                pool.memory_waiters.pop(self, None)      # no place, so it's not in the line for memory either
                self.note_wait(gpt_pace.WAITING)
                return False
            if new != tier:
                raise ChooseAgain
        if pool.may_start_run(self):
            if t:
                gpt_pace.mark(self.org, t, real_provider(self.cfg["tiers"][tier]) in GPT)
                self.gpt_asks = False
            return True
        self.gpt_short = True
        if self.agent.activity != RUN_WAIT_TEXT:
            self.org.log(self.agent, "system", RUN_WAIT_TEXT + ".")
        self.note_wait(RUN_WAIT_TEXT)
        return False

    async def _hold_for_restart(self) -> None:
        """A restart is waiting: a worker stops between steps. It goes on from here if the restart is called off."""
        prev, self.held = self.shadow_status, True
        self.set_status(WAITING, "Stopped here for the restart")
        try:
            while self.org.ledger.restarting:
                await asyncio.sleep(0.2)
        finally:
            self.held = False
            self.set_status(prev)

    def busy_with(self) -> str:
        """What a restart is still waiting for this one to finish, in plain words. "" when it can be stopped now: it has
        nothing running, or it only waits (for an answer, an OK, its turn on the graphics card)."""
        if any(j.running() for j in self.jobs.values()):
            return "Running a command"
        if not self.job or self.job.done():
            return ""
        if self.paused or self.held or self.shadow_status == BLOCKED:
            return ""
        if self.queued and not getattr(self, "turn_tools", None):     # a leader who already did something finishes the turn
            return ""
        return self.agent.activity or "Working"

    def tool_specs(self) -> list[dict]:
        """The tools offered to the model this step. Some are left out while they can't be used, to keep small
        prompts small: submit_plan until a plan can be needed, ask_kickoff except at the start of a business, the table
        tools until the business has a table."""
        from . import checkins
        from .kickoff import offered as kickoff_due
        from .plans import offered
        from .roadmaps import on as roadmaps_on
        from .tables import count as table_count
        has_tables = bool(table_count(self.org))
        most = self._lookups()
        spent = most and self._looked >= most + 3       # told three times that it's over: now they're gone, so it writes up
        return [t.spec() for t in self.tools.values()
                if (t.name != "submit_plan" or offered(self.org, self.agent))
                and (t.name != "ask_kickoff" or kickoff_due(self.org, self.agent))
                and (t.name != "check_in" or checkins.on(self.org))
                and (t.name != "settle_check_in" or checkins.can_settle(self.org, self.agent.id))
                and (t.name != "send_roadmap" or roadmaps_on(self.org))
                and (t.name != "command_status" or self.jobs)
                and not (spent and t.name in LOOKUPS)
                and ("needs_tables" not in t.tags or has_tables)]

    async def llm(self, system: str, messages: list[dict]):
        last_err = None
        tier = self._pinned_tier or self.effective_tier()
        specs = self.tool_specs()
        attempt = 0
        while attempt < 3:
            t = self.org.tasks.get(getattr(self, "_loop_task_id", None) or "")
            if t:
                tier = await self._next_brain(t, tier)
            use = gpt_backup.cover(self.org, tier, agent=self.agent, task=t) or tier     # GPT while the Claude plan is at its limit
            self.queued = False
            if t:
                gpt_pace.mark(self.org, t, real_provider(self.cfg["tiers"][use]) in GPT)
            try:
                # A stronger model that didn't answer gets one try a step: then the usual one does it.
                brain = self.provider_for(use, usual=True) if attempt and ultra.active(self.org) else self.provider_for(use)
                reply = await brain.chat(system, messages, specs)
                provider = real_provider(self.cfg["tiers"][use])
                if (use != tier or self._covering_code) and provider in GPT and not gpt_backup.primary(self.org):
                    cover_review.record(self, reply.text or "", [c.name for c in reply.tool_calls])
                if provider != "anthropic":
                    self._review_batch = {}
                self.agent.steps += 1
                self.add_usage(reply.tokens_in, reply.tokens_out, cost=reply.cost_usd, tier=use,
                               subscription=reply.subscription, cached=reply.cached_input_tokens)
                self.org.note_model_call(self.agent, reply.tokens_in, use)
                if reply.plan:
                    self.org.note_plan(reply.plan)
                return reply
            except ProviderError as e:            # a task keeps its place at GPT while it tries again
                last_err = self._cover_err or (gpt_backup.claude_error(self.org) if use != tier and not gpt_backup.primary(self.org) else None) or e
                self.org.log(self.agent, "error", f"{e} (attempt {attempt + 1}/3)")
                if gpt_backup.step_failed(self.org, use, e) and gpt_backup.cover(self.org, tier, agent=self.agent):
                    continue                  # the Claude plan's limit: the same step again, on GPT
                if e.limit == "gpt" and gpt_backup.missing(self.org):     # no Claude either
                    if gpt_backup.cover(self.org, tier, agent=self.agent) not in (None, use):
                        continue              # a local model takes this step
                    break
                if e.limit == "gpt" and (use == tier or gpt_backup.primary(self.org)) or (
                        use != tier and gpt_backup.limited_until(self.org) and not gpt_backup.cover(self.org, tier, agent=self.agent)):
                    break                     # GPT is at its limit too: trying again won't help
                attempt += 1
                if attempt < 3:
                    await asyncio.sleep(3 * attempt ** 2)
        self.leave_gpt()
        fb = None
        if self.cfg["limits"].get("fallback_on_error"):
            # With no Claude, only a local model that can answer: a down one would hide why the step failed.
            fb = (gpt_backup.local_model(self.org, tier) if gpt_backup.missing(self.org)
                  else resolve_local(self.cfg, tier))
        if fb and real_provider(self.cfg["tiers"][fb]) not in ("cli_agent",):
            self.org.log(self.agent, "system", f"{tier} is unavailable; running this step on local fallback {fb}.")
            try:
                reply = await self.provider_for(fb).chat(system, messages, specs)
            except ProviderError as e:
                # Why this step can't run is still the first reason (a plan's limit, say): the one that's over by itself, and
                # what resume_held waits for. A stand-in whose context is too small would never be over.
                self.org.log(self.agent, "error", f"The local fallback couldn't do it either: {e}")
                raise (e if infra.describe(str(e)) and not infra.describe(str(last_err)) else last_err) from e
            self._review_batch = {}
            self.agent.steps += 1
            self.add_usage(reply.tokens_in, reply.tokens_out, tier=fb, cached=reply.cached_input_tokens)
            self.org.note_model_call(self.agent, reply.tokens_in, fb)
            return reply
        raise last_err  # type: ignore[misc]

    def _lookups(self) -> int:
        return prompts.lookups(self.org, self.org.tasks.get(getattr(self, "_loop_task_id", None) or ""))

    def _lookup(self, name: str) -> tuple[str, str]:
        """(what to answer instead when a research task has used up its searches and pages, else ""; what to add to the
        result when few are left). Every lookup is sent again with each later step, so research that goes on and on costs
        many times what its first findings did."""
        most = self._lookups()
        if not most or name not in LOOKUPS:
            return "", ""
        self._looked += 1
        if self._looked > most:
            return (f"Not looked up: this task's {most} searches and pages are used. Write down what you found now, say what is still "
                    "not known, and finish. Whoever gave you this can ask for more on the part that matters."), ""
        left = most - self._looked
        return "", f"\n\n({left} of {most} searches and pages left for this task.)" if left in (0, 1, 2, 5) else ""

    async def exec_tool(self, call) -> dict:
        a = self.agent
        self.queued = False
        tool, left = self.tools.get(call.name), ""
        sig = call.name + json.dumps(call.args, sort_keys=True, default=str)
        if call.name not in BENIGN_REPEATS:
            self.recent_sigs.append(sig)
        desc = describe_call(call.name, call.args)
        from .tables import log_args   # private table values never reach the log (shown live, saved, in handoffs)
        daily_tokens.observe(self, call.name, call.args)
        self.org.log(a, "tool", f"{call.name} {json.dumps(log_args(self.org, call.name, call.args), default=str)[:600]}")
        self.set_status(ACTING, None if call.name in ("report_progress", "end_turn", "finish") else
                        plain.doing(self.org, call.name, call.args))
        repeats = 0
        if call.name not in BENIGN_REPEATS:
            for s in reversed(self.recent_sigs):
                if s != sig:
                    break
                repeats += 1
        if a.stuck and a.stuck_reason.startswith("Repeating") and repeats == 1 and a.kind != "leader":   # leaders: run_turn
            self.org.unflag_stuck(a)
        began = time.monotonic()
        if tool is None:
            content, err = f"ERROR: unknown tool '{call.name}'. Available: {', '.join(self.tools)}", True
        else:
            try:
                if "invalid_json" in call.args:
                    raise ToolError(f"Nothing was run: the args aren't valid JSON ({call.args.get('problem')}). The tool works. Send the "
                                    "call again: inside a value, write a quote as \\\" and a line break as \\n. For a long text, "
                                    "make several smaller edits.")
                to_gpt = plan_share.block(self.org, a, call.name, call.args)     # before the boss is asked to approve it
                if to_gpt and not plan_share.reason(call.args):
                    raise ToolError(to_gpt)
                await self.approve(call.name, call.args)
                self.result_for_log = None   # a tool may set what the log keeps instead of its result (tables)
                spent, left = self._lookup(call.name)
                content, err = spent or await tool.handler(self, call.args), False
                if to_gpt:
                    self.org.log(a, "system", f"Kept on Claude ({call.name}): {plan_share.reason(call.args)[:200]}")
            except ToolError as e:
                content, err = f"ERROR: {e}", True
                if call.name in LOOKUPS and self._looked and self._failed_looks < self._lookups():      # a page that wouldn't open is free
                    self._looked, self._failed_looks = self._looked - 1, self._failed_looks + 1
            except (KeyError, ValueError, TypeError) as e:
                content, err = f"ERROR: bad arguments for {call.name}: {e}", True
            except asyncio.CancelledError:
                raise
            except Exception as e:  # tool bug: surface to the model, keep going
                errorlog.note("a staff tool", e)
                content, err = f"ERROR: {type(e).__name__}: {e}", True
        limit = int(self.cfg["limits"]["repeat_call_limit"])
        watching = any(j.running() and (call.name.startswith(LOOKING) or j.id in str(call.args.get("command"))) for j in self.jobs.values())
        if not err and (watching or time.monotonic() - began >= SLOW_CALL_S):
            limit *= 10          # patience, not a loop: it looks how its background command is doing, or each call waits a minute or more
        if repeats >= limit and call.name not in ("report_progress",):
            self.repeated = True
            self.org.flag_stuck(a, f"Repeating the same call {repeats}x: {desc}")
            content += (f"\n\nNOTE: you've made this exact call {repeats} times in a row. Change approach, "
                        f"or report the blocker.")
        max_chars, size = int(self.cfg["limits"]["tool_output_chars"]), len(content)
        if size > max_chars + 50_000:       # searching hundreds of MB for keys would hold everyone up
            content = redact(keep_start(content, max_chars + 50_000))
        else:
            content = redact(content)
            size = len(content)
        if size > max_chars:
            content = content[:max_chars] + f"\n…[truncated {size - max_chars} chars]"
        content += "" if err else left
        shown = content if err or not getattr(self, "result_for_log", None) else redact(self.result_for_log)
        self.result_for_log = None
        daily_tokens.observe(self, output=content)
        self.org.log(a, "error" if err else "result", shown[:1500])
        self.org.touch(a)
        return {"id": call.id, "name": call.name, "content": content, "is_error": err}

    async def approve(self, name: str, args: dict) -> None:
        """The approval gate (tools.require_approval): a risky call waits for the boss's yes. Waiting shows as BLOCKED,
        which the stuck watchdog leaves alone, so it never counts against the agent. Raises ToolError on no."""
        why = gates.needs_approval(self.cfg, name, args)
        if not why:
            return
        key = gates.action_key(name, args)
        if self.org.is_always_allowed(name, key):
            self.org.log(self.agent, "system", f"{name}: allowed without asking (the boss said always for this one).")
            return
        q = self.org.ask(self.agent.id, gates.question_text(self.agent.name, name, args, why), to_id="human",
                         blocking=True, approval=True, gated_tool=name)
        prev = self.shadow_status
        self.set_status(BLOCKED, f"Waiting for your OK: {plain.doing(self.org, name, args)}")
        try:
            # Not wait_for: on 3.11 a Stop landing with the answer would be swallowed, and the tool would still run.
            async with asyncio.timeout(float(self.cfg["limits"]["question_timeout_s"])):
                ans = await asyncio.shield(q.future)
        except asyncio.TimeoutError:
            self.org.expire_question(q.id)
            raise ToolError(f"The boss didn't answer in time, so {name} was not run. Carry on without it, or ask "
                            "again later if it's really needed.")
        finally:
            self.set_status(prev if prev != BLOCKED else ACTING)
        v = gates.verdict(ans)
        if v == "deny":
            raise ToolError(f"The boss said no: {ans}")
        if v == "always":
            self.org.allow_always(name, key)
        self.org.log(self.agent, "system", f"The boss approved {name}" + (" (always)." if v == "always" else "."))

    async def _main_guarded(self) -> None:
        while not self.stopped:
            try:
                await self._main()
            except asyncio.CancelledError:
                cur = asyncio.current_task()
                if self.stopped or (cur and cur.cancelling()):
                    raise
                # an aborted job can surface here; keep the agent alive
            except Exception as e:  # never let an agent's loop die silently
                errorlog.note("a staff member's loop", e)
                self.org.log(self.agent, "error", f"Runtime crashed: {type(e).__name__}: {e}")
                self.set_status(ERROR)
                self.org.flag_stuck(self.agent, f"Runtime crash: {e}")
                await asyncio.sleep(5)

    async def _main(self) -> None:  # pragma: no cover
        raise NotImplementedError

    def _unseen(self, calls, results, held: int) -> bool:
        """The agent ended its turn or task in the same step as a call that failed, so it never saw the failure and its
        ending may claim something that didn't happen. Hold the ending back, so it reads the results first."""
        failed: dict = {}
        for c, r in zip(calls, results):
            args = c.args if isinstance(c.args, dict) else {}
            same = (c.name, next((str(args[k]) for k in ("agent_id", "task_id", "path", "question_id", "directive_id") if args.get(k)), ""))
            if r.get("is_error") and not c.name.startswith(LOOKING):
                failed[same] = c.name
            else:
                failed.pop(same, None)      # it worked on the second try
        if not failed or held >= UNSEEN_RETRIES:
            return False
        failed = list(failed.values())
        for c, r in zip(calls, results):
            if c.name in ("finish", "end_turn"):
                r.update(is_error=True, content=f"ERROR: Not ended: {', '.join(dict.fromkeys(failed))} failed in this same step, so what you "
                                                "wrote may not be true. Read the results above, fix that (what worked is done, don't repeat it), "
                                                "correct anything you told others, then end again.")
        self.org.log(self.agent, "system", f"Not ended yet: {', '.join(dict.fromkeys(failed))} failed in the same step.")
        return True

    def _worked_after_all(self, calls, results, held: int) -> bool:
        """The worker reported failure in the same step as a call that worked ("the edit tool is unavailable", beside an edit
        that went through). Once, let it read the results before the task counts as failed."""
        did = [c.name for c, r in zip(calls, results) if not r.get("is_error") and not c.name.startswith(LOOKING)
               and c.name not in BENIGN_REPEATS]
        if held or not did:
            return False
        names = ", ".join(dict.fromkeys(did))
        for c, r in zip(calls, results):
            if c.name == "finish":
                r.update(is_error=True, content=f"ERROR: Not ended: {names} worked in this same step, before you could see it. Read the "
                                                "results above. Carry on if there's more you can do, then finish with what is true now.")
        self.org.log(self.agent, "system", f"Not ended yet: it reported failure, but {names} worked in the same step.")
        return True


# What a leader can read a minute later. Anything else, and anything from the boss, starts a turn at once.
CAN_WAIT = {"task_done", "report", "fyi", "message", "review", "retro", "withdrawn"}


class LeaderRuntime(BaseRuntime):
    """Event-driven: wakes on inbox events, runs a bounded turn from a fresh briefing, then sleeps."""

    def __init__(self, org, agent):
        super().__init__(org, agent)
        self._end_turn: str | None = None
        self.current_events: list[dict] = []
        self.turn_tools: list[str] = []
        self.turn_refused: list[tuple[str, str]] = []      # (tool, why) for what this turn tried to do and was refused
        self.empty_end = False
        self.turn_over = 0.0         # when the last turn ended

    def end_turn(self, summary: str) -> None:
        self._end_turn = summary

    def unfinished_events(self) -> list[dict]:
        return list(self.current_events) if self.job and not self.job.done() else []

    async def _gather(self) -> None:
        """Soon after a turn, let what can wait add up: every turn sends the whole briefing again, so five reports read
        together cost about as much as one."""
        until = self.turn_over + float(self.cfg["limits"].get("leader_gather_s", 90) or 0)
        while (not self.stopped and not self.paused and not self.org.ledger.restarting and self.agent.inbox
               and (left := until - time.monotonic()) > 0
               and all(e.get("kind") in CAN_WAIT and e.get("from") != "human" for e in self.agent.inbox)):
            self.set_status(WAITING, "Waiting a moment for more reports, to read them together")
            self.wake_evt.clear()
            try:
                async with asyncio.timeout(left):
                    await self.wake_evt.wait()
            except TimeoutError:
                return

    async def _main(self) -> None:
        while not self.stopped:
            await self.wake_evt.wait()
            self.wake_evt.clear()
            while self.agent.inbox and not self.stopped:
                if self.turn_over:
                    await self._gather()
                if self.stopped or not self.agent.inbox:
                    break
                if self.paused:
                    await self.resume_evt.wait()
                if self.org.ledger.restarting:
                    break                    # what arrived waits in the inbox
                events = list(self.agent.inbox)
                self.agent.inbox.clear()
                self.current_events = events     # set before the turn starts, so a quit right now puts them back
                self.org.emit_agent(self.agent)
                self.job = asyncio.get_running_loop().create_task(self.run_turn(events))
                try:
                    ok = await self.job
                except asyncio.CancelledError:
                    if self.stopped or (asyncio.current_task() and asyncio.current_task().cancelling()):
                        raise
                    ok = True
                finally:
                    self.job = None
                    self.turn_over = time.monotonic()
                if not ok:
                    break  # provider failure; wait for a new event or a human resume
            if self.shadow_status != ERROR:
                self.set_status(WAITING if self.org.has_open_work(self.agent) else IDLE,
                                "Waiting on team" if self.org.has_open_work(self.agent) else "Idle")

    async def run_turn(self, events: list[dict]) -> bool:
        a = self.agent
        a.turns += 1
        self._end_turn = None
        self.turn_tools = []
        self.turn_refused = []
        self.empty_end = False
        self.repeated = False
        self.recent_sigs.clear()
        self._review_batch = {}
        self.current_events = events
        kinds = ", ".join(sorted({e.get("kind", "event") for e in events}))
        self.org.log(a, "system", f"Turn {a.turns} started with {len(events)} event(s): {kinds}")
        self._pinned_tier = self.paced_tier(self.spill_tier(self.effective_tier()))
        try:
            ok = await self._turn(a, events)
        finally:
            self._pinned_tier = self._whole_tier = None
        if ok and not self.stopped:
            if a.stuck and a.stuck_reason.startswith("Repeating") and not self.repeated:
                # Not cleared by the first call of a turn: guidance that wakes a leader would then alert its boss again,
                # every lap. A turn with no repeat is what ends it.
                self.org.unflag_stuck(a)
            if self._review_batch:
                cover_review.finish(self.org, self._review_batch, self._end_turn or "")
            self.org.after_turn(a, self.turn_tools, self.empty_end, self.turn_refused)
        return ok

    def _retry_with_findings(self, messages: list[dict]) -> bool:
        """Spend the first stall retry here, before a fresh briefing drops the successful checks."""
        a = self.agent
        if (a.stalls or self.turn_refused or self.stopped or self.org._busy_inbox(a)
                or int(self.cfg["limits"].get("stall_retries", 2)) < 1):
            return False
        checks = [name for name in self.turn_tools if name != "end_turn"]
        if not checks or not all(name.startswith(LOOKING) for name in checks):
            return False
        stalled = self.org.stalled_directives(a) or self.org.stalled_tasks(a)
        if not stalled:
            return False
        a.stalls += 1
        self._end_turn = None
        self.empty_end = False
        self.org.log(a, "system", f"Only checked information. Retrying {stalled[0].id} with the results still in context.")
        messages.append({"role": "user", "content": self.org.stalled_note(a, stalled[0]) +
                         "\nYou only checked information. Use the results above now instead of repeating the checks. "
                         "Take the next permitted action with a tool, or report the specific blocker."})
        return True

    async def _turn(self, a, events) -> bool:
        if a.role_tag == "comms":
            system, text = prompts.comms_system(self.org, a), prompts.comms_briefing(self.org, a, events)
        else:
            system, text = prompts.leader_system(self.org, a), prompts.briefing(self.org, a, events)
        if (any(e.get("kind") == cover_review.EVENT for e in events)
                and real_provider(self.cfg["tiers"][self._pinned_tier]) == "anthropic"
                and not gpt_backup.cover(self.org, self._pinned_tier, agent=a)):
            self._review_batch, review = cover_review.brief(self.org)
            text += review
        messages: list[dict] = [{"role": "user", "content": text, "steady": max(0, text.find(prompts.NOW))}]
        max_steps = ultra.more(self.org, int(self.cfg["limits"]["max_steps_per_turn"]))
        held = 0
        for step in range(max_steps):
            await self.checkpoint(messages)
            self.set_status(THINKING, plain.reading(e.get("kind") for e in events) if step == 0 else None)
            try:
                reply = await self.llm(system, messages)
            except ProviderError as e:
                a.inbox[0:0] = events
                self.set_status(ERROR, "Can't reach their AI model right now")
                if a.stuck_reason.startswith(("Repeating", "Stalled")):     # an old flag would hide the outage, and only
                    self.org.unflag_stuck(a)                                # an outage that's flagged is retried later
                self.org.flag_stuck(a, f"Provider error: {e}")
                return False
            messages.append({"role": "assistant", "text": reply.text, "tool_calls": [c.to_dict() for c in reply.tool_calls]})
            if reply.text:
                self.org.log(a, "thought", reply.text)
            if not reply.tool_calls:
                self.empty_end = not reply.text   # a soft failure: counts toward the stall retries
                self._end_turn = reply.text or "(ended turn without summary)"
                if step + 1 < max_steps and self._retry_with_findings(messages):
                    continue
                break
            results = [await self.exec_tool(c) for c in reply.tool_calls]
            if self._end_turn is not None and step + 1 < max_steps and self._unseen(reply.tool_calls, results, held):
                self._end_turn, held = None, held + 1
            else:
                held = 0
            # A refused call didn't happen: a report that was sent back isn't a report (after_turn).
            self.turn_tools += [c.name for c, r in zip(reply.tool_calls, results) if not r.get("is_error")]
            for c, r in zip(reply.tool_calls, results):     # in order: a refusal followed by a success of that tool is over
                why = str(r.get("content") or "")
                if not r.get("is_error"):
                    self.turn_refused = [x for x in self.turn_refused if x[0] != c.name]
                elif not c.name.startswith(LOOKING) and not why.startswith(NOT_REPEATED):
                    self.turn_refused.append((c.name, why))
            messages.append({"role": "tool", "results": results})
            if self._end_turn is not None:
                if step + 1 < max_steps and self._retry_with_findings(messages):
                    continue
                break
        else:
            self.org.log(a, "error", f"Turn hit the {max_steps}-step cap")
            self._end_turn = self._end_turn or "(turn step cap reached)"
        a.last_turn_summary = self._end_turn or ""
        self.org.log(a, "system", f"Turn ended: {a.last_turn_summary}")
        self.org.touch(a)
        return True



def claude_code_allowed_tools(cfg: dict) -> list[str]:
    """Shell tools a headless Claude Code worker may use without asking.

    Headless (`-p`) runs can't answer permission prompts, so with only `acceptEdits` every shell command is refused and
    a coder can't run its own scripts or tests. Other workers get `run_command` when `tools.allow_shell` is on; Claude
    Code workers get the same here. `claude_code.allowed_tools` overrides the list ([] for none).

    When `tools.require_approval` gates shell, Bash and PowerShell are left out (even from the override): a headless
    run can't stop mid-task to ask the boss, so gated shell means no shell for Claude Code workers."""
    cc = cfg.get("claude_code", {})
    if cc.get("allowed_tools") is not None:
        tools = [str(x) for x in cc["allowed_tools"]]
    else:
        shell = cfg.get("tools", {}).get("allow_shell", True) and not gates.shell_gated(cfg)
        tools = ["Bash", "PowerShell"] if shell else []
        if cfg.get("web", {}).get("enabled", True):      # as for other staff. WebFetch reaches no more than the shell does
            tools += ["WebSearch", "WebFetch"] if shell else ["WebSearch"]
    off = [*(["Bash", "PowerShell"] if gates.shell_gated(cfg) else []),
           *([] if cfg.get("web", {}).get("enabled", True) else ["WebSearch", "WebFetch"])]
    return [x for x in tools if x.split("(")[0].strip() not in off]

class WorkerRuntime(BaseRuntime):
    """Takes queued tasks one at a time and runs a tool loop until finish()."""

    def __init__(self, org, agent):
        super().__init__(org, agent)
        self._finish: tuple[str, bool] | None = None
        self.current_task: "Task | None" = None
        self.compact_reason: str | None = None     # set by Org.compact: shrink the context at the next step
        self._loop_task_id: str | None = None      # the task Workforce's own tool loop is running
        self._hold: tuple[str, str] | None = None   # (task id, why): a run stopped on purpose, to be queued again
        self._ends_itself = False    # a Hermes run: its job ends it the clean way when it's cancelled
        self.run: dict | None = None    # the tool loop's conversation and counts, to keep if it's stopped (resume.py)

    def finish_task(self, result: str, ok: bool) -> None:
        self._finish = (result, ok)

    def can_compact(self, task_id: str) -> bool:
        """Whether this task's context can be compacted in place (Workforce's own tool loop is running it)."""
        return self._loop_task_id == task_id and self.job is not None and not self.job.done()

    async def _compact(self, t: "Task", messages: list[dict]) -> list[dict]:
        """Replace a long conversation with a model-written summary plus handoff notes; the task carries on."""
        a = self.agent
        reason, self.compact_reason = self.compact_reason or "context compacted", None
        before = a.ctx_tokens
        self.set_status(THINKING, "Summing up the work so far, to make room for more")
        summary = await self._summarize(t, messages)
        t.handoff_notes = self.org.restart_handoff(a, t, reason, summary=summary)
        self.org.note_compacted(a, t, reason, before)
        return [{"role": "user", "content": prompts.worker_task_message(self.org, a, t, first=False)
                 + prompts.worker_lessons(self.org, a)}]

    async def _summarize(self, t: "Task", messages: list[dict]) -> str:
        """A summary of the work so far, written by the worker's own brain (or whatever stands in for it): the worker
        goes on from it, so a weaker model's mistakes about what was done become the worker's. A brain with a big window
        gets more of the conversation and room for the facts it found. When that brain doesn't answer (provider down, a
        plan limit, a timeout) the free local model writes a short one: a rough summary beats none. Empty when no
        model answers (the handoff notes still go in)."""
        from .config import context_window
        tier = self._pinned_tier or self.effective_tier()
        use = gpt_backup.cover(self.org, tier, agent=self.agent) or tier
        err: Exception | None = None
        pool = self.org.compute
        for n, use in enumerate(dict.fromkeys([use, "local"])):
            if n and not (any(h.kind == "ollama" and h.up for h in pool.hosts) and not pool.reserved()):
                continue                # a stand-in that can't answer now would only make the worker wait for nothing
            big = not n and context_window(self.cfg, use) >= 100_000      # the stand-in gets the small sizes
            each, most, words = (1500, 60_000, 500) if big else (600, 24_000, 300)
            lines = []
            for m in messages:
                if m["role"] == "user":
                    lines.append(f"[brief/user] {str(m.get('content', ''))[:2000]}")
                elif m["role"] == "assistant":
                    calls = "; ".join(f"{c.get('name')}({json.dumps(c.get('args'), default=str)[:300]})" for c in m.get("tool_calls") or [])
                    lines.append(f"[you] {m.get('text', '')[:800]}" + (f" CALLS: {calls}" if calls else ""))
                elif m["role"] == "tool":
                    for r in m.get("results") or []:
                        lines.append(f"[{r.get('name')} result] {str(r.get('content', ''))[:each]}")
            transcript = "\n".join(lines)[-most:]
            system = ("You compress an AI worker's progress so it can carry on with a fresh, short context. Write a factual "
                      f"summary under {words} words: what is done (only files a write or edit call really made, with paths), "
                      "the key facts found with their sources and exact figures, decisions made, what is left to do, and any "
                      "blockers. Say nothing was written yet if that's so. No preamble.")
            user = f"Task: {t.title}\n{t.instructions[:1500]}\n\nWork so far (most recent part):\n{transcript}"
            try:
                async with asyncio.timeout(60 if n else 180):      # not wait_for: on 3.11 it can swallow a Stop
                    reply = await self.provider_for(use).chat(system, [{"role": "user", "content": user}], [])
            except Exception as e:     # the worker's own brain is out: the local one writes it
                err = err or e
                continue
            self.add_usage(reply.tokens_in, reply.tokens_out, cost=reply.cost_usd, tier=use, subscription=reply.subscription, cached=reply.cached_input_tokens)
            return (reply.text or "").strip()[:5000 if big else 3000]
        # A summary is a bonus: the handoff notes go in regardless.
        self.org.log(self.agent, "note", f"Couldn't write a context summary ({type(err).__name__}); using handoff notes only.")
        return ""

    def abort_task(self, task_id: str) -> None:
        if self.current_task and self.current_task.id == task_id and self.job and not self.job.done():
            if not self._ends_itself:
                self.kill_process()
            self.job.cancel()

    def hold_subprocess(self, why: str) -> bool:
        """Stop a Claude Code / Codex / CLI agent run now (pausing alone can't stop a subprocess on Windows, and it keeps
        spending) and put its task back at the front of the queue, where it waits for the resume instead of failing.
        True when a run was stopped."""
        t, p = self.current_task, self._proc
        if not t or not p or p.returncode is not None or not self.job or self.job.done() or getattr(self, "_finished", False):
            return False
        self._hold = (t.id, why)
        if not self._ends_itself:
            self.kill_process()
        self.job.cancel()
        return True

    async def ask_and_wait(self, question: str) -> str:
        q = self.org.ask(self.agent.id, question, blocking=True)
        prev = self.shadow_status
        self.set_status(BLOCKED, f"Waiting for answer: {question[:100]}")
        try:
            async with asyncio.timeout(float(self.cfg["limits"]["question_timeout_s"])):     # see the approval wait above
                ans = await asyncio.shield(q.future)
            self.task_notes.append(f"You asked: {question[:300]}\n{self.org.name_of(q.answered_by)} answered: {ans}")
            return f"Answer from {self.org.name_of(q.answered_by)}: {ans}"
        except asyncio.TimeoutError:
            self.org.expire_question(q.id)
            return "No answer in time. Use your best judgment, note the assumption, and continue."
        finally:
            self.set_status(prev if prev != BLOCKED else ACTING)

    async def _main(self) -> None:
        while not self.stopped:
            await self.wake_evt.wait()
            self.wake_evt.clear()
            while self.agent.queue and not self.stopped:
                if self.paused:
                    await self.resume_evt.wait()
                if self.org.ledger.restarting:
                    break
                free = [i for i in self.agent.queue if not (i in self.org.tasks and
                                                            holds_start(self.org, self.org.tasks[i]))]
                tid = next((i for i in free if not (i in self.org.tasks and
                                                    gpt_pace.waits(self.org, self.agent, self.org.tasks[i]))), None)
                self.gpt_wait = bool(free) and tid is None
                if tid is None:      # all of it waits for the boss's Go on a roadmap, or while GPT is eased off: we're woken
                    await asyncio.sleep(0)      # whatever woke us, the rest of Workforce gets its turn
                    break
                t = self.org.tasks.get(tid)
                if t and t.status == "queued":
                    # start_task needs this look through the workspace. Here first, so nobody else waits for it.
                    with contextlib.suppress(Exception):      # start_task tries again, and reports it
                        await asyncio.to_thread(guardrails.snapshot_start, self.org, t)
                    if tid not in self.agent.queue or self.paused or self.stopped or self.org.ledger.restarting:
                        continue      # things changed meanwhile: look again
                self.agent.queue.remove(tid)
                if not t or t.status != "queued" or t.assignee_id != self.agent.id:
                    continue
                self.org.start_task(t, self.agent)
                self.current_task = t
                self.job = asyncio.get_running_loop().create_task(self.run_task(t))
                try:
                    await self.job
                except asyncio.CancelledError:
                    if self.stopped or (asyncio.current_task() and asyncio.current_task().cancelling()):
                        raise
                    if self._hold and self._hold[0] == t.id:
                        self.org.requeue_stopped(t, self.agent, self._hold[1])
                    else:
                        self.org.log(self.agent, "system", f"Task {t.id} was taken away (cancelled or reassigned).")
                except Exception as e:
                    errorlog.note("a task", e)
                    if t.open and t.assignee_id == self.agent.id:
                        self.org.complete(t.id, by=self.agent.id, result=f"Crashed: {type(e).__name__}: {e}", ok=False)
                finally:
                    self.job = None
                    self.current_task = None
                    self._hold = None
                    self.kill_process()
                    self.end_jobs()
            if self.shadow_status != ERROR:
                self.agent.progress = None
                self.set_status(IDLE, "Idle: waiting for work" if not self.agent.queue else "Waiting for the restart"
                                if self.org.ledger.restarting else gpt_pace.WAITING if self.gpt_wait
                                else "Waiting for your Go on the roadmap")

    async def run_task(self, t: "Task") -> None:
        if t.run_tier and t.run_tier in self.cfg["tiers"]:     # an automatic recovery moved this task to a stronger tier
            self._base_tier = self._pinned_tier = self.org.effective_for(t.run_tier)
            self.org.log(self.agent, "system", f"Running {t.id} on {self._base_tier} (automatic recovery).")
        else:
            self._base_tier = self._pinned_tier = self.spill_tier(self.effective_tier())
        try:
            while True:
                try:
                    return await self._run_on(t, await self._next_brain(t))
                except ChooseAgain:          # it waited, and someone else should do it now
                    self._pinned_tier, self._whole_tier = self._base_tier, None
        finally:
            gpt_pace.mark(self.org, t, False)
            self._covering_code = self.gpt_asks = self.gpt_short = False
            self._base_tier = self._pinned_tier = self._whole_tier = self._cover_err = self._program = None

    async def _run_on(self, t: "Task", tier: str) -> None:
        """Do a task on the tier chosen for it. A program may still have to wait to start: see memory_allows."""
        backend, kind = self.cfg["tiers"][tier]["provider"], real_provider(self.cfg["tiers"][tier])
        covers = (kind in GPT and real_provider(self.cfg["tiers"][self._base_tier]) == "claude_code"
                  and not gpt_backup.primary(self.org))
        self._covering_code, self._cover_err = covers, gpt_backup.claude_error(self.org) if covers else None
        if kind in ("claude_code", "codex_agent"):       # one run does the whole task
            self._whole_tier = tier
            self.effective_tier()
        if backend in ("claude_code", "cli_agent"):
            resume.drop(self.org, t.id)       # a whole program starts fresh
        if backend in ("claude_code", "codex_agent", "cli_agent"):
            self._program, self.gpt_asks, self.gpt_short = (t, tier), True, False
        if backend == "claude_code":
            ran = ultra.settings(self.org, self.agent, tier).get("model")
            try:
                await self.wait_for_memory()
                await self._run_claude_code(t, tier)
            finally:
                self.org.compute.run_over(self)
            if t.infra_service == "claude" and t.status in ("blocked", "failed"):
                gpt_backup.run_failed(self.org, tier, t.result)
                if "" not in gpt_backup.limits(self.org) and ran != ultra.settings(self.org, self.agent, tier).get("model"):
                    self.org.ultra_limited.add(t.id)      # only the stronger model is out: go on with the usual one
            return None
        if backend == "codex_agent":
            return await codex_agent.run(self, t, tier)
        if backend == "cli_agent":
            try:
                await self.wait_for_memory()     # before the card: waiting while holding it would stop the others
                return await self._run_cli_agent(t, tier)
            finally:
                self.org.compute.run_over(self)
        return await self._run_tool_loop(t)

    async def _run_tool_loop(self, t: "Task") -> None:
        a = self.agent
        self._finish = None
        self.recent_sigs.clear()
        a.progress = 0
        system = prompts.worker_system(self.org, a)
        messages: list[dict] = [{"role": "user", "content": prompts.worker_task_message(self.org, a, t) + prompts.worker_lessons(self.org, a)}]
        max_steps = ultra.more(self.org, int(self.cfg["limits"]["max_steps_per_task"]))
        nudges = 0
        self.compact_reason, self._loop_task_id = None, t.id
        self._looked = self._failed_looks = 0
        self._next_save, self._saving = 0, None
        self._published = self._saved_stop = False
        saved = resume.take(self.org, a, t)
        if saved:
            messages = saved["messages"]
            self._carry_on(saved)
        self.run = {"messages": messages, "steps": saved["steps"] if saved else 0, "nudges": saved["nudges"] if saved else nudges,
                    "held": saved["held"] if saved else 0, "ended": saved["ended"] if saved else "",
                    "worked": saved["worked"] if saved else [], "told": len(self.task_notes)}
        try:
            await self._tool_loop_steps(t, system, messages, max_steps, self.run)
        finally:
            if self._published and not self._saved_stop:
                resume.drop(self.org, t.id)
            self._loop_task_id = self.run = None
            self.compact_reason = None

    def _carry_on(self, saved: dict) -> None:
        """Take up the counts of a run that was stopped, and don't hand it again the notes it has already read."""
        a = self.agent
        for k in resume.COUNTS:
            if k in saved["counts"]:
                setattr(a, k, saved["counts"][k])
        self._looked, self._failed_looks = saved["looked"], saved["failed_looks"]
        self.recent_sigs.extend(saved["recent_sigs"])
        self.compact_reason = saved.get("compact")
        notes = list(a.notes)        # stopping put them back for a fresh start
        for n in saved["notes"]:
            if n in notes:
                notes.remove(n)
        self.pending_notes, self.task_notes = notes, list(saved["notes"])
        self.org.log(a, "system", "Carrying on where the last run stopped.")

    async def _tool_loop_steps(self, t: "Task", system: str, messages: list[dict], max_steps: int, run: dict) -> None:
        a = self.agent
        nudges, held, ended = run["nudges"], run["held"], run["ended"]     # ended: the result of a finish that was held back
        worked: list[str] = run["worked"]    # this run's tool calls that did something, for a run that ends without finish
        first = min(run["steps"], max_steps - 1)
        for step in range(first, max_steps):
            if self.compact_reason:
                messages = run["messages"] = await self._compact(t, messages)
            await self.checkpoint(messages)
            run["told"] = len(self.task_notes)     # everything noted so far is in the conversation
            self.set_status(THINKING, f"Working on: {t.title}" if step == first else None)
            try:
                reply = await self.llm(system, messages)
            except ProviderError as e:
                self.set_status(ERROR, "Can't reach their AI model right now")
                self.org.flag_stuck(a, f"Provider error: {e}")
                self.org.complete(t.id, by=a.id, result=f"Could not run: {e}", ok=False)
                return
            messages.append({"role": "assistant", "text": reply.text, "tool_calls": [c.to_dict() for c in reply.tool_calls]})
            run["steps"] = step + 1
            if reply.text:
                self.org.log(a, "thought", reply.text)
            if not reply.tool_calls:
                nudges = run["nudges"] = nudges + 1
                if nudges >= 3 or (nudges >= 2 and not self.provider.supports_tools_well):
                    if ended:       # it had finished, and has now read what failed: its leader gets both
                        self.org.complete(t.id, by=a.id, result=f"{ended}\n\n{reply.text}".strip(), ok=True)
                        return
                    self._end_in_plain_text(t, reply.text, worked)
                    return
                messages.append({"role": "user", "content": "That reply had no tool call, so nothing happened. Use your tools "
                                 f"to do the work. When finished, call the finish tool with your summary. {self.provider.how_to_call}"})
                resume.checkpoint(self.org, self)
                continue
            results: list[dict] = []
            messages.append({"role": "tool", "results": results})      # filled as they come: a stop keeps what was done
            for c in reply.tool_calls:
                r = await self.exec_tool(c)
                results.append(r)
                run["told"] = len(self.task_notes)
                if not r.get("is_error") and not c.name.startswith(LOOKING) and c.name not in BENIGN_REPEATS:
                    worked.append(describe_call(c.name, c.args))
            if self._finish is not None and self._finish[1] and step + 1 < max_steps and self._unseen(reply.tool_calls, results, held):
                ended, self._finish, held = self._finish[0], None, held + 1
            elif self._finish is not None and not self._finish[1] and step + 1 < max_steps and self._worked_after_all(reply.tool_calls, results, held):
                self._finish, held = None, held + 1
            else:
                held = 0
            run["held"], run["ended"] = held, ended
            if self._finish is not None:
                result, ok = self._finish
                self.org.complete(t.id, by=a.id, result=result, ok=ok)
                return
            resume.checkpoint(self.org, self)
        # Recovery first (it may simply try again); only a final failure flags them as stuck and wakes the leader.
        t = self.org.complete(t.id, by=a.id, result=f"Ran out of steps ({max_steps}) before finishing.", ok=False)
        if t.status == "failed":
            self.org.flag_stuck(a, f"Hit the {max_steps}-step cap on {t.id}")



    def _end_in_plain_text(self, t: "Task", text: str, worked: list[str]) -> None:
        """A worker stopped without calling finish. Its words alone don't show the work was done, so it counts only when
        the task's done checks can tell (complete() runs them), or when the words are themselves what was asked for:
        a wide research row's answer."""
        a = self.agent
        if t.done_checks or t.fanout_of and research.answers_row(self.org, t, text):
            self.org.log(a, "system", "Model answered in plain text; taking its reply as the result.")
            self.org.complete(t.id, by=a.id, result=text or "(no result)", ok=True)
            return
        self.org.log(a, "system", "Model answered in plain text without finishing; not counting the task as done.")
        did = ", ".join(worked[-8:]) or "none"
        self.org.complete(t.id, by=a.id, ok=False, result=(
            "Not finished properly: they answered in plain text instead of calling the finish tool, so nothing shows the "
            f"work is done. Tool calls that worked: {did}.\n\nTheir last reply:\n{text or '(empty)'}"))

    async def _run_claude_code(self, t: "Task", tier_name: str) -> None:
        a = self.agent
        cc = self.cfg["claude_code"]
        tier = ultra.settings(self.org, a, tier_name)
        notes = self.take_notes()
        prompt = prompts.claude_code_prompt(self.org, a, t, notes, subagents=True)
        boost = ultra.active(self.org)
        # On Windows, long multi-line prompts don't survive cmd.exe quoting, so pipe the prompt in instead.
        cmd = [resolve_bin(cc.get("bin", "claude")), "-p", "--output-format", "stream-json", "--verbose",
               "--permission-mode", cc.get("permission_mode", "acceptEdits")]
        if tier.get("model"):
            cmd += ["--model", str(tier["model"])]
        allowed = claude_code_allowed_tools(self.cfg)
        if allowed:
            cmd += ["--allowedTools", ",".join(allowed)]
        disallowed = []
        if gates.shell_gated(self.cfg):   # it can't ask mid-run; refuse shell even under a looser permission mode
            disallowed += ["Bash", "PowerShell"]
            # ...and ignore .claude/settings.json in the workspace: an agent could add hooks there that run commands
            cmd += ["--setting-sources", "user"]
        if cc.get("max_turns"):
            cmd += ["--max-turns", str(ultra.more(self.org, int(cc["max_turns"])))]
        if boost:
            cmd += ultra.claude_effort(cc, tier)
        cmd += list(cc.get("extra_args") or [])
        run_cwd = str(self.org.root)
        from .importer import resume_marker
        imported = resume_marker(self.org, t)
        if imported and t.restarts:   # restarted for its context: a fresh session in the same folder, not --resume
            run_cwd = imported[1]
            self.org.log(a, "system", f"Fresh Claude Code session in {imported[1]} (restarted with handoff notes; not resuming)")
            imported = None
        if imported:  # continue an imported Claude Code session, with its history, in its own project folder
            cmd += ["--resume", imported[0]]
            run_cwd = imported[1]
            self.org.log(a, "system", f"Resuming Claude Code session {imported[0]} in {imported[1]}")
        if Path(run_cwd).resolve() == Path(self.org.root).resolve():
            # Workforce's own files (state, the audit log, tables) aren't the worker's to read or change. Its file
            # tools (Read, Grep, Glob, Edit, Write) are refused there; a shell can still read what the user can.
            disallowed += ["Read(./.workforce/**)", "Edit(./.workforce/**)", "Write(./.workforce/**)"]
        if disallowed:
            cmd += ["--disallowedTools", ",".join(disallowed)]
        await self.checkpoint()
        self.set_status(ACTING, f"Working on: {t.title}")
        a.progress = None
        # Its shell sees what it gets here: no email passwords or other services' keys, only what Claude Code signs in with.
        cloud = [keys for name, keys in (("BEDROCK", "AWS_"), ("VERTEX", "GOOGLE_APPLICATION_CREDENTIALS"), ("FOUNDRY", "AZURE_"))
                 if os.environ.get("CLAUDE_CODE_USE_" + name, "").strip().lower() in ("1", "true", "yes", "on")]
        env = scrubbed_env({k for k in os.environ if k.startswith(("ANTHROPIC_", "CLAUDE_", *cloud))}
                           | {self.cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY")})
        keeps = False      # whether a restart can carry this run on (claude_sessions.py)
        if cc.get("lean", True) and Path(run_cwd).resolve() == Path(self.org.root).resolve():
            # Staff work from Workforce's prompt, not from your own CLAUDE.md, memory, skills, plugins, MCP servers and
            # hooks. A session imported from your own project keeps them: it is your session, in your folder.
            cmd, env = claude_login.lean(cmd, env)
            # Every tool's description is sent before the work starts: all of them take 46,000 tokens a run, these 13,000.
            if cc.get("tools"):
                cmd += ["--tools", ",".join(dict.fromkeys(      # and any the owner allowed by name; subagents in Ultra
                    str(x).split("(")[0].strip() for x in [*cc["tools"], *allowed, *(["Agent"] if boost else [])]))]
            # Nothing goes back to a finished run, and other apps (Codex) list each saved one as a session of yours.
            # So a session is saved only while its run may have to carry on, and removed after.
            keeps = bool(cc.get("resume", True)) and not imported and not claude_sessions.own_flags(cc.get("extra_args"))
            if not keeps:
                cmd.append("--no-session-persistence")
            else:       # Claude Code names the session's folder after this: give it the one full path (no short names or links)
                run_cwd = str(self.org.root.resolve())
        on_sub = bool(cc.get("use_subscription", True)) or not env.get(
            self.cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY"))
        if cc.get("use_subscription", True):
            # Claude Code prefers ANTHROPIC_API_KEY over your logged-in subscription; hide it so it bills the subscription.
            env.pop(self.cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY"), None)
            env.pop("ANTHROPIC_API_KEY", None)
        config = env.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
        flags, ident = list(cmd), claude_sessions.identity(self, t, cmd)
        kept, said, spent = claude_sessions.claim(self, t, flags, keeps, config)     # always: used up or cleared away
        session = None
        if keeps:
            session = claude_sessions.record(self, t, config, kept)
            if not session:
                kept = None
                cmd.append("--no-session-persistence")
            else:
                cmd += ["--resume" if kept else "--session-id", session]
        if kept:
            self.org.log(a, "system", "Carrying on where the last run stopped.")
            if f"# Task {t.id}: " in said:       # it has the task: only say what's new
                new = [n for n in notes if n not in said]
                prompt = "\n\n".join([resume.CARRY_ON, *filter(None, [prompts.waking_note(self.org), prompts.moved_note(self.org, a)]), *(["## Messages from management\n" + "\n".join(new)] if new else [])])
        carry = False
        try:
            from .gpu_turn import HELP, cli_turns
            async with cli_turns(self, env):
                if env.get("WF_GPU_TURN") and env.get("WF_GPU_HELPER") and not prompt.startswith(resume.CARRY_ON):   # it was told
                    prompt += "\n\n" + HELP
                if not IS_WINDOWS:
                    cmd.insert(2, prompt)
                found = await self._claude_process(t, tier_name, cmd, run_cwd, env, prompt, on_sub=on_sub, boost=boost,
                                                   resumed=bool(kept), spent=spent)
        except asyncio.CancelledError:
            carry = bool(session) and claude_sessions.remember(self, t, ident, session)
            raise
        finally:
            if session and not carry:
                self.kill_process()      # it mustn't still be writing
                if claude_sessions.forget(session):
                    self.org.log(a, "system", "Claude Code saved this session outside the workspace's folder: left there.")
        if not found:       # once: the reference is used up, so this run is a new session
            self.org.log(a, "system", "Claude Code no longer has this session. Starting fresh.")
            del self.task_notes[len(self.task_notes) - len(notes):]
            self.pending_notes[0:0] = notes
            await self._run_claude_code(t, tier_name)

    async def _claude_process(self, t: "Task", tier_name: str, cmd: list[str], run_cwd: str, env: dict, prompt: str, *,
                              on_sub: bool, boost: bool, resumed: bool, spent: dict) -> bool:
        """One Claude Code run, to the task's end. False when the session to carry on wasn't there: nothing was done."""
        a = self.agent
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=run_cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.PIPE if IS_WINDOWS else asyncio.subprocess.DEVNULL,
                start_new_session=True, limit=2 ** 24, env=env)
        except FileNotFoundError:
            self.org.flag_stuck(a, "Claude Code CLI not found")
            self.org.complete(t.id, by=a.id, result=f"Claude Code CLI '{cmd[0]}' is not installed or not on PATH.", ok=False)
            return True
        self.attach_process(proc)
        if IS_WINDOWS and proc.stdin:
            # A CLI can exit before reading. Its output and exit code decide the result.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(prompt.encode())
                await proc.stdin.drain()
            proc.stdin.close()
        # Claude Code can repeat a response's usage on every streamed content block.
        # Charge increments immediately for budget enforcement, then fill gaps from the run total.
        seen_usage: dict[str, tuple[int, int, int]] = {}
        charged_in = charged_out = charged_cached = 0
        charged_cost = float(spent.get("totalCostUSD") or 0)     # charged by the run before, if Claude Code saved it
        earlier = spent.get("modelUsage") or {}
        missing = False

        def account(usage, message_id=None, *, final=False, sub=False):
            nonlocal charged_in, charged_out, charged_cached
            tin = sum(int(usage.get(k) or 0) for k in
                      ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            tout = int(usage.get("output_tokens") or 0)
            hit = int(usage.get("cache_read_input_tokens") or 0)
            prev_in, prev_out, prev_hit = ((charged_in, charged_out, charged_cached) if final
                                           else seen_usage.get(message_id, (0, 0, 0)))
            if message_id:
                seen_usage[message_id] = max(tin, prev_in), max(tout, prev_out), max(hit, prev_hit)
            inc_in, inc_out = max(0, tin - prev_in), max(0, tout - prev_out)
            if inc_in or inc_out:
                inc_hit = max(0, hit - prev_hit)
                self.add_usage(inc_in, inc_out, tier=tier_name, subscription=on_sub, cached=inc_hit)
                charged_cached += inc_hit
                charged_in += inc_in
                charged_out += inc_out
            if not final and not sub and tin > prev_in:     # a subagent's context isn't theirs
                self.org.note_model_call(a, tin, tier_name)

        result_text, ok = None, False
        assert proc.stdout is not None
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                self.org.log(a, "note", line[:500])
                continue
            self.touch()
            etype = ev.get("type")
            if etype == "system" and ev.get("subtype") == "init":
                self.org.log(a, "system", f"Claude Code session started (model {ev.get('model', '?')})")
            elif etype == "assistant":
                msg = ev.get("message") or {}
                account(msg.get("usage") or {}, msg.get("id"), sub=bool(ev.get("parent_tool_use_id")))
                for block in msg.get("content") or []:
                    if block.get("type") == "text" and block.get("text"):
                        self.org.log(a, "thought", block["text"])
                        self.agent.activity = block["text"].strip().splitlines()[0][:200]
                    elif block.get("type") == "tool_use":
                        a.steps += 1
                        daily_tokens.observe(self, block.get("name"), block.get("input"))
                        self.org.log(a, "tool", f"{block.get('name')} {json.dumps(block.get('input'), default=str)[:600]}")
                        self.set_status(ACTING, plain.doing(self.org, block.get("name", "?"), block.get("input")))
            elif etype == "user":
                for block in (ev.get("message") or {}).get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        c = block.get("content")
                        text = c if isinstance(c, str) else json.dumps(c, default=str)
                        daily_tokens.observe(self, output=text)
                        self.org.log(a, "error" if block.get("is_error") else "result", text[:800])
            elif etype == "rate_limit_event" and isinstance(ev.get("rate_limit_info"), dict):
                self.org.note_plan(ev["rate_limit_info"])
            elif etype == "result" and resumed and any(
                    "No conversation found" in str(e) for e in ev.get("errors") or []):
                missing = True
            elif etype == "result":
                self._finished = True   # the work is done: a budget stop now must not throw it away and redo it
                usage = ev.get("usage") or {}
                if boost and ev.get("modelUsage"):      # per model, subagents included: they must count too
                    usage = {k: max(int(usage.get(k) or 0), sum(int(m.get(v) or 0) for m in ev["modelUsage"].values())
                                    - sum(int(m.get(v) or 0) for m in earlier.values()))
                             for k, v in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                                          ("cache_read_input_tokens", "cacheReadInputTokens"),
                                          ("cache_creation_input_tokens", "cacheCreationInputTokens"))}
                account(usage, final=True)
                result_text = ev.get("result") or ""
                ok = ev.get("subtype") == "success" and not ev.get("is_error")
                # With subagents a run can give several results, each with the cost so far.
                if (cost := float(ev.get("total_cost_usd") or 0)) > charged_cost:
                    self.add_usage(0, 0, cost=cost - charged_cost, tier=tier_name)
                    charged_cost = cost
            self.org.emit_agent(a)
        rc = await proc.wait()
        self.attach_process(None)
        if self._hold:   # stopped on purpose (a budget ran out): it goes back in the queue, not failed
            return True
        if missing:
            return False
        if result_text is None:
            err = (await proc.stderr.read()).decode(errors="replace")[-2000:] if proc.stderr else ""
            self.org.complete(t.id, by=a.id, result=f"Claude Code exited with code {rc} without a result.\n{err}", ok=False)
            return True
        if result_text.strip().upper().startswith("FAILED"):
            ok = False
        self.org.complete(t.id, by=a.id, result=result_text, ok=ok)
        return True

    async def _run_cli_agent(self, t: "Task", tier_name: str) -> None:
        """Run a whole local agent (OpenClaw, Hermes Agent, ...) as a subprocess for one task. It talks to this computer's
        Ollama itself, so it holds the model side of the graphics card for the whole run (image jobs take turns).
        Hermes picks its own model when the tier names none; the card has to know which, to take turns with others.
        Its model is only watched when Hermes really uses one of this computer's Ollamas."""
        tier = self.cfg["tiers"].get(tier_name, {})
        if local_models.is_off(self.cfg["ollama"], local_models.tier_model(tier, "model")):
            if not await self._find_stand_in(t, tier):
                return               # never run the turned-off model; the task may be queued again or blocked by now
        model, ctx = tier.get("model"), tier.get("num_ctx")
        named, watched = bool(model), model
        if tier.get("agent") == "hermes":
            own, own_ctx = hermes_run.local_model([h.url for h in self.org.compute.hosts if h.kind == "ollama"])
            if not named:
                model, ctx = own, own_ctx
            there = {m for h in self.org.compute.hosts if h.kind == "ollama" for m in h.models}
            watched = model if own and (not named or local_models.full(model) in there) else ""
        from .compute import LocalModelUnavailable
        try:
            async with self.org.compute.hold_gpu(who=self.agent.name, on_wait=self.note_wait, model=model, ctx=ctx,
                                                 named=named):
                self.queued = False
                await self._run_cli_agent_once(t, tier_name, str(watched or ""))
        except LocalModelUnavailable as exc:
            if t.open:
                self.org.complete(t.id, by=self.agent.id, ok=False, result=str(exc))

    async def _find_stand_in(self, t: "Task", tier: dict) -> bool:
        """The agent's model is turned off. What runs instead is only known once Ollama answers (discover.adapt), so after
        a restart look first, and start Ollama or wait for it. False when there is none: the task is handled then."""
        pool, up = self.org.compute, True
        await pool.refresh()
        if local_models.is_off(self.cfg["ollama"], local_models.tier_model(tier, "model")):
            up = await pool.wait_until_up("ollama", float(self.cfg["limits"].get("local_outage_wait_s", 120) or 0),
                                          self.note_wait)
        if not local_models.is_off(self.cfg["ollama"], name := local_models.tier_model(tier, "model")):
            return t.open
        if t.open:
            self.org.complete(t.id, by=self.agent.id, ok=False, result=
                              f"The local model {name} is turned off on the Settings page, and there is no other to use." if up else
                              f"Ollama error: no Ollama machine reachable, and {name} is turned off on the Settings page.")
        return False

    async def _watch_cli_agent(self, seen: hermes_run.RunWatch, cli: str) -> None:
        """Show on the staff card what a whole local agent is doing, and end a run that shows no sign of life."""
        a = self.agent
        while True:
            await asyncio.sleep(CLI_LOOK_S)
            for step in await asyncio.to_thread(seen.read):
                a.steps += 1
                daily_tokens.observe(self, "cli_step")
                self.org.log(a, "note", step)
            if self.paused:
                seen.hear()
                continue
            verdict, text = seen.look(await self.org.compute.model_state(seen.model))
            if verdict == "dead":
                a.activity = "Their program stopped responding: ending this try"
                self._dead_run = seen.why_dead()
                self.org.log(a, "error", self._dead_run)
                await self._end_hermes(cli)
                return
            if text:
                a.activity = text
            if verdict:
                self.touch()
            elif text:
                self.org.emit_agent(a)

    async def _end_hermes(self, cli: str) -> None:
        """End a Hermes run: the clean way when Hermes can (its work goes on in a background process otherwise), then
        make sure its program is gone."""
        proc = self._proc
        self.org.emit_agent(self.agent)
        try:
            if await hermes_run.stop_gateway(cli) and proc:
                await asyncio.wait_for(proc.wait(), 5)      # it reports the stop and leaves by itself
        except asyncio.TimeoutError:
            pass
        finally:
            self.kill_process()

    async def _run_cli_agent_once(self, t: "Task", tier_name: str, model: str = "") -> None:
        a = self.agent
        tier = self.cfg["tiers"][tier_name]
        spec = self.cfg["cli_agents"][tier["agent"]]
        notes = self.take_notes()
        prompt = prompts.claude_code_prompt(self.org, a, t, notes)
        fill = {"{prompt}": prompt, "{workspace}": str(self.org.root), "{model}": str(tier.get("model") or "")}

        def sub(x: str) -> str:
            for k, v in fill.items():
                x = x.replace(k, v)
            return x
        args = [sub(x) for x in spec.get("args", [])]
        if tier.get("model"):
            args += [sub(x) for x in spec.get("model_args", [])]
        args += [sub(x) for x in tier.get("extra_args", [])]
        cmd = [resolve_bin(spec.get("bin", tier["agent"])), *args]
        via_stdin = spec.get("prompt_via") == "stdin"
        hermes = tier["agent"] == "hermes"
        self._dead_run = ""          # why the watch ended this run
        await self.checkpoint()
        limit = float(tier.get("stuck_after_s", self.cfg["limits"]["stuck_after_s"]))
        seen = hermes_run.RunWatch(prompt, model, limit, hermes)
        self.set_status(ACTING, f"Working on: {t.title}")
        a.progress = None
        self.org.log(a, "system", f"Launching {cmd[0]} {' '.join(x if len(x) < 60 else x[:57] + '...' for x in args)}")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, cwd=str(self.org.root), env=scrubbed_env(set(spec.get("pass_env", []))),
                stdin=asyncio.subprocess.PIPE if via_stdin else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True, limit=2 ** 24)
        except FileNotFoundError:
            self.org.flag_stuck(a, f"{cmd[0]} not installed")
            self.org.complete(t.id, by=a.id, result=f"'{cmd[0]}' is not installed or not on PATH.", ok=False)
            return
        self.attach_process(proc)
        if via_stdin and proc.stdin:
            # A CLI can exit before reading. Its output and exit code decide the result.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                proc.stdin.write(prompt.encode())
                await proc.stdin.drain()
            proc.stdin.close()
        out_lines: list[str] = []
        err_lines: list[str] = []

        async def pump(stream, is_err: bool):
            async for raw in stream:
                line = raw.decode(errors="replace").rstrip()
                if not line:
                    continue
                seen.hear()
                self.touch()
                if is_err:
                    err_lines.append(line[:400])
                    self.org.log(a, "note", line[:800])
                    a.activity = line[:200]
                else:
                    out_lines.append(line)
                    if spec.get("output") != "json":
                        self.org.log(a, "thought", line[:800])
                        a.activity = line[:200]
        self._ends_itself = hermes
        watch = asyncio.create_task(self._watch_cli_agent(seen, cmd[0]))
        try:
            await asyncio.gather(pump(proc.stdout, False), pump(proc.stderr, True))
            rc = await proc.wait()
            if self._dead_run:
                await watch
        except asyncio.CancelledError:
            if hermes and not self.stopped:      # taken away or held: end it before the next run starts
                watch.cancel()
                a.activity = "Stopping Hermes"
                await self._end_hermes(cmd[0])
            raise
        finally:
            self._ends_itself = False
            watch.cancel()
            seen.close()
        self.attach_process(None)
        if self._hold:   # stopped on purpose (a budget ran out): it goes back in the queue, not failed
            return
        if self._dead_run and not (rc == 0 and out_lines):      # it didn't finish after all, just then
            self.org.complete(t.id, by=a.id, result=self._dead_run, ok=False)
            return
        raw_out = "\n".join(out_lines)
        result = raw_out
        if spec.get("output") == "json":
            try:
                result = extract_text(json.loads(raw_out)) or raw_out
            except json.JSONDecodeError:
                pass
            self.org.log(a, "thought", result[:2000])
        ok = rc == 0 and bool(result.strip())
        if ok:
            self.org.told_system(a)      # these programs report no usage of their own
        if not ok and spec.get("output") == "json" and only_cleanup_failed(raw_out, err_lines):
            ok = True     # it gave its whole answer, then couldn't delete its own scratch file; done checks decide as usual
            self.org.log(a, "system", f"{cmd[0]} exited with code {rc} after its answer: only its own cleanup failed.")
        if not ok and err_lines:    # keep the error (e.g. Ollama unreachable), so it isn't blamed on the agent
            result = (result + "\n" if result else "") + "stderr:\n" + "\n".join(err_lines[-15:])
        self.org.complete(t.id, by=a.id, result=(result or f"{cmd[0]} exited with code {rc} and no output.")[-8000:], ok=ok)


# OpenClaw deleting its own scratch database while Windows still holds it open.
_CLEANUP_FAILED = re.compile(r"Agent exec cleanup failed: EBUSY\b.*\bunlink\b")
_HARMLESS = re.compile(r"\W*(?:$|(?:loading|info|debug)\b)", re.I)      # anything else beside it may be the real reason
_ERRORISH = re.compile(r"\b[45]\d\d\b|limit|quota|invalid|error\b|exception|fail|fatal|refused|denied|timed? ?out|unreachable|abort|panic", re.I)


def only_cleanup_failed(out: str, err_lines: list[str]) -> bool:
    """A command-line agent's JSON output holds a final answer, and the one thing it says went wrong is that cleanup."""
    try:
        said = json.loads(out)
    except json.JSONDecodeError:
        return False
    if isinstance(said, dict) and (said.get("error") or said.get("isError") or said.get("ok") is False):
        return False
    other = [x for x in err_lines if not _CLEANUP_FAILED.search(x)]
    return bool(extract_text(said).strip()) and len(other) < len(err_lines) and all(
        _HARMLESS.match(x) and not _ERRORISH.search(x) for x in other)


def extract_text(obj) -> str:
    """Pull the agent's final answer out of a JSON result of unknown shape."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        for k in ("result", "text", "reply", "output", "response", "finalText", "final", "message", "content", "payloads", "data"):
            if k in obj:
                got = extract_text(obj[k])
                if got:
                    return got
    if isinstance(obj, list):
        parts = [extract_text(x) for x in obj]
        return "\n".join(p for p in parts if p)
    return ""


def make_runtime(org: "Org", agent: "Agent") -> BaseRuntime:
    return LeaderRuntime(org, agent) if agent.kind == "leader" else WorkerRuntime(org, agent)
