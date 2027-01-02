"""The organization: who exists, who reports to whom, what work is where, and every HR action."""
from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from collections import deque
from pathlib import Path

from . import (budgets, checkins, cover_failures, cover_review, donechecks, gpt_backup, gpt_pace, gpt_plan, guardrails, history, infra, kickoff, lesson_history, model_picker, parked, pip,
               plain, plans, recovery, roadmaps)
from . import claude_sessions, daily_tokens, errorlog, resume, running, ultra
from .bus import LOG_NAME, EventBus
from .compute import ComputePool
from .fitting import fits, kind
from .secrets import redact
from .models import (ACTIVE_STATES, BLOCKED, ERROR, FIRED, IDLE, PAUSED, WAITING, Agent, Directive, FeedItem, LogEntry,
                     Question, Task, new_id, quoted, known)

TRIGGERED = 2       # lessons whose trigger words came up that go in however many others fit better
BROAD_LESSONS = 2   # lessons that go in though they don't fit the task, when there is room
TRIGGER_MIN = 3   # shortest lesson trigger word kept
STOPWORDS = {"the", "and", "for", "with", "a", "an", "of", "to", "in", "on", "it", "is", "are", "was", "be", "as", "at",
             "by", "or", "if", "this", "that", "these", "those", "from", "but", "not", "you", "your", "our", "we",
             "they", "their", "all", "any", "can", "will", "has", "have", "had", "its", "into", "out", "use", "new",
             "get", "make", "when", "then", "than", "also", "some", "each", "per", "via", "etc"}

NAMES = ["Ava", "Ben", "Cleo", "Dev", "Eli", "Faye", "Gus", "Hana", "Ivan", "Jade", "Kai", "Lena", "Milo", "Nia",
         "Omar", "Pia", "Quinn", "Rosa", "Sami", "Tess", "Uma", "Vik", "Wren", "Xena", "Yusuf", "Zoe", "Arlo", "Bea",
         "Cyrus", "Dana", "Ezra", "Flor", "Gale", "Hugo", "Iris", "Joel", "Kira", "Leo", "Maya", "Nico", "Odette",
         "Pax", "Rhea", "Soren", "Tara", "Vera", "Wade", "Yara", "Zane", "Alma", "Bruno", "Cora", "Dmitri", "Esme"]


WORKER_ONLY = {"claude_code", "codex_agent", "cli_agent"}   # whole-agent backends: they do tasks, they don't manage


from .models import NotAsked, OrgError  # noqa: E402,F401 - re-exported: org.OrgError is used everywhere


STATE_VERSION = 1      # of state.json and companies.json: raise it when older code would read them wrongly
NEWER = "These businesses were last opened with a newer Workforce. Update this one first."


def is_newer(file: Path) -> bool:
    """Saved by a later Workforce. A file that can't be read says nothing: that is handled where it's loaded."""
    try:
        version = json.loads(file.read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(version, int) and version > STATE_VERSION


class ClaudeLedger:
    """Claude API usage for the day, shared by every company on this computer (one account, one budget)."""

    WINDOWS = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}

    def __init__(self) -> None:
        self.pace: list[tuple[float, float, float]] = []   # (when, 5-hour percent, its reset) of the last hour (ultra.py)
        self.pace_rest: set[str] = set()     # the plan windows Ultra on automatic rests for (ultra.too_fast)
        self.restarting = False     # a restart is waiting for a good moment (restart.py): nobody starts anything new
        self.usage = {"day": time.strftime("%Y-%m-%d"), "tokens": 0, "cost_usd": 0.0}
        self.gpt_usage = {"day": self.usage["day"], "tokens": 0}   # GPT on the ChatGPT plan: kept apart from Claude's
        self.orgs: list["Org"] = []
        # The Claude subscription's own limits, as Claude Code last reported them (rate_limit_event). They cover
        # everything on the account (Claude Code, claude.ai, other apps), not just Workforce.
        self.plan: dict = {}
        self.gpt_plan: dict = {}        # the ChatGPT plan's limits, as Codex last reported them (gpt_plan.py)
        self.gpt_week: dict = {}        # the last of those that was believed, and whether GPT is eased off (gpt_pace.py)
        self.gpt_turns: tuple | None = None     # (when, which tasks GPT may start) while it is (gpt_pace.turns)
        self.claude_limit: dict = {}    # the plan's limit was hit: until when (gpt_backup.py)
        self.sub_log: list[list] = []   # [minute, tokens]: Workforce's own subscription use, last 7 days

    def log_sub(self, tokens: int, now: float | None = None) -> None:
        if tokens <= 0:
            return
        now = now or time.time()
        minute = int(now // 60 * 60)
        if self.sub_log and self.sub_log[-1][0] == minute:
            self.sub_log[-1][1] += tokens
        else:
            self.sub_log.append([minute, tokens])
        cutoff = now - self.WINDOWS["seven_day"]
        while self.sub_log and self.sub_log[0][0] < cutoff:
            self.sub_log.pop(0)

    def note_plan(self, info: dict, now: float | None = None) -> bool:
        """Take a rate_limit_info from Claude Code. True when it held a usable reading."""
        wins = dict(info.get("unifiedWindows") or {})
        if not wins and info.get("rateLimitType") and info.get("utilization") is not None:   # older single-window form
            wins[info["rateLimitType"]] = {"utilization": info["utilization"], "resetsAt": info.get("resetsAt"),
                                           "status": info.get("status")}
        got = {}
        for name, w in wins.items():
            if isinstance(w, dict) and w.get("utilization") is not None:
                got[name] = {"pct": round(float(w["utilization"]) * 100, 1), "resets_at": w.get("resetsAt"),
                             "status": w.get("status") or ""}
        if not got and not info.get("status"):
            return False
        windows = dict(self.plan.get("windows") or {})
        windows.update(got)
        self.plan = {"seen_at": now or time.time(), "status": info.get("status") or "", "windows": windows}
        return bool(got)

    def note_gpt_plan(self, snap: dict) -> bool:
        """Take a reading of the ChatGPT plan's limits from gpt_plan.parse. True when it held a usable one."""
        snap = gpt_plan.clean(snap)
        if not snap:
            return False
        self.gpt_plan = {"seen_at": snap["seen_at"] or time.time(), "windows": snap["windows"]}
        return True

    def gpt_plan_view(self, now: float | None = None) -> dict:
        """The ChatGPT plan's 5-hour and weekly use for the dashboard, in the Claude plan's shape. A window whose reset
        time has passed has no percentage: the old one is wrong and nobody knows the new one until Codex is asked again.
        Nor has any window once the reading is an hour old: they come every 10 minutes, so something is stopping them.
        `limited_until`: when the plan's limit stops stopping GPT (known even when no percentage ever was), or 0.
        Every dashboard load comes through here, so it reads the reading through gpt_plan.clean and can't raise."""
        from .providers.codex_login import limited_until
        now = now or time.time()
        until = limited_until()
        plan = gpt_plan.clean(self.gpt_plan)
        out: dict = {"seen_at": plan.get("seen_at"), "status": "rejected" if until else "", "limited_until": until,
                     "windows": {}}
        fresh = now - (plan.get("seen_at") or 0) < gpt_plan.STALE_S
        for name in self.WINDOWS:
            w = (plan.get("windows") or {}).get(name) or {}
            live = fresh and w.get("resets_at") and now < w["resets_at"]
            out["windows"][name] = {"pct": w["pct"], "resets_at": w["resets_at"]} if live else {"pct": None, "resets_at": None}
        return out

    def workforce_tokens(self, since: float) -> int:
        return sum(t for m, t in self.sub_log if m >= since - 60)

    def plan_view(self, now: float | None = None) -> dict:
        """The plan's 5-hour and weekly use plus Workforce's own share of each window, for the dashboard."""
        now = now or time.time()
        out: dict = {"seen_at": self.plan.get("seen_at"), "status": self.plan.get("status", ""), "windows": {}}
        for name, span in self.WINDOWS.items():
            w = (self.plan.get("windows") or {}).get(name)
            resets = (w or {}).get("resets_at")
            row: dict = {"pct": None, "resets_at": None, "status": ""}
            if w and resets and now < float(resets):
                row = {"pct": w["pct"], "resets_at": resets, "status": w.get("status", "")}
                start = float(resets) - span
            else:   # no reading, or that window has reset since (a new one began at the reset at the earliest)
                start = max(now - span, float(resets)) if resets else now - span
            row["workforce_tokens"] = self.workforce_tokens(start)
            out["windows"][name] = row
        return out

    def merge_saved_plan(self, plan: dict | None, sub_log: list | None) -> None:
        if plan and float(plan.get("seen_at") or 0) > float(self.plan.get("seen_at") or 0):
            self.plan = plan
        if sub_log and not self.sub_log:   # every company saves the same shared log: take the first one
            cutoff = time.time() - self.WINDOWS["seven_day"]
            self.sub_log = [[int(m), int(t)] for m, t in sub_log if m >= cutoff]

    def merge_saved_gpt_plan(self, plan: dict | None) -> None:
        """Every company saves the same shared reading: take the newest. Whatever a damaged state.json holds instead
        of one is left out (gpt_plan.clean), and one without a time is never newer."""
        plan = gpt_plan.clean(plan)
        if plan and (plan["seen_at"] or 0) > (self.gpt_plan.get("seen_at") or 0):
            self.gpt_plan = plan

    def merge_saved_gpt_week(self, week: dict | None) -> None:
        week = gpt_pace.clean(week)
        if week and week["seen_at"] > (self.gpt_week.get("seen_at") or 0):
            self.gpt_week = week

    def merge_saved(self, saved: dict | None, *, gpt: bool = False) -> None:
        """Companies save copies of one daily meter per provider. Keep the highest total, never sum copies."""
        if not isinstance(saved, dict) or saved.get("day") != time.strftime("%Y-%m-%d"):
            return
        current = self.gpt_usage if gpt else self.usage
        try:
            total = int(saved.get("tokens", 0))
            if total < 0 or (current["day"] == saved["day"] and total <= current["tokens"]):
                return
            usage = {"day": saved["day"], "tokens": total}
            if not gpt:
                usage["cost_usd"] = float(saved.get("cost_usd", 0.0))
        except (ValueError, TypeError, OverflowError):
            return
        hits = saved.get("cached_input_tokens")
        if type(hits) is int:
            usage["cached_input_tokens"] = min(total, max(0, hits))
        if gpt:
            self.gpt_usage = usage
        else:
            self.usage = usage


def _fit(text: str, most: int) -> str:
    """text, or its first `most` characters with a line that says the rest exists (never a silent cut)."""
    return text if len(text) <= most else text[:most] + "\n… (the rest is in the audit log)"


_MERGE = re.compile(r"\b(?:merg(?:e[sd]?|ing)|combin(?:e[sd]?|ing)|cover(?:s|ed|ing)?|includ(?:e[sd]?|ing)|supersed(?:e[sd]?|ing))\b", re.I)
_APART = re.compile(r"\b(?:separate(?:ly)?|apart|not|never|without|except|excluding|\w+n['’]t)\b", re.I)


def takes_along(text: str, directive_id: str) -> bool:
    """Does this brief say it does that other request's work too ("Merge with dr_x into one plan")? Only naming it, or
    keeping it apart, doesn't count: a real stall would be hidden."""
    for m in re.finditer(rf"\b{re.escape(directive_id)}\b", text):
        sentence = re.split(r"[.;!?]\s|\n", text[:m.start()])[-1]
        after = re.split(r"[.;!?](?:\s|$)|\n", text[m.end():])[0]
        if _MERGE.search(sentence) and not _APART.search(sentence + " " + after):
            return True
    return False


class Org:
    def __init__(self, cfg: dict, bus: EventBus | None = None, root: str | Path | None = None,
                 compute: ComputePool | None = None, ledger: ClaudeLedger | None = None,
                 company_id: str = "", company_name: str = ""):
        self.cfg = cfg
        self.company_id, self.company_name = company_id, company_name
        self.root = Path(root or cfg["workspace_root"])
        self.root.mkdir(parents=True, exist_ok=True)
        self.meta = self.root / ".workforce"
        self.meta.mkdir(exist_ok=True)
        self.bus = bus or EventBus(self.meta / LOG_NAME)
        if self.bus.logfile is None:
            self.bus.logfile = self.meta / LOG_NAME
        self.agents: dict[str, Agent] = {}
        self.runtimes: dict = {}
        self.daily_tokens = daily_tokens.fresh()
        self.tasks: dict[str, Task] = {}
        self.questions: dict[str, Question] = {}
        self.directives: dict[str, Directive] = {}
        self.routines: dict = {}             # recurring tasks (routines.py)
        self.boss_briefs: dict = {}          # regular briefings to the boss (boss_brief.py)
        self.always_allowed: set[tuple[str, str]] = set()   # (tool, action key) the boss approved for good
        self.answer_hooks: list = []         # fn(question) -> True when it handled the answer (inbox.py: email drafts)
        self.feed: deque[FeedItem] = deque(maxlen=1000)
        self.roadmaps: dict = {}             # the business's roadmaps and the boss's word on each (roadmaps.py)
        self.kickoff_next = False            # a new business: the boss's next directive is its kickoff (kickoff.py)
        self._dirty = False
        self.newer = False      # saved by a later Workforce: never written over
        self.agent_system: dict[str, str] = {}   # by staff id: the system they last worked on (prompts.moved_note)
        self._bg: list[asyncio.Task] = []
        self.started = False
        self.halted = False                  # the boss paused the whole business: nobody runs, nothing is scheduled
        self.brain_mode = "local" if cfg.get("local_only") else cfg.get("brain_mode", "auto")
        self.local_reason: str | None = "config" if self.brain_mode == "local" else ""   # why local mode is on
        self.ultra_auto = False              # ...switched by the pace of the Claude plan
        self.ultra = False                   # Ultra mode (ultra.py): many more tokens for faster, better work
        self.ultra_limited: set[str] = set() # tasks stopped by the limit of the stronger model Ultra gave them
        self.ultra_resting = False           # ...and the feed said it's resting, and hasn't said it's back
        self.cover_reviews = {}
        self.review_after = 0.0
        self.gpt_cover_said: dict = {}       # the feed said GPT covers for Claude, and hasn't said Claude is back yet
        self.claude_via: str | None = None   # how the Claude API tiers reach Claude: "api", "login" or None
        self.claude_key_missing = False      # ...and it's None although staff need it
        self.gpt_standin = False             # the feed said staff run on the ChatGPT plan because Claude isn't connected
        self._standin_unsettled = False      # ...Codex hasn't said yet whether it can
        self._claude_look = 0.0              # when to look for Claude again while GPT stands in
        # GPU machines and the Claude budget are shared when several companies run side by side.
        self.owns_compute = compute is None
        self._restarting: set[str] = set()     # agents with an automatic context restart scheduled
        self.compute = compute or ComputePool(cfg, on_change=lambda: self.bus.emit("compute", {"hosts": self.compute.status()}))
        if self.owns_compute:
            self.compute.on_alert = lambda text: self._feed("alert", text, from_id="system")
            self.compute.work_waiting = self.waits_for_pictures
        self.ledger = ledger or ClaudeLedger()
        self.ledger.orgs.append(self)
        self.history_on = False              # this folder has a git history Workforce saves (history.py)
        self.history_jobs: set = set()       # saves going on now
        self.history_said: set = set()       # history problems already in the feed
        self.lessons: list[dict] = []
        self.retired_lessons: set[str] = set()   # ids the boss retired: a memory clean-up undo never brings them back
        self.reverted_lessons: dict[str, float] = {}   # id -> when the boss reverted it: the clean-up waits 7 days
        self.lesson_history: dict | None = None  # per-lesson versions (.workforce/lesson_history.json, lesson_history.py)
        self.lesson_history_readonly = False     # the file couldn't be read this session: never write over it
        self.found_tools = None              # programs and skills staff tried, for all businesses (found_tools.py)
        self.shared = None                   # the Playbook all businesses read (shared_playbook.py); Companies sets it
        self.brain: list[dict] = []          # facts about the business every agent reads (brain.py)
        self.brain_declined: list[str] = []  # topics and facts the boss deleted: no leader saves them by itself again
        self.goals: list[dict] = []          # measurable business goals leaders steer by (goals.py)
        self.goal_proposals: dict = {}       # question id -> a goal a leader proposed, waiting for the boss
        self.eval_sets: list[dict] = []      # saved test cases per role, re-run on demand (evals.py)
        self.eval_proposals: dict = {}       # question id -> an eval case a leader proposed, waiting for the boss
        self.eval_runs: dict = {}            # set id -> its last runs (.workforce/eval_runs.json)
        self.eval_running: dict | None = None   # the one eval run going now, if any (not saved)
        self.eval_job = None                 # ...and its asyncio task, so it can be cancelled
        self.artifacts: list[dict] = []     # outputs agents wrote, for the Gallery (artifacts.py)
        self.chats: dict[str, dict] = {}     # agent id -> the boss's conversation with them (chat.py)
        self.chat_live: dict[str, dict] = {}     # ...what's going on in each right now (not saved)
        self.chat_wake = asyncio.Event()
        self._tables = None                  # records tables, one file each under .workforce/tables (tables.py)
        self._review_counts: dict[str, int] = {}
        self.company_budget: dict = {}       # tokens, cost_usd, period, state (budgets.py)

    @property
    def claude_usage(self) -> dict:
        return self.ledger.usage

    @claude_usage.setter
    def claude_usage(self, value: dict) -> None:
        self.ledger.usage = value

    # ------------------------------------------------------------------ lifecycle
    async def start(self, load: bool = True, halted: bool = False) -> None:
        """halted=True opens a paused business: everything can be read, answered and edited, but nothing runs."""
        self.halted = halted
        if is_newer(self.meta / "state.json"):      # --fresh too: it would be written over
            self.newer = True
            raise OrgError(NEWER)
        if load:
            self.load_state()
            resume.sweep(self)
            claude_sessions.sweep(self)
            from .brain import retire_gap_cards
            retire_gap_cards(self)
            if not self.cfg["hiring"].get("personal_names", False):
                self.use_title_names()
        try:
            roadmaps.begin(self)
        except OSError as e:
            self.log_watchdog_error("roadmap", e)
        try:
            from .chat import mirror_past
            mirror_past(self)
        except Exception as e:      # copies for reading: they never stop a business from opening
            self.log_watchdog_error("chat", e)
        await history.ensure(self)           # before anyone starts, so what's there now can be had back
        await self._ask_codex()
        for a in self.agents.values():
            if a.alive:
                self._spawn(a)
        self._check_claude_access()
        for rt in self.runtimes.values():
            if rt.agent.model_choice:
                rt.effective_tier()
        if not self.top_leaders():
            self.hire(kind="leader", tier=self.cfg["hiring"]["top_tier"], title="CEO",
                      specialty="Run the company: turn the boss's directives into departments and teams that deliver.",
                      parent_id=None, by="system")
        from .evals import seed_example
        seed_example(self)                   # only with evals.seed_example on and no eval sets yet
        cc = self.cfg.get("comms", {})
        if cc.get("enabled") and not self.comms_agent():
            self.hire(kind="leader", tier=cc.get("tier") or self.cfg["hiring"]["leader_tiers"][0], title=cc.get("title", "Chief of Staff"),
                      specialty="The boss's communications office: turn loose requests into clear briefs, route them, "
                                "and translate results back into plain, decision-ready summaries.",
                      parent_id=None, by="system", role_tag="comms")
        from . import inbox
        inbox.attach(self)                   # email drafts waiting on the boss; the watched inbox, when set up
        self._start_loops()
        self.started = True

    def _start_loops(self) -> None:
        loop = asyncio.get_running_loop()
        self._bg = [loop.create_task(self._saver())]   # always: answers and messages to a paused business are kept
        if not self.cfg.get("mock_mode") and self.owns_compute:
            self._bg.append(loop.create_task(self.compute.run_forever()))
        if self.halted:
            return
        self._bg.append(loop.create_task(self._watchdog()))
        from .routines import run_forever as run_routines
        self._bg.append(loop.create_task(run_routines(self)))
        from .boss_brief import run_forever as run_briefings
        self._bg.append(loop.create_task(run_briefings(self)))
        from .memory import run_forever as run_memory_cleanup
        self._bg.append(loop.create_task(run_memory_cleanup(self)))
        from . import inbox, scratch
        self._bg.append(loop.create_task(inbox.run_forever(self)))
        self._bg.append(loop.create_task(scratch.run_forever(self)))
        from .chat import run_forever as run_chats
        self._bg.append(loop.create_task(run_chats(self)))
        for t in self._bg:
            t.add_done_callback(self._loop_ended)

    def _loop_ended(self, t: asyncio.Task) -> None:
        """These run for as long as the business is open. One that crashes would otherwise say nothing."""
        if not t.cancelled() and t.exception():
            errorlog.note(f"{t.get_coro().__qualname__} stopped", t.exception())

    async def stop(self) -> None:
        for t in self._bg:
            t.cancel()
        await self._stop_staff()
        if self.history_jobs:
            await asyncio.wait(list(self.history_jobs))
        self.save_state()
        if self in self.ledger.orgs:
            self.ledger.orgs.remove(self)
        self.started = False

    async def _stop_staff(self) -> None:
        """Stop everyone now, programs they started included, and wait for their last step to unwind. What a leader
        was dealing with goes back in their inbox: it was taken out when the turn began, and would be lost."""
        again = (" (You were interrupted while dealing with this, so part of it may be done already: check your open "
                 "tasks before you repeat anything.)")
        busy = []
        for rt in list(self.runtimes.values()):
            if rt.agent.alive:
                rt.agent.inbox[0:0] = [e if str(e.get("text", "")).endswith(again) else
                                       {**e, "text": str(e.get("text", "")) + again} for e in rt.unfinished_events()]
                resume.save(self, rt)                 # before stop(), which cuts it off and ends its commands
                if rt.job and not rt.job.done():      # what a worker was told during the task, in case it starts over
                    rt.pending_notes[0:0] = rt.task_notes
            busy += [t for t in (rt.job, rt.main) if t and not t.done()]
            rt.stop()
        if busy:
            await asyncio.wait(busy, timeout=5)

    async def halt(self) -> None:
        """Pause the whole business: the same as quitting Workforce, for this business only. Nobody runs and nothing
        is scheduled, so it uses no Claude and no graphics card. Interrupted tasks go back in their owner's queue."""
        if self.halted:
            return
        self.halted = True
        for t in self._bg:
            t.cancel()
        from .memory import stop_now
        stop_now(self)                       # a memory clean-up started by hand
        await self._stop_staff()
        self._recover(resume.PAUSED_MID, "The boss paused the business, and has unpaused it.")
        for a in self.agents.values():
            if a.alive:
                if a.status != PAUSED:
                    a.activity = "Business paused"
                self._spawn(a)               # not started: whatever arrives now waits for the unpause
        self._feed("system", "Business paused. Nobody is working and nothing is scheduled until you unpause it.",
                   from_id="system")
        self.audit("human", "pause_business", "company")
        self._start_loops()
        self.save_state()

    def unhalt(self) -> None:
        """Carry on from where halt() stopped."""
        if not self.halted:
            return
        self.halted = False
        for t in self._bg:
            t.cancel()
        now = time.time()
        self.__dict__.pop("_question_waits", None)                # nor does it count as time the Chief of Staff
        self._idle_since = self._capacity_idle_since = None       # left a question waiting, or the team sat idle
        for a in self.agents.values():
            if a.alive:
                a.last_activity_ts = now     # the pause isn't time they spent stuck
                if a.activity == "Business paused":
                    a.activity = ""
        for rt in list(self.runtimes.values()):
            if rt.agent.alive:
                rt.start()
        self._start_loops()
        self._feed("system", "Business unpaused. Everyone is carrying on where they left off.", from_id="system")
        self.audit("human", "unpause_business", "company")
        self._dirty = True

    def _spawn(self, a: Agent) -> None:
        from .runtime import make_runtime
        rt = make_runtime(self, a)
        self.runtimes[a.id] = rt
        if not self.halted:
            rt.start()
        if a.status == PAUSED:
            rt.pause()

    # ------------------------------------------------------------------ queries
    def live(self, agent_id: str | None) -> Agent:
        a = self.agents.get(agent_id or "")
        if not a:
            raise OrgError(f"No such person: {agent_id}")
        if not a.alive:
            raise OrgError(f"{a.name} ({a.id}) has been fired.")
        return a

    def name_of(self, agent_id: str | None) -> str:
        if agent_id in (None, "", "human"):
            return "the boss"
        if agent_id == "system":
            return "the system"
        a = self.agents.get(agent_id)
        return f"{a.name} ({a.title})" if a else agent_id

    def top_leaders(self) -> list[Agent]:
        return [a for a in self.agents.values() if a.alive and a.parent_id is None and a.kind == "leader" and a.role_tag != "comms"]

    def comms_agent(self) -> Agent | None:
        return next((a for a in self.agents.values() if a.alive and a.role_tag == "comms"), None)

    def _is_comms(self, agent_id: str) -> bool:
        a = self.agents.get(agent_id)
        return bool(a and a.alive and a.role_tag == "comms")

    def reports(self, agent_id: str | None) -> list[Agent]:
        return [a for a in self.agents.values() if a.alive and a.parent_id == agent_id]

    def subtree(self, agent_id: str) -> list[Agent]:
        out, stack = [], [agent_id]
        while stack:
            for r in self.reports(stack.pop()):
                out.append(r)
                stack.append(r.id)
        return out

    def depth(self, a: Agent) -> int:
        d, cur, seen = 0, a, set()
        while cur.parent_id and cur.parent_id not in seen:
            seen.add(cur.parent_id)
            cur = self.agents[cur.parent_id]
            d += 1
        return d

    def subtree_height(self, agent_id: str) -> int:
        kids = self.reports(agent_id)
        return 0 if not kids else 1 + max(self.subtree_height(k.id) for k in kids)

    def is_above(self, boss_id: str, agent_id: str) -> bool:
        cur = self.agents.get(agent_id)
        seen = set()
        while cur and cur.parent_id and cur.parent_id not in seen:
            if cur.parent_id == boss_id:
                return True
            seen.add(cur.parent_id)
            cur = self.agents.get(cur.parent_id)
        return False

    def _authorize(self, by: str, target_id: str, direct: bool = False) -> None:
        if by in ("human", "system"):
            return
        t = self.agents.get(target_id)
        if direct:
            if not t or t.parent_id != by:
                raise OrgError(f"{self.name_of(target_id)} is not your direct report.")
        elif not self.is_above(by, target_id):
            raise OrgError(f"{self.name_of(target_id)} is not in your organization.")

    def has_open_work(self, a: Agent) -> bool:
        return any(t.open and (t.assignee_id == a.id or t.assigned_by == a.id) for t in self.tasks.values())

    def subtree_tokens(self, agent_id: str) -> int:
        a = self.agents[agent_id]
        return a.tokens_in + a.tokens_out + sum(x.tokens_in + x.tokens_out for x in self.all_descendants(agent_id))

    def all_descendants(self, agent_id: str) -> list[Agent]:
        """Includes fired people, for cost accounting."""
        out, stack = [], [agent_id]
        while stack:
            cur = stack.pop()
            for x in self.agents.values():
                if x.parent_id == cur:
                    out.append(x)
                    stack.append(x.id)
        return out

    def assistants(self, agent_id: str) -> list[Agent]:
        """The workers who assist this one (Agent.helps). They share that worker's leader."""
        return [a for a in self.agents.values() if a.alive and a.helps == agent_id]

    def _check_assist(self, mate: Agent, kind: str, role_tag: str, agent_id: str = "") -> None:
        """May this person become mate's assistant? agent_id: theirs, unless they're only being hired."""
        if mate.id == agent_id:
            raise OrgError(f"{mate.name} can't be their own assistant.")
        if kind != "worker":
            raise OrgError(f"Only a worker can be an assistant, so a leader can't go under {mate.name}, who is a worker.")
        if "temp" in (role_tag, mate.role_tag):
            raise OrgError("Temporary research staff can't be or have assistants.")
        if mate.helps:
            raise OrgError(f"{mate.name} is an assistant themselves, so they can't have one.")
        if agent_id and self.assistants(agent_id):
            raise OrgError(f"{self.agents[agent_id].name} has an assistant, so they can't become one.")

    def render_subtree(self, agent_id: str, indent: int = 0) -> str:
        kids = self.reports(agent_id)
        if not kids and indent == 0:
            return "(no one yet)"
        lines = []
        now = time.time()
        for k in sorted(kids, key=lambda x: x.hired_ts):
            t = self.tasks.get(k.current_task_id or "") if k.kind == "worker" else None
            open_assign = [x for x in self.tasks.values() if x.assignee_id == k.id and x.open]
            bits = [f"{'  ' * indent}- {k.name} ({k.id}) {k.title} [{k.kind}, {k.tier}] status={k.status}"]
            if k.helps and (mate := self.agents.get(k.helps)):
                bits.append(f"assists {mate.name} ({mate.id})")
            if k.role_tag == "temp":
                bits.append("temporary, for wide research: let go by itself when it's done")
            if k.stuck and k.stuck_infra:
                bits.append(f"HELD UP by {k.stuck_infra} (not their fault; resumes when it's back)")
            elif k.stuck:
                bits.append(f"STUCK: {k.stuck_reason}")
            if t:
                bits.append(f"on {t.id} \"{t.title}\" for {int(now - t.updated_ts)}s")
            elif open_assign:
                bits.append("assignments: " + ", ".join(f"{x.id} \"{x.title}\"" for x in open_assign[:3]))
            if k.queue:
                bits.append(f"queued: {len(k.queue)}")
            blocked = f", blocked by infrastructure {k.tasks_blocked}x (not their fault)" if k.tasks_blocked else ""
            bits.append(f"done {k.tasks_done}/failed {k.tasks_failed}, stuck {k.times_stuck}x{blocked}, {(k.tokens_in + k.tokens_out) // 1000}k tok used since hired (not context)")
            lines.append(" | ".join(bits))
            if k.kind == "leader":
                sub = self.render_subtree(k.id, indent + 1)
                if sub:
                    lines.append(sub)
        return "\n".join(lines)

    # ------------------------------------------------------------------ emit / log / usage
    def emit_agent(self, a: Agent) -> None:
        a.model_label = self.label_for(a)
        self.bus.emit("agent", a.to_dict())
        self._dirty = True

    def label_for(self, a: Agent) -> str:
        return model_picker.label(ultra.settings(self, a, a.effective_tier or a.tier))

    def _refresh_models(self) -> None:
        """Ultra's stronger models come and go (switched, resting, a limit): show what each person runs on now."""
        for a in self.agents.values():
            if a.alive and a.model_label != self.label_for(a):
                self.emit_agent(a)

    def emit_task(self, t: Task) -> None:
        self.bus.emit("task", t.to_dict())
        self._dirty = True

    def log(self, a: Agent, kind: str, text: str) -> None:
        e = LogEntry(time.time(), kind, redact(text[:4000]))
        a.log.append(e)
        self.bus.emit("log", {"agent_id": a.id, **e.to_dict()})

    def touch(self, a: Agent) -> None:
        a.last_activity_ts = time.time()
        if a.stuck and a.stuck_reason.startswith(("No activity", "Provider error")) and a.status != ERROR:
            self.unflag_stuck(a)
        self.emit_agent(a)

    def told_system(self, a: Agent) -> None:
        """Their brain answered, so it has read which system this is."""
        if self.agent_system.get(a.id) != (now := running.system()):
            self.agent_system[a.id] = now
            self._dirty = True

    def add_usage(self, a: Agent, tin: int, tout: int, cost: float = 0.0, paid: bool = False,
                  subscription: bool = False, gpt: bool = False, cached: int = 0) -> None:
        a.tokens_in += tin
        a.tokens_out += tout
        a.cost_usd += cost
        cur_task = self.tasks.get(a.current_task_id or "")
        if cur_task:
            cur_task.tokens += tin + tout
        daily_tokens.record(self, tin + tout, cur_task, a)
        self._plan_usage(tin, tout, cost, paid, subscription, gpt, cached)
        # team and company budgets: warn at 80%, pause the team and ask the boss at 100%
        budgets.note_usage(self, a, tin + tout, cost, paid)

    def add_claude_usage(self, tin: int, tout: int, cost: float = 0.0, paid: bool = False,
                         subscription: bool = False, gpt: bool = False, cached: int = 0) -> None:
        """A model call made for nobody in particular (an eval run): Claude's daily use, the subscription log and the
        company budget, but no agent's or team's counts."""
        self._plan_usage(tin, tout, cost, paid, subscription, gpt, cached)
        daily_tokens.record(self, tin + tout)
        budgets.note_company_usage(self, tin + tout, cost, paid)

    def _plan_usage(self, tin: int, tout: int, cost: float, paid: bool, subscription: bool, gpt: bool, cached: int = 0) -> None:
        """GPT's tokens never touch Claude's daily budget or plan meter; team and company budgets count both."""
        if not gpt:
            return self._claude_usage(tin, tout, cost, paid, subscription, cached)
        today = time.strftime("%Y-%m-%d")
        if self.ledger.gpt_usage["day"] != today:
            self.ledger.gpt_usage = {"day": today, "tokens": 0}
        # Cached input is already included in gross token budgets.
        usage = self.ledger.gpt_usage
        usage["tokens"] += tin + tout
        usage["cached_input_tokens"] = usage.get("cached_input_tokens", 0) + max(0, min(cached, tin + tout))
        for o in self.ledger.orgs:
            o.bus.emit("settings", o.settings())

    def _claude_usage(self, tin: int, tout: int, cost: float, paid: bool, subscription: bool, cached: int = 0) -> None:
        if subscription:
            self.ledger.log_sub(tin + tout)
        if paid:
            today = time.strftime("%Y-%m-%d")
            if self.claude_usage["day"] != today:
                self.claude_usage = {"day": today, "tokens": 0, "cost_usd": 0.0}
            self.claude_usage["tokens"] += tin + tout
            self.claude_usage["cached_input_tokens"] = self.claude_usage.get("cached_input_tokens", 0) + max(0, min(cached, tin))
            self.claude_usage["cost_usd"] += cost
            budget = int(self.cfg["limits"].get("claude_daily_token_budget") or 0)
            for o in self.ledger.orgs:   # the budget covers every company
                if budget and self.claude_usage["tokens"] >= budget and not o.local_only:
                    o.set_local_only(True, reason=f"Daily Claude budget of {budget:,} tokens reached")
                o.bus.emit("settings", o.settings())

    def _over_budget(self, agent_id: str | None):
        return budgets.over_budget(self, agent_id)

    def _feed(self, kind: str, text: str, from_id: str = "human", directive_id: str | None = None,
              question_id: str | None = None, images: list | None = None, pairs: list | None = None,
              lesson_id: str | None = None, stuck_id: str | None = None) -> FeedItem:
        f = FeedItem(new_id("fd"), kind, redact(text), from_id, directive_id, question_id,
                     images=list(images or []), pairs=list(pairs or []), lesson_id=lesson_id, stuck_id=stuck_id)
        self.feed.append(f)
        self.bus.emit("feed", f.to_dict())
        if kind in ("report", "briefing", "question"):
            from .chat import mirror_feed
            mirror_feed(self, f)
        self._dirty = True
        return f

    def _audit_who(self, ref_id: str | None) -> dict:
        if ref_id in (None, "", "human"):
            return {"id": "human", "name": "the boss"}
        if ref_id == "system":
            return {"id": "system", "name": "system"}
        if ref_id == "company":
            return {"id": "company", "name": self.company_name or "company"}
        if ref_id in self.agents:
            a = self.agents[ref_id]
            return {"id": a.id, "name": f"{a.name} ({a.title})"}
        thing = self.tasks.get(ref_id) or self.directives.get(ref_id) or self.questions.get(ref_id)
        goal = next((g for g in self.goals if g.get("id") == ref_id), None) if str(ref_id).startswith("gl_") else None
        if goal:
            return {"id": ref_id, "name": " ".join(str(goal.get("text") or ref_id).split())[:120]}
        if str(ref_id).startswith(("ev_", "ec_")):   # an eval set, or one of its cases
            for s in self.eval_sets:
                if s["id"] == ref_id:
                    return {"id": ref_id, "name": s["name"][:120]}
                c = next((c for c in s["cases"] if c["id"] == ref_id), None)
                if c:
                    return {"id": ref_id, "name": f"{s['name']}: {c['input']['title']}"[:120]}
        if str(ref_id).startswith("ls_"):            # a playbook lesson, live or not
            from .lesson_history import _book
            l = next((l for l in self.lessons if l.get("id") == ref_id), None)
            last = (_book(self).get(ref_id) or {}).get("versions", [None])[-1]
            src = l or last
            if src:
                return {"id": ref_id, "name": " ".join(f"[{src.get('topic') or 'general'}] {src.get('text', '')}".split())[:120]}
        if str(ref_id).startswith("tb_"):            # a records table
            from .tables import all_tables
            t = next((t for t in all_tables(self) if t["id"] == ref_id), None)
            if t:
                return {"id": ref_id, "name": t["name"][:120]}
        label = getattr(thing, "title", None) or getattr(thing, "text", None) or ref_id
        return {"id": ref_id, "name": " ".join(str(label).split())[:120]}

    def audit(self, actor_id: str | None, action: str, entity_id: str | None, detail: dict | None = None,
              task_id: str | None = None) -> None:
        """One line in .workforce/audit.jsonl: who did what to whom, and when. Secrets are redacted; a failed write
        never stops the action itself."""
        line = {"ts": round(time.time(), 3), "actor": self._audit_who(actor_id), "action": action,
                "entity": self._audit_who(entity_id), "detail": detail or {}, "task_id": task_id}
        try:
            with open(self.meta / "audit.jsonl", "a", encoding="utf-8") as f:
                f.write(redact(json.dumps(line, default=str)) + "\n")
        except OSError:
            pass

    def notify(self, target: str | None, ev: dict, wake: bool = True) -> None:
        """Deliver an event to an agent (leaders: inbox; workers: next-step note) or to the human feed."""
        ev = {"ts": time.time(), **ev}
        ev.pop("quiet", None)
        for_boss = ev.pop("plain", "")         # the boss's version of an alert: staff act on the exact one
        if not wake:
            ev["quiet"] = True    # sits unread until something else wakes them: not "work in progress" (_busy_inbox)
        if target in (None, "", "human", "system"):
            kind = {"question": "question", "alert": "alert", "task_done": "report", "task_failed": "alert"}.get(ev["kind"], "system")
            self._feed(kind, for_boss or ev["text"], from_id=ev.get("from", "system"),
                       question_id=ev.get("ref") if kind == "question" else None,
                       images=ev.get("images"), pairs=ev.get("pairs"), stuck_id=ev.get("ref") if for_boss else None)
            return
        a = self.agents.get(target)
        hops = 0
        while a and not a.alive and hops < 10:  # route to whoever took over
            a = self.agents.get(a.replaced_by or a.parent_id or "")
            hops += 1
        if not a or not a.alive:
            self._feed("system", ev["text"], from_id="system")
            return
        rt = self.runtimes.get(a.id)
        if a.kind == "worker":
            if rt:
                rt.pending_notes.append(ev["text"])
                self._dirty = True
            self.log(a, "note", ev["text"])
            return
        a.inbox.append(ev)
        self.emit_agent(a)
        if wake and rt:
            rt.wake()

    # ------------------------------------------------------------------ hiring
    def _title_name(self, title: str, skip: str | None = None) -> str:
        """A name that is just the job title, numbered when someone working here already has it."""
        base = " ".join((title or "Staff").split())[:40] or "Staff"
        used = {a.name for a in self.agents.values() if a.fired_ts is None and a.id != skip}
        if base not in used:
            return base
        n = 2
        while f"{base} {n}" in used:
            n += 1
        return f"{base} {n}"

    def use_title_names(self) -> dict[str, str]:
        """Rename everyone still working to their job title (personal names off). Returns {old: new}."""
        changed: dict[str, str] = {}
        for a in sorted((a for a in self.agents.values() if a.fired_ts is None), key=lambda a: a.hired_ts):
            if a.name == a.title or re.fullmatch(re.escape(" ".join(a.title.split())[:40]) + r"( \d+)?", a.name):
                continue
            new = self._title_name(a.title, skip=a.id)
            changed[a.name] = new
            a.name = new
        if changed:
            mapping = ", ".join(f"{o} → {n}" for o, n in changed.items())
            self._feed("system", f"Staff are now named by their job title: {mapping}.", from_id="system")
            for a in self.agents.values():
                if a.fired_ts is None and a.kind == "leader":
                    self.notify(a.id, {"kind": "system", "text": "Staff are now called by their job title instead of a "
                                       f"first name. Old names in your notebook map like this: {mapping}. Use the new "
                                       "names from now on (ids are unchanged)."}, wake=False)
            self._dirty = True
        return changed

    def _pick_name(self, preferred: str | None, title: str = "") -> str:
        if not self.cfg["hiring"].get("personal_names", False):
            return self._title_name(title)
        used = {a.name for a in self.agents.values()}
        if preferred and preferred not in used:
            return preferred[:24]
        pool = [n for n in NAMES if n not in used]
        if pool:
            return random.choice(pool)
        return f"{random.choice(NAMES)} {len(self.agents) + 1}"

    def hire(self, *, kind: str, tier: str | None, title: str, specialty: str, parent_id: str | None, by: str,
             name: str | None = None, replaces: str | None = None, enforce: bool = True, role_tag: str = "",
             quiet: bool = False) -> Agent:
        """quiet: no feed line (temporary research assistants, research.py; the fan-out posts one line for them all)."""
        h = self.cfg["hiring"]
        if kind not in ("leader", "worker"):
            raise OrgError("kind must be 'leader' or 'worker'")
        if not tier:
            tier = (h["leader_tiers"][0] if parent_id else h["top_tier"]) if kind == "leader" else h["worker_tiers"][0]
        if tier not in self.cfg["tiers"]:
            raise OrgError(f"Unknown tier '{tier}'. Options: {', '.join(self.cfg['tiers'])}")
        tcfg = self.cfg["tiers"][tier]
        if kind == "leader" and tcfg.get("real_provider", tcfg["provider"]) in WORKER_ONLY:
            raise OrgError(f"Tier '{tier}' (a whole agent) can only be used for workers.")
        from .config import GPT, real_provider, tier_available
        if not tier_available(self.cfg, tier):
            from .providers.codex_login import still_asking
            if real_provider(tcfg) not in GPT:
                raise OrgError(f"Tier '{tier}' needs the '{tcfg.get('agent')}' CLI, which isn't installed on this machine.")
            if by != "system" and not still_asking(self.cfg):   # system: a business set up on GPT starts signed out too
                raise OrgError(f"Tier '{tier}' needs OpenAI's Codex, installed and signed in with ChatGPT (Settings page).")
        agent_initiated = by not in ("human", "system")
        parent = self.live(parent_id) if parent_id else None
        mate = None
        if parent and parent.kind != "leader":      # under a worker: as their assistant, on their leader's team
            mate = parent
            self._check_assist(mate, kind, role_tag)
            if agent_initiated and enforce:
                self._authorize(by, mate.id)
            parent_id = mate.parent_id
            parent = self.live(parent_id) if parent_id else None
        if agent_initiated and enforce:
            allowed = (h["leader_tiers"] + [h["top_tier"]]) if kind == "leader" else h["worker_tiers"]
            if tier not in allowed:
                raise OrgError(f"Tier '{tier}' isn't allowed for a {kind}. Options: {', '.join(allowed)}")
            d = self.depth(parent) + 1 if parent else 0
            if d >= h["max_depth"]:
                raise OrgError(f"Max org depth {h['max_depth']} reached; hire workers or restructure.")
            if kind == "leader" and d + 1 >= h["max_depth"]:
                raise OrgError("A leader at that depth couldn't hire anyone. Hire a worker instead.")
            # Temporary research assistants (role_tag "temp", research.py) sit outside max_reports: they never use up
            # a leader's slots, and research.py caps them at its parallel limit instead.
            if parent and role_tag != "temp" and len([r for r in self.reports(parent.id) if r.role_tag != "temp"]) \
                    >= ultra.max_reports(self):
                raise OrgError(f"{parent.name} already has {ultra.max_reports(self)} direct reports. Use insert_layer, or fire someone.")
            over = self._over_budget(parent_id)
            if over:
                raise OrgError(f"Hiring frozen: {over.who()} is over its budget.")
        a = Agent(id=new_id("ag"), name=self._pick_name(name, title[:60]), kind=kind, title=title[:60], tier=tier,
                  provider=tcfg["provider"], model=str(tcfg.get("model", "")), specialty=specialty,
                  parent_id=parent_id, hired_by=by, replaces=replaces, role_tag=role_tag, helps=mate.id if mate else "")
        self.agents[a.id] = a
        self.log(a, "system", f"Hired by {self.name_of(by)} as {a.title} ({kind}, tier {tier}, {a.provider}:{a.model}). "
                              f"{('Charter: ' if kind == 'leader' else 'Specialty: ') + specialty}")
        self._spawn(a)
        self.runtimes[a.id].effective_tier()
        budgets.hold_if_stopped(self, a)
        self.emit_agent(a)
        if not quiet:
            where = (f" under {mate.name}, as their assistant" if mate
                     else f" under {parent.name}" if parent else " at the top level")
            self._feed("hr", f"{self.name_of(by)} hired {a.name} as {a.title} ({tier}){where}.", from_id=by)
        if mate and parent and agent_initiated and enforce and by != parent.id:
            self.notify(parent.id, {"kind": "system", "text": f"{self.name_of(by)} hired {a.name} ({a.title}) onto your "
                                                              f"team, as {mate.name}'s assistant."}, wake=False)
        self.audit(by, "hire", a.id, {"kind": kind, "title": a.title, "tier": tier, "parent_id": parent_id,
                                      "replaces": replaces, **({"assists": mate.id} if mate else {})})
        return a

    # ------------------------------------------------------------------ tasks
    def assign(self, *, by: str, assignee_id: str, title: str, instructions: str,
               parent_task_id: str | None = None, directive_id: str | None = None, done_checks=None,
               research_only: bool = False, straight: bool = False) -> Task:
        """straight: past the assignee's leader (to_maker)."""
        try:
            checks = donechecks.normalize(done_checks)
        except donechecks.CheckError as e:
            raise OrgError(str(e))
        assignee = self.live(assignee_id)
        if not straight:
            self._authorize(by, assignee.id, direct=True)
        given = (parent_task_id, directive_id)
        parent_task_id, directive_id = self.link_for(by, parent_task_id, directive_id)
        parent = self.tasks.get(parent_task_id or "")
        if given[0] and not given[1] and self._from_boss(parent):     # the boss's own task: not for a guessed directive
            directive_id = parent.directive_id
        research_only = bool(research_only or (parent and parent.research_only))
        for_d = self.directives.get(directive_id or "")
        if not (for_d is None and self._from_boss(parent)):
            kickoff.gate(self, by, for_d)    # a new business: the boss answers a few questions first
        if not straight:
            checkins.gate(self, by, for_d, research_only, parent)   # a check-in that's due: the boss chooses before more is built
        plans.gate_assign(self, by, for_d, research_only, parent)   # a big directive's plan waits for the boss's Go first
        roadmaps.gate(self, by, for_d, research_only, parent, f"{title}\n{instructions}")   # ...and so does a roadmap they haven't approved
        held = plans.waiting(self, for_d) or for_d is None and bool(plans.above(self, by)) or checkins.first_due(self, for_d)
        if research_only and held and not instructions.startswith("Research only"):
            instructions = ("Research only: read, search and report back what you find, with sources. Rough samples that show "
                            "an option are fine. Keep it short: about 10 searches and pages, the few facts that would change the "
                            "choice, then finish. Deeper research comes after the boss has chosen. Build, buy, send or publish nothing yet: the boss chooses first.\n\n" + instructions)
        t = Task(new_id("tk"), title[:120], instructions, assigned_by=by, parent_task_id=parent_task_id,
                 directive_id=directive_id, done_checks=checks, research_only=research_only)
        source = self.tasks.get(parent_task_id or "") or self.directives.get(directive_id or "")
        if source:
            t.chat_id = source.chat_id
        self.tasks[t.id] = t
        if by not in ("human", "system"):
            self.log(self.agents[by], "system", f"Assigned {t.id} \"{t.title}\" to {assignee.name}")
        self._deliver(t, assignee)
        return t

    def to_maker(self, by: str, what: str, agent_id: str = "", path: str = "", origin_id: str | None = None) -> Task:
        """The Chief of Staff gives a small change straight to the worker who made the thing, instead of sending it down
        through the CEO. Only for a short request of the boss's that needs no plan, and only to someone who has done
        work here. Their leader is told, not woken; the result comes back to the Chief of Staff."""
        if not self._is_comms(by):
            raise OrgError("Only the Chief of Staff can do this. Use assign_task.")
        if not (what or "").strip():
            raise OrgError("Say exactly what to change.")
        mine = [d for d in self.directives.values() if d.to_id == by and d.status == "open" and d.from_id == "human"]
        d = self.directives.get(origin_id or "") if origin_id else mine[0] if len(mine) == 1 else None
        if d not in mine:
            raise OrgError("Which of the boss's requests is this? Give origin_directive_id"
                           + (": " + ", ".join(f"{x.id} ({x.text[:60]})" for x in mine) if mine else "; none is open."))
        if d.plan_state or len(d.text.strip()) > plans.min_chars(self):
            raise OrgError(f"{d.id} is too big for this: send the CEO a brief with forward_directive.")
        if len(what.strip()) > plans.min_chars(self):     # the boss's words are short, but what is written here need not be
            raise OrgError("That's more than a small change: use forward_directive.")
        if path:
            from . import artifacts
            agent_id = getattr(artifacts._who_fixes(self, artifacts.find(self, path)["agent_id"]), "id", "")
        a = self.live(agent_id)
        if a.kind != "worker" or not any(t.assignee_id == a.id for t in self.tasks.values()):
            raise OrgError(f"{a.name} isn't a worker who has made something here. Use forward_directive.")
        if (again := next((x for x in self.tasks.values() if x.open and x.assigned_by == by and x.assignee_id == a.id
                           and x.directive_id == d.id), None)):
            raise OrgError(f"{a.name} already has this as {again.id}; wait for their result.")
        t = self.assign(by=by, assignee_id=a.id, title=what.strip().splitlines()[0][:80], directive_id=d.id, straight=True,
                        instructions=f"The boss asked for a small change to your work. In their own words:\n{d.text}\n\n"
                                     f"What {self.name_of(by)} takes it to mean:\n{what.strip()}\n\nChange only this, save it "
                                     "under the same path, and say in your result what you changed and where it is.")
        if a.parent_id and (up := self.agents.get(a.parent_id)) and up.alive:
            self.notify(up.id, {"kind": "fyi", "ref": t.id, "text":
                f"FYI, nothing to do: the boss asked for a small change, and {self.name_of(by)} gave it straight to {a.name} "
                f"as {t.id}: {what.strip()[:300]}"}, wake=False)
        return t

    def _from_boss(self, t: Task | None) -> bool:
        """Is this task part of one the boss handed out themself?"""
        seen = set()
        while t and t.id not in seen:
            if t.assigned_by == "human":
                return True
            seen.add(t.id)
            t = self.tasks.get(t.parent_task_id or "")
        return False

    def link_for(self, by: str, parent_task_id: str | None, directive_id: str | None) -> tuple[str | None, str | None]:
        """The assignment and the directive new work from `by` serves: as given, or worked out (their one open
        assignment; its directive; their one open directive)."""
        if by not in ("human", "system"):
            mine = [t for t in self.tasks.values() if t.assignee_id == by and t.open]
            if parent_task_id is None and len(mine) == 1:
                parent_task_id = mine[0].id
            if parent_task_id and parent_task_id not in self.tasks:
                raise OrgError(f"No task {parent_task_id}")
        if parent_task_id and not directive_id:
            directive_id = self.tasks[parent_task_id].directive_id
        if not directive_id and by not in ("human", "system"):
            ds = [d for d in self.directives.values() if d.to_id == by and d.status == "open"]
            if len(ds) == 1:
                directive_id = ds[0].id
            else:   # several open assignments, all for the same directive: that's the one
                served = {t.directive_id for t in self.tasks.values() if t.assignee_id == by and t.open}
                if len(served) == 1 and None not in served and not ds:
                    directive_id = served.pop()
        return parent_task_id, directive_id

    def _deliver(self, t: Task, a: Agent) -> None:
        t.assignee_id = a.id
        t.waiting_for = ""
        t.attempts.append(a.id)
        t.updated_ts = time.time()
        if a.kind == "worker":
            t.status = "queued"
            a.queue.append(t.id)
            self.log(a, "system", f"New task {t.id} \"{t.title}\" from {self.name_of(t.assigned_by)}")
            rt = self.runtimes.get(a.id)
            if rt:
                rt.wake()
        else:
            t.status = "in_progress"
            text = f"New assignment {t.id} \"{t.title}\" from {self.name_of(t.assigned_by)}:\n{t.instructions}"
            if t.handoff_notes:
                text += f"\n\nHandoff notes:\n{t.handoff_notes}"
            if t.done_checks:
                text += "\n\n" + donechecks.task_note(t)
            self.notify(a.id, {"kind": "assignment", "ref": t.id, "text": text})
        self.emit_task(t)
        self.emit_agent(a)

    def requeue_stopped(self, t: Task, a: Agent, why: str) -> None:
        """A worker's run was stopped on purpose (its budget ran out mid-run): the task goes back to the front of their
        queue and waits, instead of failing."""
        if not t.open or t.assignee_id != a.id:
            return
        t.status = "queued"
        t.updated_ts = time.time()
        t.handoff_notes = (t.handoff_notes + "\n\n" if t.handoff_notes else "") + \
            f"Your last run was stopped partway ({why}). Check the workspace for your partial work and continue."
        if a.current_task_id == t.id:
            a.current_task_id = None
        if t.id not in a.queue:
            a.queue.insert(0, t.id)
        self.log(a, "system", f"Stopped {t.id} \"{t.title}\" mid-run ({why}); it waits in the queue.")
        self.emit_task(t)
        self.emit_agent(a)
        self._dirty = True

    def start_task(self, t: Task, a: Agent) -> None:
        t.status = "in_progress"
        t.updated_ts = time.time()
        first = not t.first_started_ts      # only the first start after a long wait gets "check it isn't done already"
        if first:
            t.first_started_ts = t.updated_ts
        after = float(self.cfg["limits"].get("stale_task_s", 3600) or 0)
        t.stale_check = bool(first and after > 0 and t.updated_ts - t.created_ts >= after)
        a.current_task_id = t.id
        if self.runtimes.get(a.id):
            self.runtimes[a.id].task_notes = []
            from .chat import settle_notes
            settle_notes(self, a)      # a chat message meant for the task before this one isn't about this one
        a.progress = 0
        self._restarting.discard(a.id)
        a.task_steps = a.progress_step = 0
        a.progress_seen, a.runaway = 0, ""
        a.ctx_tokens, a.ctx_pct, a.ctx_alerted = 0, 0.0, False
        if a.kind == "worker":   # what the customer-facing files looked like before (guardrails: only blame what's added)
            try:
                guardrails.snapshot_start(self, t)
            except Exception as e:   # noqa: BLE001 - a snapshot problem never stops the work
                self._feed("alert", f"Guardrail snapshot for {t.id} failed: {type(e).__name__}: {e}", from_id="system")
        self.log(a, "system", f"Started {t.id} \"{t.title}\"")
        self.emit_task(t)
        self.emit_agent(a)

    def complete(self, task_id: str, *, by: str, result: str, ok: bool) -> Task:
        t = self.tasks.get(task_id)
        if not t:
            raise OrgError(f"No task {task_id}")
        if not t.open:
            raise OrgError(f"Task {task_id} is already {t.status}.")
        if by not in ("human", "system") and t.assignee_id != by:
            raise OrgError(f"Task {task_id} isn't assigned to you.")
        if by == t.assignee_id and not (t.fanout or t.fanout_of) and (w := parked.waits(result)):
            return parked.park(self, t, result, w)     # neither done nor failed: no checks, recovery or counts
        t.waiting_for = ""
        why = None if ok or t.fanout else infra.cause(result)   # a wide research parent's summary is never an outage
        if ok and by == t.assignee_id:
            failed = []
            if t.done_checks:   # definition of done: the files must really be there
                t.check_results = donechecks.run_all(self.root, t.done_checks)
                failed = [r for r in t.check_results if not r["ok"]]
            # Output guardrails: blocked words this task added to customer-facing files send it back, once (its own
            # one-time send-back, not counted against done_check_bounces). Warn findings, and anything that can't
            # be pinned on this task, go to the leader with the result.
            g_back, g_tell = self._guard_check(t)
            limit = int(self.cfg["limits"].get("done_check_bounces", 2))
            if g_back and not t.guard_bounced:
                t.guard_bounced = True
                t.check_results = [*(t.check_results if t.done_checks else []), *g_back]
                return self._bounce(t, result, failed + g_back, count=bool(failed) and t.bounces < limit)
            if failed and t.bounces < limit:
                return self._bounce(t, result, failed)
            if failed:   # sent back too often: it goes to the leader as a failure, with the reasons
                ok = False
                result = (f"Definition of done not met after {t.bounces} send-back(s). Failed checks:\n"
                          + "\n".join(guardrails.capped([f"- {r['label']}: {r['detail']}" for r in failed]))
                          + f"\n\nTheir report:\n{result}")
            left = g_back + g_tell
            if left or t.guard_bounced:   # the task card shows what's still there
                t.check_results = [*(t.check_results if t.done_checks else []), *left]
            if left:      # for the leader to decide: rewrite, or ask the boss for an exception
                head = ("Guardrail findings in text this task added (blocked ones were sent back once already)"
                        if g_back else "Guardrail notes on text this task added")
                result += (f"\n\n{head}; check them, or ask the boss for an exception:\n"
                           + "\n".join(guardrails.capped([f"- {r['label']}: {r['detail']}" for r in left])))
        if why and t.retries < int(self.cfg["limits"].get("infra_max_retries", 3)):
            return self._block(t, result, why)
        recovered, recovery_note = (False, "") if ok or why else \
            recovery.attempt(self, t, self.agents.get(t.assignee_id or ""), result, by)
        if recovered:      # sent round again (a retry, or a stronger tier) before waking the leader
            return t
        t.status = "done" if ok else "failed"
        t.result = result
        t.infra, t.infra_service = (why[1], why[0]) if why else ("", "")
        guardrails.forget(self, t.id)
        if self.found_tools and by == t.assignee_id:
            self.found_tools.note(self, result)
        t.updated_ts = time.time()
        a = self.agents.get(t.assignee_id or "")
        if not ok:
            cover_failures.note(self, t, a)
        history.later(self, t.title, a.name if a else history.NAME, t.id)
        if a:
            if a.current_task_id == t.id:
                a.current_task_id = None
            if t.id in a.queue:
                a.queue.remove(t.id)
            a.task_history.append(t.id)
            if ok:
                a.tasks_done += 1
            elif why:
                a.tasks_blocked += 1       # infrastructure, not the worker: not counted as a failure
            else:
                a.tasks_failed += 1
            self.log(a, "system", f"{'Completed' if ok else 'FAILED'} {t.id} \"{t.title}\"" + (f" ({why[1]})" if why else ""))
            self.emit_agent(a)
        self.emit_task(t)
        who = a.name if a else "Wide research" if t.fanout else "Someone"
        if a and a.parent_id and not t.fanout_of:   # wide research rows don't count toward performance reviews
            self._count_for_review(a.parent_id)
        note = (f"\n(Not {who}'s fault: {why[1]}, still after {t.retries} automatic retries. Don't fire or re-tier "
                f"them for it; check the service.)") if why else recovery_note
        if t.fanout_of:   # one row of a wide research: it goes into the merged table, not the leader's inbox
            from . import research
            research.child_closed(self, t)
        else:
            try:     # a roadmap this task wrote or changed goes to the boss; its leader describes it
                note += roadmaps.after_task(self, t)
            except Exception as e:   # noqa: BLE001 - never loses the result
                self.log_watchdog_error("roadmap", e)
            self.notify(t.assigned_by, {
                "kind": "task_done" if ok else "task_failed", "ref": t.id, "from": t.assignee_id or "system",
                "text": f"{who} {'completed' if ok else 'FAILED'} {t.id} \"{t.title}\":\n{result}{note}"})
        if ok and a and a.helps and not t.fanout_of and (mate := self.agents.get(a.helps)) and mate.alive:
            # A worker's note waits for their next step: it starts no task and interrupts nothing.
            said = " ".join(result.split())
            self.notify(mate.id, {"kind": "fyi", "ref": t.id, "from": a.id, "text":
                f"FYI, nothing to do: your assistant {a.name} finished {t.id} \"{t.title}\". Their report: "
                + (said[:400] + "…" if len(said) > 400 else said)}, wake=False)
        if ok:
            checkins.after_task(self, t)      # enough finished since the boss last chose something?
        # Their own chat gets the result. Work passed down inside the team doesn't: its leader reports on it in plain words.
        if t.chat_id and t.chat_id == t.assignee_id and by != "human":
            from .chat import mirror
            mirror(self, t.chat_id, f"task:{t.id}", result or f"{t.title}: {t.status}",
                   sender=t.assignee_id, task_id=t.id)
        if a and by != "human":
            pip.after_task(self, a, t, ok)
        return t

    def _guard_check(self, t: Task) -> tuple[list[dict], list[dict]]:
        """(send back, tell the leader): guardrail findings in what this task added. Never stops the task on its own
        error."""
        try:
            return guardrails.task_check(self, t)
        except Exception as e:   # noqa: BLE001 - a scan problem must not lose the work
            self._feed("alert", f"Guardrail check on {t.id} failed: {type(e).__name__}: {e}", from_id="system")
            return [], []

    def _bounce(self, t: Task, result: str, failed: list[dict], count: bool = True) -> Task:
        """The assignee said done but a done check failed: give the task straight back to them, with the reasons.
        count: False for the one-time guardrail send-back, which doesn't use up a done-check send-back."""
        if count:
            t.bounces += 1
        t.result = result
        t.updated_ts = time.time()
        n = donechecks.sent_back(t)
        reasons = "; ".join(guardrails.capped([f"{r['label']} ({r['detail']})" for r in failed]))
        what = " and ".join(x for x, on in (("its done checks failed", any(not r.get("guardrail") for r in failed)),
                                            ("guardrails found risky text", any(r.get("guardrail") for r in failed))) if on)
        a = self.agents.get(t.assignee_id or "")
        if a:
            if a.current_task_id == t.id:
                a.current_task_id = None
            if t.id in a.queue:
                a.queue.remove(t.id)
            self.log(a, "system", f"SENT BACK {t.id} \"{t.title}\" ({n}x): definition of done not met: {reasons}")
            if a.kind == "worker":
                t.status = "queued"
                a.queue.insert(0, t.id)
                rt = self.runtimes.get(a.id)
                if rt:
                    rt.wake()
            else:
                t.status = "in_progress"
                self.notify(a.id, {"kind": "assignment", "ref": t.id,
                                   "text": f"Your assignment {t.id} \"{t.title}\" isn't done yet.\n{donechecks.task_note(t)}"})
            self.emit_agent(a)
        self.emit_task(t)
        who = a.name if a else "Someone"
        if not t.fanout_of:   # a wide research row's send-back stays out of the leader's inbox
            self.notify(t.assigned_by, {"kind": "system", "ref": t.id, "from": t.assignee_id or "system",
                                        "text": f"{who} reported {t.id} \"{t.title}\" done, but {what}, so it went "
                                                f"back to them ({n}x): {reasons}"}, wake=False)
        return t

    # ------------------------------------------------------------------ infrastructure: blocked tasks and retries
    def _block(self, t: Task, result: str, why: tuple[str, str]) -> Task:
        """A task stopped by infrastructure (Ollama/ComfyUI down, the Claude rate limit): park it, don't count it against
        the worker, and retry it when the service is back."""
        t.status, t.result = "blocked", result
        t.infra_service, t.infra = why
        t.blocked_ts = t.updated_ts = time.time()
        a = self.agents.get(t.assignee_id or "")
        who = a.name if a else "Someone"
        if a:
            if a.current_task_id == t.id:
                a.current_task_id = None
            if t.id in a.queue:
                a.queue.remove(t.id)
            if t.id not in a.task_history:
                a.task_history.append(t.id)
            a.tasks_blocked += 1
            self.log(a, "system", f"BLOCKED {t.id} \"{t.title}\" by {why[1]}. Not counted against {a.name}; "
                                  f"Workforce retries it when it's back.")
            self.emit_agent(a)
        self.emit_task(t)
        text = (f"{who}'s task {t.id} \"{t.title}\" is blocked by {why[1]}. That's not {who}'s fault: don't fire, replace "
                f"or re-tier them for it. Workforce retries the task by itself when it's back.")
        # No new turn for the leader (that would spend Claude usage on something it can't fix); it's in their briefing.
        if not t.fanout_of:   # a wide research row waits inside its fan-out; the feed line below still says why
            self.notify(t.assigned_by, {"kind": "task_blocked", "ref": t.id, "from": t.assignee_id or "system",
                                        "text": text}, wake=False)
        self._feed("alert", text, from_id=t.assignee_id or "system")
        return t

    def _service_back(self, t: Task, now: float) -> bool:
        return self._svc_back(t.infra_service, t.blocked_ts, t.retries, now)

    def waits_for_pictures(self) -> bool:
        """Open work here that's blocked until ComfyUI is back (the pool then opens it: compute.revive_comfyui)."""
        return not self.halted and any(t.open and t.status == "blocked" and t.infra_service == "comfyui"
                                       for t in self.tasks.values())

    def _svc_back(self, service: str, blocked_ts: float, retries: int, now: float) -> bool:
        lim = self.cfg["limits"]
        wait = float(lim.get("infra_retry_s", 60)) * (retries + 1)
        if service in ("ollama", "comfyui"):
            if self.compute.reserved():
                return False                      # the boss reserved the GPU: local work waits until it ends
            hosts = [h for h in self.compute.hosts if h.kind == service]
            # Up again, as seen by a health check made after the task was blocked (or it's been a long while).
            return any(h.up and h.last_check > blocked_ts for h in hosts) or now - blocked_ts > 10 * wait
        if service == "claude":
            # The plan says when its limit resets: retry a minute after that, not on a guess.
            try:
                resets = [float(w["resets_at"]) for w in self.ledger.plan_view(now)["windows"].values()
                          if w.get("resets_at") and w.get("status") == "rejected" and float(w["resets_at"]) > now]
            except Exception as e:  # noqa: BLE001
                errorlog.note("reading the Claude plan limits", e)
                resets = []
            if resets:
                return False                      # still limited: wait for that window's reset, then the backoff below
            step = float(lim.get("infra_retry_claude_s", 600))
            return now - blocked_ts >= min(step * (retries + 1), 3 * step)   # every 10, 20, then 30 min at most
        if service == "gpt":
            from .providers.codex_login import limited_until
            return not limited_until() and now - blocked_ts >= wait
        return now - blocked_ts >= wait

    def retry_blocked(self, now: float | None = None) -> list[Task]:
        """Retry tasks blocked by infrastructure that is back up."""
        now = now or time.time()
        done = []
        for t in list(self.tasks.values()):
            if t.status != "blocked":
                continue
            if t.waiting_for:
                if parked.check(self, t, now):
                    done.append(t)
                continue
            a = self.agents.get(t.assignee_id or "")
            if t.needs_claude and t.infra_service == "claude" and a and a.alive and self.brain_mode != "local":
                if (gpt_backup.primary(self) or gpt_backup.missing(self)
                        or gpt_backup.limited_until(self, tier=t.run_tier or model_picker.route(self.cfg, a), agent=a)):
                    continue
            gpt = t.infra_service == "claude" and gpt_backup.picks_up(
                self, a, t.run_tier or model_picker.route(self.cfg, a) if a else "", t.id, t.result, t.blocked_ts, now)
            usual = t.id in self.ultra_limited
            if not gpt and not usual and not self._service_back(t, now):
                continue
            self.ultra_limited.discard(t.id)
            if not gpt:                           # GPT taking over isn't one of the retries Claude gets
                t.retries += 1
            t.handoff_notes = (t.handoff_notes + "\n\n" if t.handoff_notes else "") + \
                (f"The last attempt was stopped by {t.infra}, so GPT is covering." if gpt else
                 "The last attempt was stopped by the stronger model's own limit, so this one runs on your usual model." if usual else
                 f"Retry {t.retries}: the last attempt was stopped by {t.infra}, which is back now.") + \
                " Check the workspace for partial work."
            if a and a.alive:
                self.log(a, "system", f"Retrying {t.id}: " + ("GPT is covering for Claude." if gpt else f"{t.infra} is over."))
                self._deliver(t, a)
            else:
                t.status, t.assignee_id, t.updated_ts = "pending", None, now
                self.emit_task(t)
                self.notify(t.assigned_by, {"kind": "task_failed", "ref": t.id, "text":
                            f"{t.id} \"{t.title}\" can run again ({t.infra} is over), but nobody has it. Use reassign_task."})
            done.append(t)
        if not done:
            parked.nudge(self, now)
        return done

    def infra_excuse(self, a: Agent, reason: str = "") -> str:
        """Why firing or replacing `a` would be blaming them for infrastructure, or '' when it wouldn't."""
        said = infra.describe(reason)
        if said:
            return f"Your reason is {said}, which isn't {a.name}'s fault"
        now, causes, own = time.time(), [], False
        if a.stuck:
            if a.stuck_infra:
                causes.append(a.stuck_infra)
            else:
                own = True
        for tid in a.task_history[-5:]:
            t = self.tasks.get(tid)
            if t and t.assignee_id == a.id and t.status in ("failed", "blocked") and not t.waiting_for and now - t.updated_ts < 7200:
                if t.infra:
                    causes.append(t.infra)
                else:
                    own = True
        if causes and not own:
            return f"{a.name}'s failures were {causes[-1]}, not {a.name}"
        return ""

    def cancel_task(self, task_id: str, *, by: str, reason: str) -> None:
        t = self.tasks.get(task_id)
        if not t:
            raise OrgError(f"No task {task_id}")
        if not t.open:
            raise OrgError(f"Task {task_id} is already {t.status}.")
        if (by not in ("human", "system") and t.assigned_by != by and not (t.assignee_id and self.is_above(by, t.assignee_id))
                and not self._is_comms(by)):
            raise OrgError("You can only cancel tasks you assigned.")
        started = t.first_started_ts or t.status == "in_progress"
        t.status = "cancelled"
        t.result = f"Cancelled by {self.name_of(by)}: {reason}"
        t.updated_ts = time.time()
        guardrails.forget(self, t.id)
        self.emit_task(t)
        self.audit(by, "cancel_task", t.id, {"reason": reason, "assignee_id": t.assignee_id}, task_id=t.id)
        if by != t.assigned_by and self._is_comms(t.assigned_by):     # its request would otherwise stay open, unchased
            self.notify(t.assigned_by, {"kind": "task_failed", "ref": t.id, "text": f"{self.name_of(by)} cancelled {t.id} "
                        f"\"{t.title}\": {reason}. Give it to someone else with give_to_maker, or send the CEO a brief "
                        "with forward_directive, if the boss still wants it."})
        a = self.agents.get(t.assignee_id or "")
        if started:       # the save runs once their program has been stopped below
            history.later(self, t.title, a.name if a else history.NAME, t.id)
        if a and a.alive:
            if t.id in a.queue:
                a.queue.remove(t.id)
            if a.kind == "worker":
                rt = self.runtimes.get(a.id)
                if rt and a.current_task_id == t.id:
                    a.current_task_id = None
                    rt.abort_task(t.id)
            else:
                self.notify(a.id, {"kind": "message", "text": f"Your assignment {t.id} \"{t.title}\" was cancelled: {reason}"},
                            wake=False)
            self.emit_agent(a)
        for sub in [s for s in self.tasks.values() if (s.parent_task_id == t.id or s.fanout_of == t.id) and s.open]:
            self.cancel_task(sub.id, by="system", reason=f"Parent task {t.id} cancelled")
        if t.fanout or t.fanout_of:   # wide research: let its temporary staff go, or move on to the next item
            from . import research
            if t.fanout:
                research.cancelled(self, t)
            else:
                research.child_closed(self, t)

    def reassign(self, task_id: str, assignee_id: str, *, by: str) -> Task:
        t = self.tasks.get(task_id)
        if not t:
            raise OrgError(f"No task {task_id}")
        if t.status in ("done", "cancelled"):
            raise OrgError(f"Task {task_id} is {t.status}; assign a new task instead.")
        if by not in ("human", "system") and t.assigned_by != by and not (     # the leader reminded about a parked one
                t.status == "blocked" and t.waiting_for and t.assignee_id and self.is_above(by, t.assignee_id)):
            raise OrgError("You can only reassign tasks you assigned.")
        if t.fanout:
            raise OrgError(f"{task_id} is a wide research: it hands out its own items. Cancel it and start a new one instead.")
        new = self.live(assignee_id)
        if by not in ("human", "system"):
            self._authorize(by, new.id, direct=True)
        old = self.agents.get(t.assignee_id or "")
        if old and old.id == new.id and t.open and not t.waiting_for:     # parked: the same person can go on
            raise OrgError(f"{new.name} already has this task.")
        if old:
            t.handoff_notes = "\n\n".join(x for x in (parked.note(t), self._handoff(old, reason="task reassigned"),
                                                        t.handoff_notes) if x)
            if t.result and t.status == "failed":
                t.handoff_notes += f"\n\nPrevious attempt failed with:\n{quoted(t.result, 1500)}"
            if old.alive:
                if t.id in old.queue:
                    old.queue.remove(t.id)
                if old.kind == "worker" and old.current_task_id == t.id:
                    old.current_task_id = None
                    rt = self.runtimes.get(old.id)
                    if rt:
                        rt.abort_task(t.id)
                elif old.kind == "leader" and t.open and old.id != new.id:
                    self.notify(old.id, {"kind": "message", "text": f"Assignment {t.id} \"{t.title}\" was moved to {new.name}."}, wake=False)
                self.emit_agent(old)
        t.result, t.run_tier = "", ""      # a stronger tier picked by automatic recovery was for the old assignee
        t.bounces = 0   # a new person gets the full number of send-backs
        t.guard_bounced = False
        guardrails.forget(self, t.id)   # the new person is answerable from their own start, not the last person's
        self._deliver(t, new)
        self.audit(by, "reassign_task", t.id, {"before": old.id if old else None, "after": new.id}, task_id=t.id)
        return t

    # ------------------------------------------------------------------ firing & restructuring
    def _handoff(self, a: Agent, reason: str = "") -> str:
        lines = [f"From {a.name} ({a.title}, tier {a.tier}){' - ' + reason if reason else ''}. Their last actions:"]
        for e in list(a.log)[-25:]:
            if e.kind in ("tool", "thought", "note", "error"):
                lines.append(f"- [{e.kind}] {e.text[:240]}")
        if a.kind == "leader" and a.notebook:
            lines.append("Their notebook:\n" + a.notebook[:3000])
        return "\n".join(lines)

    def fire(self, agent_id: str, *, by: str, reason: str, replace: bool = False,
             new_tier: str | None = None, override_reason: str = "", quiet: bool = False) -> tuple[Agent, Agent | None]:
        """quiet: letting temporary staff go when their wide research is done (research.py): not a judgement on their
        work, so no infrastructure check, no alert to their leader and no feed line."""
        a = self.live(agent_id)
        if by == a.id:
            raise OrgError("You can't fire yourself.")
        self._authorize(by, a.id)
        if by != "human" and not quiet:   # the boss decides for themself; leaders and auto-replace are held to the rule
            excuse = self.infra_excuse(a, reason)
            if excuse and not override_reason.strip():
                raise OrgError(f"{excuse}: retry when it's back. Workforce retries blocked tasks by itself once the "
                               f"service is up. Don't fire, replace or re-tier people for infrastructure problems. If "
                               f"there's a real problem with {a.name}'s own work, call fire again with override_reason "
                               f"saying what it is.")
            if excuse:
                self._feed("hr", f"{self.name_of(by)} fired {a.name} despite infrastructure trouble ({excuse}). "
                                 f"Override reason: {override_reason.strip()}", from_id=by)
        rt = self.runtimes.pop(a.id, None)
        if rt:
            rt.stop()
        a.status = FIRED
        a.fired_ts = time.time()
        a.fire_reason = reason
        a.fired_by = by
        a.stuck = False
        # Assignments are re-delivered with the tasks; their questions are withdrawn below, so nothing's left to explain.
        unread = [e for e in a.inbox if e.get("kind") not in ("assignment", "ask_back")]
        a.inbox.clear()
        handoff = self._handoff(a, reason=f"fired: {reason}")
        own_work = [t for t in self.tasks.values() if t.assignee_id == a.id and t.open]
        a.queue = []
        a.current_task_id = None
        self.log(a, "system", f"FIRED by {self.name_of(by)}: {reason}")
        for q in self.questions.values():
            if q.from_id == a.id and q.status == "open":
                q.status = "cancelled"
                q.closed_ts = time.time()
                q.withdraw_reason = "The person who asked left the team."
                if q.future and not q.future.done():
                    q.future.cancel()
                self.bus.emit("question", q.to_dict())

        repl = None
        if replace:
            mate = self.agents.get(a.helps)      # an assistant's replacement assists the same person
            repl = self.hire(kind=a.kind, tier=new_tier or a.tier, title=a.title, specialty=a.specialty,
                             parent_id=mate.id if mate and mate.alive else a.parent_id, by=by, replaces=a.id, enforce=False, role_tag=a.role_tag)
            repl.notebook = a.notebook
            repl.boss_wrote_ts = a.boss_wrote_ts
            repl.guidance = pip.strip_block(a.guidance)    # their own coaching notes, not their improvement plan
            repl.token_budget, repl.budget_cost_usd, repl.budget_period = a.token_budget, a.budget_cost_usd, a.budget_period
            repl.budget_state, repl.budget_alerted, a.budget_state = a.budget_state, a.budget_alerted, {}
            budgets.hold_if_stopped(self, repl)
            a.replaced_by = repl.id
        heir = repl.id if repl else a.parent_id   # None means the top level

        begun = kickoff.begun(self)
        for d in self.directives.values():
            if d.to_id == a.id and d.status == "open":
                if heir:
                    d.to_id = heir
                elif self.top_leaders() and kickoff.waiting(self, d):    # or nobody could ask, and nothing could start
                    kickoff.hand_to(self, d, min(self.top_leaders(), key=lambda x: x.hired_ts))
                elif a.role_tag != "comms" and self.top_leaders():
                    d.to_id = sorted(self.top_leaders(), key=lambda x: x.hired_ts)[0].id
                elif self.top_leaders() and d.from_id == "human" and d.id not in begun:    # nobody briefed anyone on it yet
                    d.to_id = min(self.top_leaders(), key=lambda x: x.hired_ts).id
                    d.plan_state = "needed" if d.plan_state == "brief" else d.plan_state
                    if not kickoff.held(self, d):       # a held one is announced when the questions are answered
                        self.notify(d.to_id, {"kind": "directive", "ref": d.id, "text":
                                              f"Directive {d.id} from the boss ({a.name} left before passing it on):\n{d.text}"
                                              + (f"\nThe boss chooses the direction before anything is built. {checkins.HOW}" if checkins.first_due(self, d)
                                                 else "\nPlan first: submit_plan, then wait for the boss's Go before assigning work."
                                                 if d.plan_state == "needed" else "")})
                self.bus.emit("directive", d.to_dict())
        team = self.reports(a.id)
        for sub in team:
            sub.parent_id = heir
            self.log(sub, "system", f"Now reporting to {self.name_of(heir)} ({a.name} was fired).")
            self.emit_agent(sub)
        helpers = self.assistants(a.id)
        for x in helpers:
            x.helps = repl.id if repl else ""
            self.log(x, "system", f"Now assisting {repl.name} ({a.name} was fired)." if repl else
                                  f"No longer an assistant ({a.name} was fired).")
            self.emit_agent(x)
        if not repl:   # their budget goes with them: nobody stays paused by it, and its question to the boss closes
            budgets.owner_gone(self, a)
        for t in self.tasks.values():
            if t.assigned_by == a.id and t.open:
                t.assigned_by = heir or "human"
                self.emit_task(t)
        for q in self.questions.values():
            if q.to_id == a.id and q.status == "open":
                q.to_id = heir or "human"
                self.notify(q.to_id, {"kind": "question", "ref": q.id, "text": f"Question {q.id} from {self.name_of(q.from_id)}: {q.text}"},
                            wake=False)
                self.bus.emit("question", q.to_dict())
        if heir and heir in self.agents and self.agents[heir].kind == "leader":
            for ev in unread:
                self.notify(heir, ev)
        for t in own_work:
            t.handoff_notes = "\n\n".join(x for x in (parked.note(t), handoff) if x)
            t.waiting_for = ""     # it's in the notes now; whoever gets it starts over
            if repl:
                self._deliver(t, repl)
            elif self._is_comms(t.assigned_by):
                # The Chief of Staff can't reassign, and an open task would keep every stall check quiet: close it.
                t.status, t.result, t.updated_ts = "failed", f"{a.name} left before doing it.", time.time()
                self.emit_task(t)
                self.notify(t.assigned_by, {"kind": "task_failed", "ref": t.id, "from": a.id, "text":
                            f"{a.name} was let go before doing {t.id} \"{t.title}\". Give it to someone else with "
                            "give_to_maker, or send the CEO a brief with forward_directive."})
            else:
                t.status = "pending"
                t.assignee_id = None
                t.updated_ts = time.time()
                self.emit_task(t)
        self.emit_agent(a)

        msg = f"{a.name} ({a.title}) was fired by {self.name_of(by)}: {reason}."
        if repl:
            msg += f" Replacement: {repl.name} (id={repl.id}, tier {repl.tier}) took over their work"
            msg += f" and team of {len(team)}." if team else "."
            if a.kind == "leader":
                self.notify(repl.id, {"kind": "system", "text":
                    f"You were hired to replace {a.name}, who was fired for: {reason}. You inherit their notebook, team and "
                    f"open work. Review the briefing, check on your team, and get things moving."})
        else:
            if loose := [t for t in own_work if t.open]:
                msg += f" Their open tasks are now UNASSIGNED: {', '.join(t.id for t in loose)}. Use reassign_task."
            if team:
                msg += f" Their {len(team)} report(s) now report to {self.name_of(heir)}."
        if helpers:
            names = ", ".join(x.name for x in helpers)
            msg += (f" {names} now assist{'s' if len(helpers) == 1 else ''} {repl.name}." if repl else
                    f" {names} {'is' if len(helpers) == 1 else 'are'} no longer anyone's assistant and "
                    f"report{'s' if len(helpers) == 1 else ''} to {self.name_of(heir)} as before.")
        if a.parent_id and a.parent_id != by and not quiet:
            self.notify(a.parent_id, {"kind": "alert", "ref": a.id, "text": msg})
        elif a.parent_id is None or by == "human":
            pass
        if (not repl) and own_work and a.parent_id == by:
            # the firer gets the unassigned work back; it'll see it in its next briefing
            pass
        if not quiet:
            self._feed("hr", msg, from_id=by)
        self.audit(by, "fire", a.id, {"reason": reason, "replaced_by": repl.id if repl else None,
                                      "override_reason": override_reason or None, "open_tasks": [t.id for t in own_work]})
        return a, repl

    def insert_layer(self, over: list[str], *, title: str, specialty: str, tier: str | None, by: str,
                     name: str | None = None) -> Agent:
        if not over:
            raise OrgError("Name at least one person to put under the new leader.")
        people = [self.live(i) for i in over]
        for p in list(people):       # assistants go with the person they assist
            people += [x for x in self.assistants(p.id) if x.id not in [q.id for q in people]]
        over = [p.id for p in people]
        parents = {p.parent_id for p in people}
        if len(parents) != 1:
            raise OrgError("Everyone in 'over' must currently share the same boss.")
        parent_id = parents.pop()
        if by not in ("human", "system") and parent_id != by:
            raise OrgError("You can only insert a layer over your own direct reports.")
        if by not in ("human", "system"):
            base_depth = self.depth(self.agents[parent_id]) + 1 if parent_id else 0
            deepest = max(self.subtree_height(p.id) for p in people) + 1
            if base_depth + deepest + 1 > self.cfg["hiring"]["max_depth"]:
                raise OrgError("That would exceed the max org depth.")
        tier = tier or (self.cfg["hiring"]["leader_tiers"][0] if parent_id else self.cfg["hiring"]["top_tier"])
        new = self.hire(kind="leader", tier=tier, title=title, specialty=specialty, parent_id=parent_id, by=by,
                        name=name, enforce=False)
        for p in people:
            p.parent_id = new.id
            if p.helps not in over:      # moved away from the person they assisted
                p.helps = ""
            self.log(p, "system", f"Now reporting to {new.name} ({new.title}).")
            self.emit_agent(p)
        moved = [t for t in self.tasks.values() if t.open and t.assignee_id in over and t.assigned_by == parent_id
                 and not t.fanout_of]
        if moved and parent_id:
            umbrella = Task(new_id("tk"), f"Oversee: {title}", f"Oversee your team's open work and report up when it's all delivered:\n"
                            + "\n".join(f"- {t.id} \"{t.title}\" ({self.name_of(t.assignee_id)})" for t in moved),
                            assigned_by=parent_id, directive_id=moved[0].directive_id)
            self.tasks[umbrella.id] = umbrella
            for t in moved:
                t.assigned_by = new.id
                t.parent_task_id = umbrella.id
                self.emit_task(t)
            self._deliver(umbrella, new)
        else:
            self.notify(new.id, {"kind": "system", "text":
                f"You've been installed as {title}, leading: {', '.join(p.name + ' (' + p.title + ')' for p in people)}. "
                f"Charter: {specialty}. Get to know your team (team_status) and set direction."})
        if parent_id and by != parent_id:
            self.notify(parent_id, {"kind": "system", "text":
                f"{self.name_of(by)} restructured: {new.name} ({title}) now leads {', '.join(p.name for p in people)}, "
                f"reporting to you."}, wake=False)
        self._feed("hr", f"{self.name_of(by)} inserted {new.name} ({title}) over {', '.join(p.name for p in people)}.", from_id=by)
        self.audit(by, "insert_layer", new.id, {"title": title, "over": [p.id for p in people], "parent_id": parent_id})
        return new

    def move(self, agent_id: str, new_parent_id: str | None, *, by: str) -> None:
        a = self.live(agent_id)
        newp = self.live(new_parent_id) if new_parent_id else None
        mate = None
        if newp and newp.kind != "leader":      # under a worker: as their assistant, on their leader's team
            mate = newp
            self._check_assist(mate, a.kind, a.role_tag, a.id)
            if by not in ("human", "system"):
                self._authorize(by, mate.id)
            newp = self.live(mate.parent_id) if mate.parent_id else None
        if newp and (newp.id == a.id or self.is_above(a.id, newp.id)):
            raise OrgError("Can't move someone under their own team.")
        if by not in ("human", "system"):
            if newp is None:
                raise OrgError("Only the boss can create top-level positions.")
            self._authorize(by, a.id)
            if newp.id != by:
                self._authorize(by, newp.id)
            if self.depth(newp) + 1 + self.subtree_height(a.id) >= self.cfg["hiring"]["max_depth"]:
                raise OrgError("That would exceed the max org depth.")
        old, was = a.parent_id, self.agents.get(a.helps)
        a.parent_id = newp.id if newp else None
        a.helps = mate.id if mate else ""
        self.log(a, "system", f"Moved to report to {self.name_of(a.parent_id)}"
                              + (f", as {mate.name}'s assistant" if mate else "") + ".")
        self.emit_agent(a)
        helpers = self.assistants(a.id) if old != a.parent_id else []      # they go with the person they assist
        for x in helpers:
            x.parent_id = a.parent_id
            self.log(x, "system", f"Moved to report to {self.name_of(x.parent_id)}, with {a.name}.")
            self.emit_agent(x)
        role = (f" They're now {mate.name}'s assistant." if mate else
                f" They no longer assist {was.name}." if was else "")
        with_them = f" {', '.join(x.name for x in helpers)} went with them, as their assistant." if helpers else ""
        if newp and newp.id != by:
            if old != newp.id:
                self.notify(newp.id, {"kind": "system", "text": f"{a.name} ({a.title}) has been moved onto your team by "
                                                                f"{self.name_of(by)}.{role}{with_them}"})
            elif role:
                self.notify(newp.id, {"kind": "system", "text": f"{self.name_of(by)} moved {a.name}.{role}"}, wake=False)
        if old != a.parent_id and old and old != by and old in self.agents and self.agents[old].alive:
            self.notify(old, {"kind": "system", "text": f"{a.name} was moved off your team to {self.name_of(a.parent_id)}."
                                                        + with_them}, wake=False)
        boss = self.name_of(a.parent_id) if newp else "the top level"
        line = (f"{self.name_of(by)} moved {a.name} under {mate.name}, as their assistant." if mate else
                f"{self.name_of(by)} moved {a.name} under {boss}.{role}")
        self._feed("hr", line + with_them, from_id=by)
        self.audit(by, "move", a.id, {"before": old, "after": a.parent_id, **({"assists": mate.id} if mate else {})})

    def promote(self, agent_id: str, *, by: str, title: str, tier: str | None = None) -> Agent:
        a = self.live(agent_id)
        if a.kind != "worker":
            raise OrgError(f"{a.name} is already a leader.")
        if a.model_choice and self.whole_agent(a, model_picker.route(self.cfg, a)):
            raise OrgError("The boss chose a worker-only model. Ask them to change it before promotion.")
        self._authorize(by, a.id)
        if any(t.open and t.assignee_id == a.id for t in self.tasks.values()):
            raise OrgError(f"{a.name} has open tasks; wait until they're idle.")
        tier = tier or self.cfg["hiring"]["leader_tiers"][0]
        tc = self.cfg["tiers"].get(tier, {})
        if tc.get("real_provider", tc.get("provider")) in WORKER_ONLY:
            raise OrgError("Leaders can't use a whole-agent tier.")
        rt = self.runtimes.pop(a.id, None)
        if rt:
            rt.stop()
        before = {"kind": a.kind, "title": a.title, "tier": a.tier}
        helpers = self.assistants(a.id)
        a.kind, a.title, a.tier, a.helps = "leader", title, tier, ""
        a.provider = self.cfg["tiers"][tier]["provider"]
        a.model = str(self.cfg["tiers"][tier].get("model", ""))
        a.status = IDLE
        self.log(a, "system", f"Promoted by {self.name_of(by)} to {title} (tier {tier}).")
        self._spawn(a)
        self.emit_agent(a)
        for x in helpers:       # a leader has no assistants: theirs become ordinary reports
            x.parent_id, x.helps = a.id, ""
            self.log(x, "system", f"Now reporting to {a.name} ({title}).")
            self.emit_agent(x)
        now_reports = ""
        if helpers:
            names = ", ".join(x.name for x in helpers)
            now_reports = f" {names} now report{'s' if len(helpers) == 1 else ''} to them."
            self.notify(a.id, {"kind": "system", "text": f"{names}, who assisted you, now report"
                                                         f"{'s' if len(helpers) == 1 else ''} to you."}, wake=False)
            if a.parent_id and by != a.parent_id:
                self.notify(a.parent_id, {"kind": "system", "text":
                    f"{self.name_of(by)} promoted {a.name} to {title}.{now_reports}"}, wake=False)
        self._feed("hr", f"{self.name_of(by)} promoted {a.name} to {title}.{now_reports}", from_id=by)
        self.audit(by, "promote", a.id, {"before": before, "after": {"kind": "leader", "title": title, "tier": tier}})
        return a

    def set_budget(self, agent_id: str | None, tokens: int | None, by: str = "human", *,
                   cost_usd: float | None = None, period: str | None = None) -> dict:
        """A team budget (agent_id) or the company's (agent_id None). See budgets.py."""
        return budgets.set_budget(self, self.live(agent_id) if agent_id else None, tokens, cost_usd, period, by)

    def _check_claude_access(self) -> None:
        """How the Claude API tiers reach Claude: an API key, else your Claude subscription through a signed-in
        Claude Code. With neither, GPT stands in (gpt_backup.py), else warn and run locally instead of failing every
        call."""
        if self.cfg.get("mock_mode"):
            return
        from .config import real_provider
        from .providers import anthropic as anth
        from .providers.claude_login import route
        anth.configure(self.cfg)
        uses_api = any(real_provider(t) == "anthropic" for t in self.cfg["tiers"].values())
        if not uses_api:
            return
        self.claude_via = route(self.cfg)
        if self.claude_via:
            how = "your API key" if self.claude_via == "api" else "your Claude subscription (Claude Code sign-in)"
            self._claude_found(f"Claude is available through {how}")
            self.bus.emit("settings", self.settings())
            return
        self.claude_key_missing = True
        self._settle_without_claude(first=True)

    async def _ask_codex(self) -> None:
        """With no Claude, hear whether Codex is signed in before anyone starts: it decides where they run."""
        from .providers import anthropic as anth, codex_login
        from .providers.claude_login import route
        if self.cfg.get("mock_mode") or not codex_login.still_asking(self.cfg):
            return
        anth.configure(self.cfg)
        if not route(self.cfg):
            await asyncio.to_thread(codex_login.login_status, self.cfg)

    def _forced_local(self) -> bool:
        """Local mode that was only turned on because Claude couldn't be reached."""
        return self.local_only and "no claude api key" in (self.local_reason or "").lower()

    def _claude_found(self, reason: str) -> None:
        self.claude_key_missing = self._standin_unsettled = False
        if self._forced_local():
            self.set_brain_mode("auto", reason)
        if self.gpt_standin:
            self.gpt_standin, self._dirty = False, True
            if not self.local_only:
                self._feed("system", "Claude is connected, so your staff are back on it.", from_id="system")
            for rt in self.runtimes.values():
                rt.effective_tier()

    def _settle_without_claude(self, first: bool = False) -> None:
        """Claude is missing: GPT stands in when it can, else everyone runs locally. A Local mode you chose, or a budget
        set, stays. After the first look, only a change in what GPT can do moves anything."""
        ready = gpt_backup.can_stand_in(self)
        first = first or self._standin_unsettled
        self._standin_unsettled = ready is None
        if ready is None:
            return
        env = self.cfg.get("anthropic", {}).get("api_key_env", "ANTHROPIC_API_KEY")
        if ready:
            line = "Claude isn't connected, so your staff run on your ChatGPT plan."
            if self._forced_local():
                self.gpt_standin = True
                self.set_brain_mode("auto", "Claude isn't connected",
                                    say=f"{line} To keep them on local models, choose Local.")
            elif not self.local_only and not self.gpt_standin:
                self.gpt_standin = True
                self._feed("system", line, from_id="system")
            else:
                return
        elif first or self.gpt_standin:
            was, self.gpt_standin = self.gpt_standin, False
            if self.local_only:
                return  # Already running locally (saved from an earlier start, or chosen): nothing changes, so no alert.
            self.set_brain_mode("local", f"no Claude API key found in {env}", say=(
                "Claude isn't connected and GPT can't stand in for it now, so everyone runs on free models on this computer."
                if was else "Claude isn't connected, so everyone runs on free models on this computer. You can connect "
                            "Claude or ChatGPT in Setup."))
        else:
            return
        self._dirty = True
        for rt in self.runtimes.values():
            rt.effective_tier()
        self.bus.emit("settings", self.settings())

    def _watch_claude(self, now: float) -> None:
        """While Claude is missing: follow a ChatGPT sign-in or sign-out, and see once a minute whether Claude is back."""
        if self.cfg.get("mock_mode") or not self.claude_key_missing:
            return
        self._settle_without_claude()
        if now >= self._claude_look and gpt_backup.can_stand_in(self):
            self._claude_look = now + 60
            self._looking = asyncio.get_running_loop().create_task(self._look_for_claude())

    async def _look_for_claude(self) -> None:
        from .providers.claude_login import route
        try:
            if await asyncio.to_thread(route, self.cfg):     # may start a program: off the event loop
                self._check_claude_access()
        except Exception as e:  # noqa: BLE001
            errorlog.note("looking for Claude", e)

    # ------------------------------------------------------------------ settings: brain mode, Claude budget
    @property
    def local_only(self) -> bool:
        return self.brain_mode == "local"

    def effective_for(self, tier: str) -> str:
        """Which tier actually runs, given the brain mode."""
        from .config import resolve_cloud, resolve_local
        if self.brain_mode == "local":
            return resolve_local(self.cfg, tier) or tier
        if self.brain_mode == "cloud":
            return resolve_cloud(self.cfg, tier) or tier
        return tier

    def set_brain_mode(self, mode: str, reason: str = "Set by the boss", say: str = "") -> None:
        if mode not in ("auto", "local", "cloud"):
            raise OrgError("brain_mode must be auto, local or cloud")
        if mode == "cloud" and (self.claude_key_missing or gpt_backup.primary(self)) and not gpt_backup.can_stand_in(self):
            raise OrgError("Cloud mode needs a connected provider. Check GPT or Claude in Settings.")
        if self.brain_mode == mode:
            if mode == "local" and reason == "Set by the boss":     # now your own choice, not a forced one
                self.local_reason, self._dirty = reason, True
            return
        self.audit("human" if reason == "Set by the boss" else "system", "brain_mode", "company",
                   {"before": self.brain_mode, "after": mode, "reason": reason})
        self.brain_mode = mode
        self.local_reason = reason if mode == "local" else ""
        for rt in self.runtimes.values():
            rt.effective_tier()
        msg = {"local": f"LOCAL mode ({reason}): cloud roles now use their local fallbacks.",
               "cloud": f"CLOUD mode ({reason}): eligible local roles switch to cloud models through GPT or Claude.",
               "auto": f"AUTO mode ({reason}): each person runs on their own tier; leadership picks local when it's good enough."}[mode]
        msg = say or msg
        self._feed("alert" if mode == "local" and "budget" in reason.lower() else "system", msg, from_id="system")
        for top in self.top_leaders():
            self.notify(top.id, {"kind": "system", "text": msg}, wake=False)
        self.bus.emit("settings", self.settings())
        self._dirty = True

    def set_ultra(self, on: bool, auto: bool = False) -> None:
        """auto: Ultra by the pace of the Claude plan (ultra.too_fast), on while there's room."""
        on, auto = bool(on), bool(on and auto)
        if (self.ultra, self.ultra_auto) == (on, auto):
            return
        def name(o, by_pace): return "automatic" if o and by_pace else o
        self.audit("human", "ultra", "company", {"before": name(self.ultra, self.ultra_auto), "after": name(on, auto)})
        self.ultra_auto = auto
        why = ultra.why_resting(self) if on else ""
        self.ultra, self.ultra_resting = on, bool(why)
        if on:
            msg = ("Ultra mode on: stronger models, more work side by side, more people, second checks and harder thinking. "
                   "It uses many more tokens.")
            if auto:
                msg += " It's on automatic: it rests when the Claude plan would run out too early, and comes back when there's room."
            if self.local_only:
                msg += " It does nothing while Local mode is on."
            elif why:
                msg += f" It's resting for now: {why}"
        else:
            msg = "Ultra mode off: back to the normal way of working."
        self._feed("system", msg, from_id="system")
        for top in self.top_leaders():
            self.notify(top.id, {"kind": "system", "text": msg}, wake=False)
        self.bus.emit("settings", self.settings())
        self._refresh_models()
        self._dirty = True

    def check_ultra(self) -> None:
        """Say once when Ultra starts to rest, and once when it's back."""
        self._refresh_models()
        if not self.ultra or self.local_only:
            return
        why = ultra.why_resting(self)
        if bool(why) == self.ultra_resting:
            return
        self.ultra_resting = bool(why)
        self._feed("system", f"Ultra mode is resting: {why} Staff work the normal way until then." if why else
                   "Ultra mode is back on: staff use stronger models and extra effort again.", from_id="system")
        self.bus.emit("settings", self.settings())
        self._dirty = True

    def settings(self) -> dict:
        from .boss_brief import every as briefings_every
        return {"brain_mode": self.brain_mode, "briefings_every": briefings_every(self), "local_only": self.local_only, "claude_usage": dict(self.claude_usage),
                "ultra": ultra.status(self),
                "gpt_usage": dict(self.ledger.gpt_usage),
                "claude_key_missing": getattr(self, "claude_key_missing", False),
                "gpt_primary": gpt_backup.primary(self),
                "claude_via": getattr(self, "claude_via", None),   # "api" | "login" (Claude Code subscription) | None
                "claude_daily_token_budget": int(self.cfg["limits"].get("claude_daily_token_budget") or 0),
                "claude_plan": self.ledger.plan_view(),
                "gpt_plan": {**self.ledger.gpt_plan_view(), "on": self.gpt_plan_on(), "pace": gpt_pace.view(self)},
                "claude_plan_local_pct": float(self.cfg["limits"].get("claude_plan_local_pct") or 0),
                "company_budget": budgets.Budget(self, None).view() if budgets.Budget(self, None).active else None,
                "budget_counts_local": bool(self.cfg["limits"].get("budget_counts_local", False)),
                "detected_agents": self.cfg.get("detected_agents", {})}

    def set_local_only(self, on: bool, reason: str = "Set by the boss") -> None:
        if on:
            self.set_brain_mode("local", reason)
        elif self.brain_mode == "local":
            self.set_brain_mode("auto", reason)

    def note_plan(self, info: dict) -> None:
        """Claude Code reported the subscription's limits: show them, and go local past the 5-hour threshold."""
        if not self.ledger.note_plan(info):
            return
        ultra.note_pace(self.ledger, time.time())
        thr = float(self.cfg["limits"].get("claude_plan_local_pct") or 0)
        five = (self.ledger.plan.get("windows") or {}).get("five_hour") or {}
        for o in self.ledger.orgs:   # one account: the limit covers every company
            if thr and five.get("pct") is not None and five["pct"] >= thr and not o.local_only:
                o.set_local_only(True, reason=f"Claude plan's 5-hour use reached {five['pct']:.0f}% "
                                              f"(switch-to-local set at {thr:.0f}%)")
            o.check_ultra()
            o.bus.emit("settings", o.settings())
            o._dirty = True

    def note_gpt_plan(self, snap: dict) -> None:
        """Codex was asked for the ChatGPT plan's limits: keep what it reported and show the meter as it is now. With
        nothing reported (it couldn't say, or is signed out) the dashboards still hear, so a meter that should go, goes."""
        taken = self.ledger.note_gpt_plan(snap)
        reset = gpt_pace.note(self.ledger) if taken else ""
        for o in self.ledger.orgs:   # one ChatGPT account covers every company
            if reset and not o.halted:
                o._feed("system", reset, from_id="system")
            o.bus.emit("settings", o.settings())
            o._dirty = o._dirty or taken

    def gpt_plan_on(self) -> bool:
        """Is there a ChatGPT plan to show a meter for? Not with GPT switched off, in demo mode, or once Codex is known
        to be missing or signed out: a reading saved before that says nothing about now. Never waits."""
        from .providers import codex_login
        return codex_login.login_ready(self.cfg) or codex_login.still_asking(self.cfg)

    def set_plan_local_pct(self, pct: float) -> None:
        self.cfg["limits"]["claude_plan_local_pct"] = max(0.0, min(100.0, float(pct or 0)))
        for o in self.ledger.orgs:
            o.cfg["limits"]["claude_plan_local_pct"] = self.cfg["limits"]["claude_plan_local_pct"]
            o.bus.emit("settings", o.settings())
            o._dirty = True

    def set_claude_budget(self, tokens: int) -> None:
        before = int(self.cfg["limits"].get("claude_daily_token_budget") or 0)
        self.cfg["limits"]["claude_daily_token_budget"] = max(0, int(tokens or 0))
        if before != self.cfg["limits"]["claude_daily_token_budget"]:
            self.audit("human", "claude_budget", "company",
                       {"before": before, "after": self.cfg["limits"]["claude_daily_token_budget"]})
        for o in self.ledger.orgs:
            o.bus.emit("settings", o.settings())
        self._dirty = True

    # ------------------------------------------------------------------ control
    def pause(self, agent_id: str, by: str = "human", reason: str = "") -> None:
        a = self.live(agent_id)
        rt = self.runtimes.get(a.id)
        if by == "human":
            budgets.forget_pause(self, a.id)
        if rt and not rt.paused:
            rt.pause()
            self.log(a, "system", "Paused by the boss." if by == "human" else f"Paused: {reason}.")
            self.audit(by, "pause", a.id, {"reason": reason} if reason else None)

    def resume(self, agent_id: str, by: str = "human", reason: str = "") -> None:
        a = self.live(agent_id)
        rt = self.runtimes.get(a.id)
        if not rt:
            return
        if by == "human":
            budgets.forget_pause(self, a.id)
        if rt.paused:
            rt.resume()
            self.log(a, "system", "Resumed by the boss." if by == "human" else f"Resumed: {reason}.")
            self.audit(by, "resume", a.id, {"reason": reason} if reason else None)
        else:
            # also acts as "retry" for an agent in error state
            if a.status == ERROR:
                self.audit(by, "retry", a.id)
                rt.set_status(IDLE, "Retrying")
                self.unflag_stuck(a)
            rt.wake()

    def message(self, by: str, to_id: str, text: str) -> None:
        a = self.live(to_id)
        # The Chief of Staff speaks for the boss, so it can write to any leader: it's who hears that one looks stuck.
        comms_to_leader = self._is_comms(by) and a.kind == "leader" and a.id != by    # never to itself: that wakes it again
        if by not in ("human", "system") and not comms_to_leader:
            self._authorize(by, a.id)
        sender = "the boss (human owner)" if by == "human" else self.name_of(by)
        if by == "human":
            a.boss_wrote_ts = time.time()      # their reply goes to the boss (report_line)
        self.notify(a.id, {"kind": "message", "from": by, "text": f"Message from {sender}: {text}"})
        if comms_to_leader and a.parent_id:      # as forward_directive does: the leaders above it hear what it was told
            top = a
            while top.parent_id:
                top = self.agents[top.parent_id]
            if top.alive:
                self.notify(top.id, {"kind": "fyi", "text": f"FYI: {sender} wrote to {a.name} ({a.title}) in your "
                                                            f"organization: {text[:400]}"}, wake=False)

    def directive(self, text: str, to_id: str | None = None, by: str = "human", origin_id: str | None = None,
                  plan: bool = False, said: str = "", typed: bool = False) -> Directive:
        """said: the boss's own words, when `text` wraps them in more (a chat's summary). Whether it's big enough to
        need a plan goes by what they said, not by the wrapping. typed: `text` is exactly what the boss typed."""
        comms = self.comms_agent()
        if to_id:
            target = self.live(to_id)
        elif by == "human" and comms:
            target = comms
        else:
            tops = sorted(self.top_leaders(), key=lambda x: x.hired_ts)
            if not tops:
                raise OrgError("There's no top-level leader to receive directives. Hire one.")
            target = tops[0]
        if target.kind != "leader":
            raise OrgError("Directives go to leaders. Use a message for a worker.")
        d = Directive(new_id("dr"), text, target.id, from_id=by, origin_id=origin_id, plan_first=bool(plan and by == "human"),
                      typed=typed and by == "human")
        if origin_id and origin_id in self.directives:
            d.chat_id = self.directives[origin_id].chat_id
        opens = by == "human" and self.kickoff_next      # the first request of a new business
        d.kickoff = {"state": "ask"} if kickoff.starts(self, by) else {}
        if opens and not d.kickoff and checkins.on(self):      # options from research, before anything is built
            if kickoff._small_talk(text):
                self.kickoff_next = True                       # a "hi" isn't it
                opens = False
        if opens and checkins.on(self):
            d.checkin = {"first": True}
        held = kickoff.open_one(self) if by == "human" and not d.kickoff else None    # the first request still waits
        d.plan_state = plans.initial_state(self, said or text, by, d.plan_first, self.directives.get(origin_id or ""),
                                           to_comms=target.role_tag == "comms", first=bool(d.kickoff or held or d.checkin))
        self.directives[d.id] = d
        self.bus.emit("directive", d.to_dict())
        self.audit(by, "directive" if by == "human" else "brief", d.id,
                   {"to_id": target.id, "origin_id": origin_id, "text": text[:2000],
                    **({"plan": d.plan_state} if d.plan_state else {}), **({"kickoff": True} if d.kickoff else {})})
        if by == "human":
            self._feed("directive", text, from_id="human", directive_id=d.id)
        else:
            self._feed("brief", f"Brief for {target.name} ({target.title}):\n{text}", from_id=by, directive_id=d.id)
        if target.role_tag == "comms":
            msg = f"New message from the boss (directive {d.id}). Interpret it, then brief the organization:\n{text}"
        elif by != "human":
            msg = (f"Directive {d.id}: a brief from {self.name_of(by)} on the boss's behalf. When it's delivered, call "
                   f"report_to_boss with close_directive=true.\n{text}")
        else:
            prefix = "" if target.parent_id is None else "DIRECT ORDER from the boss (bypassing your chain of command). Report back with report_to_boss. "
            msg = f"{prefix}Directive {d.id} from the boss:\n{text}"
        if d.kickoff:
            msg = f"Directive {d.id} from the boss:\n{text}\n{kickoff.ASK}"
        elif checkins.first_due(self, d):
            msg += ("\nThe boss chooses the direction before anything is built. Send the brief now; its leader does the research "
                    "and brings them the options." if target.role_tag == "comms" else f"\nThe boss chooses the direction before anything is built. {checkins.HOW}")
        elif d.plan_state == "needed":
            msg += "\nPlan first: submit_plan, then wait for the boss's Go before assigning work."
        if held:
            msg += (f"\nNothing goes out yet: the boss hasn't answered the kickoff questions for {held.id}. If this belongs to "
                    "that work, put it in the same brief once they have, and close this one.")
        self.notify(target.id, {"kind": "directive", "ref": d.id, "text": msg})
        via_comms = by in self.agents and self.agents[by].role_tag == "comms"
        if target.parent_id and (by == "human" or via_comms):
            top = target
            while top.parent_id:
                top = self.agents[top.parent_id]
            if top.alive and top.id != target.id:
                if via_comms:
                    # The boss's word (often a go-ahead) skipped the CEO: say so, so it doesn't keep waiting for it.
                    self.notify(top.id, {"kind": "fyi", "ref": d.id, "text":
                        f"FYI: {self.name_of(by)} passed the boss's directive straight to {target.name} ({target.title}) "
                        f"in your organization as brief {d.id}. The boss has decided this; don't wait for approval on it. "
                        f"{target.name} reports on it to {self.name_of(by)}.\n{text[:600]}"})
                else:
                    self.notify(top.id, {"kind": "fyi", "text": f"FYI: the boss gave {target.name} ({target.title}) a direct order: {text[:400]}"}, wake=False)
        return d

    def forward_directive(self, by: str, brief: str, origin_id: str | None = None, to_id: str | None = None) -> Directive:
        a = self.live(by)
        if not origin_id:
            mine = [d for d in self.directives.values() if d.to_id == by and d.status == "open"]
            if len(mine) == 1:
                origin_id = mine[0].id
            elif any(d.plan_state == "brief" for d in mine):     # unsaid, the brief would go out without the plan the boss gets
                raise OrgError("Which directive is this brief for? Give origin_directive_id: "
                               + ", ".join(f"{d.id} ({d.text[:60]})" for d in mine))
        if origin_id and origin_id not in self.directives:
            raise OrgError(f"No directive {origin_id}")
        origin = self.directives.get(origin_id or "")
        kickoff.gate(self, by, origin)      # a new business: the boss's answers come before any brief
        d = self.directive(kickoff.with_answers(self, origin, brief), to_id=to_id, by=a.id, origin_id=origin_id)
        self.log(a, "system", f"Forwarded brief {d.id} to {self.name_of(d.to_id)}")
        return d

    # ------------------------------------------------------------------ questions & reports
    IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")

    def check_images(self, text: str = "", images=None, pairs=None) -> tuple[list[str], list[list[str]]]:
        """Pictures to show with a question or report: the paths given (each must be an image file inside this
        business's workspace) plus image paths named in the text that exist. Returns (images, pairs)."""
        from .tools.base import ToolError, safe_path

        def norm(rel: str) -> str:
            try:
                p = safe_path(self.root, str(rel))
            except ToolError as e:
                raise OrgError(str(e))
            if not p.is_file():
                raise OrgError(f"Image {rel} doesn't exist in the workspace.")
            if p.suffix.lower() not in self.IMAGE_EXT:
                raise OrgError(f"{rel} isn't an image ({', '.join(self.IMAGE_EXT)}).")
            return p.relative_to(self.root.resolve()).as_posix()
        if isinstance(images, str):
            images = [x.strip() for x in images.replace(";", ",").split(",") if x.strip()]
        out = [norm(x) for x in (images or [])]
        good_pairs = []
        for pr in pairs or []:
            if isinstance(pr, dict):
                pr = [pr.get("before"), pr.get("after")]
            if not isinstance(pr, (list, tuple)) or len(pr) != 2 or not all(pr):
                raise OrgError("Each pair is [before_path, after_path].")
            good_pairs.append([norm(pr[0]), norm(pr[1])])
        import re as _re
        for m in _re.findall(r"[\w./\\-]+\.(?:png|jpe?g|webp|gif|bmp)\b", text or "", flags=_re.I):
            try:
                out.append(norm(m[2:] if m.startswith("./") else m))
            except OrgError:
                pass   # a name in passing, not a file here
        for b, af in good_pairs:
            out += [b, af]
        seen: list[str] = []
        for x in out:
            if x not in seen:
                seen.append(x)
        return seen[:24], good_pairs

    def ask(self, from_id: str, text: str, to_id: str | None = None, blocking: bool = False,
            images=None, pairs=None, approval: bool = False, gated_tool: str = "", plan_for: str = "",
            fixed: bool = False, about: list | None = None, kickoff_for: str = "",
            roadmap_for: str = "", checkin: dict | None = None, roadmap_changes: list | None = None) -> Question:
        a = self.live(from_id)
        comms = self.comms_agent()
        to = to_id or a.parent_id or (comms.id if comms and comms.id != from_id else "human")
        imgs, prs = self.check_images(text, images, pairs) if not gated_tool else ([], [])
        if approval and not imgs and not gated_tool:
            raise OrgError("This asks to approve image work: attach the images (images: [paths]) so they can be seen.")
        q = Question(new_id("q"), from_id, to, text, images=imgs, pairs=prs, approval=approval, gated_tool=gated_tool,
                     plan_for=plan_for, fixed=fixed, about=list(about or []), kickoff_for=kickoff_for,
                     roadmap_for=roadmap_for, checkin=dict(checkin or {}), roadmap_changes=list(roadmap_changes or []))
        if origin := (plan_for or kickoff_for):
            q.request_id = origin
        elif task := self.tasks.get(a.current_task_id or ""):
            q.request_id = task.id
        if blocking:
            q.future = asyncio.get_running_loop().create_future()
        self.questions[q.id] = q
        self.bus.emit("question", q.to_dict())
        self._dirty = True
        self.log(a, "note", f"Asked {self.name_of(to)}: {text}")
        shown = (f"\nImages attached (pass them on with images=[...] if you ask the boss): {', '.join(imgs)}"
                 if imgs and to != "human" else "")
        self.notify(to, {"kind": "question", "ref": q.id, "from": from_id, "images": imgs, "pairs": prs,
                         "text": f"Question {q.id} from {a.name} ({a.title}): {text}{shown}"})
        return q

    def answer(self, qid: str, *, by: str, answer: str, note: str = "") -> Question:
        """note: what the boss wrote next to their choices, in their own words. It's never dropped: it goes on the
        answer, or (where Workforce reads the answer itself, such as a plan's Go) to whoever asked, as its own event."""
        q = self.questions.get(qid)
        if not q:
            raise OrgError(f"No question {qid}")
        if q.status != "open":
            raise OrgError(f"Question {qid} is {q.status}.")
        if by != "human" and q.to_id != by:
            raise OrgError("That question wasn't asked to you.")
        saved, aside = "", []
        if by == "human":      # several decisions in one answer: codes spelled out, and saved where agents can read them
            from . import decisions
            answer, note = kickoff.note_as_answer(q, answer, note)     # codes typed in the note box are an answer
            answer, aside = decisions.with_notes(self, q, kickoff.fill(q, answer), note)
            answer, saved = decisions.settle(self, q, answer)
        q.closed_ts = time.time()
        q.owner_note = note if by == "human" else ""
        q.status, q.answer, q.answered_by = "answered", answer, by
        self.pass_boss_notes(q, aside, "answered")
        if by == "human" and q.from_id in self.agents:
            self.agents[q.from_id].boss_wrote_ts = time.time()
        self._drop_ask_back(q)
        self.bus.emit("question", q.to_dict())
        self._dirty = True
        if by == "human":
            try:
                from .chat import mirror_answer
                mirror_answer(self, q)
            except Exception as e:      # a copy for reading: it never stops the answer
                self.log_watchdog_error("chat", e)
            self.audit("human", "answer", q.id, {"asked_by": q.from_id, "question": q.text[:1000], "answer": answer[:2000]})
            from .goals import on_answer as goal_answer
            if goal_answer(self, q):   # A) Add / B) Don't on a leader's proposed goal
                return q
            from .evals import on_answer as eval_answer
            if eval_answer(self, q):   # A) Add / B) Don't on a leader's proposed eval case
                return q
            if kickoff.on_answer(self, q):   # a new business's first questions
                return q
            if checkins.on_answer(self, q):   # the options the boss chose from
                return q
            if plans.on_answer(self, q):   # A) Go / B) Change it / C) Stop on a leader's plan
                return q
            if roadmaps.on_answer(self, q):   # ...or on a roadmap
                return q
        if budgets.on_answer(self, q.id, answer):   # a budget stop: raise and resume, or keep paused
            return q
        if by == "human" and guardrails.on_answer(self, q):   # a guardrail exception: allow it or keep it blocked
            if q.future and not q.future.done():
                q.future.set_result(answer)
            return q
        waiting = [x.id for x in (self.questions.get(i) for i in q.about) if x and x.status == "open" and x.to_id == q.from_id]
        relay = f"\nYou asked this about {', '.join(waiting)}: pass the answer on with answer_question." if waiting else ""
        if any(hook(q) for hook in list(self.answer_hooks)):
            pass                         # handled (e.g. an email draft the boss approved, edited or stopped)
        elif q.future and not q.future.done():
            q.future.set_result(answer + (f"\n(Saved with the question in {saved})" if saved else ""))
        elif saved:
            self.notify(q.from_id, {"kind": "answer", "ref": q.id, "from": by,
                                    "text": decisions.answer_event(q, self.name_of(by), saved) + relay
                                    + self.reply_due(q, self.agents.get(q.from_id))})
        else:
            self.notify(q.from_id, {"kind": "answer", "ref": q.id, "from": by,
                                    "text": f"Answer to your question {q.id} (\"{q.text[:200]}\") from {self.name_of(by)}: {answer}{relay}"
                                            + self.reply_due(q, self.agents.get(q.from_id))})
        if by != "human" and by in self.agents:
            self.log(self.agents[by], "system", f"Answered {qid}")
        return q

    def pass_boss_notes(self, q: Question, notes: list[str], did: str) -> None:
        """What the boss wrote on a card they then answered or dismissed, where it can't go on the answer itself: it
        reaches whoever asked, since they act on the answer (a worker too), as its own event. With the asker gone it
        goes to the Chief of Staff, or the first top leader. It's in the audit log either way, so it's never dropped."""
        if not notes:
            return
        asker = self.agents.get(q.from_id)
        to = asker if asker and asker.alive else self.explainer(q) or next(iter(self.top_leaders()), None)
        self.audit("human", "boss_note", q.id, {"asked_by": q.from_id, "told": to.id if to else "", "notes": notes})
        if to:
            whose = "your question" if to.id == q.from_id else f"{self.name_of(q.from_id)}'s question"
            self.notify(to.id, {"kind": "boss_note", "ref": q.id, "text":
                f"When the boss {did} {whose} {q.id} (\"{q.text.strip()[:160]}\"), they had also written this on it, in "
                "their own words, and nobody had replied:\n" + _fit("\n".join(f"- {t}" for t in notes), 4100) +
                "\nAct on these words too; if they change the work, say so in your next report."})

    # The boss asks back instead of answering: the question stays open, and the thread on it never counts as its text.
    EXPLAIN = "Explain this in plain words."
    THREAD_MAX, ASK_MAX, EXPLAIN_MAX = 20, 2000, 4000      # entries kept, and characters of each

    def explainer(self, q: Question) -> Agent | None:
        """Who explains a question to the boss: the leader (or Chief of Staff) who asked it. A worker, or a leader whose
        action waits for approval, is blocked on the answer and can't reply, and "system" or someone fired isn't there
        to ask: the Chief of Staff does it then."""
        a = self.agents.get(q.from_id)
        return a if a and a.alive and a.kind == "leader" and not q.gated_tool else self.comms_agent()

    def _drop_ask_back(self, q: Question) -> None:
        """An unread "explain this" is settled: explained, answered, withdrawn, or about to be sent again."""
        for a in self.agents.values():
            a.inbox[:] = [ev for ev in a.inbox if not (ev.get("kind") == "ask_back" and ev.get("ref") == q.id)]

    def _add_to_thread(self, q: Question, by: str, text: str, most: int, **extra) -> None:
        q.thread.append({"by": by, "text": text if len(text) <= most else text[:most - 1] + "…", "ts": time.time(), **extra})
        over = len(q.thread) - self.THREAD_MAX
        for m in [m for m in q.thread if not m.get("note")][:max(over, 0)]:      # the oldest go, but never what they added
            q.thread.remove(m)
        self.bus.emit("question", q.to_dict())
        self._dirty = True

    def _open_for_boss(self, qid: str) -> Question:
        q = self.questions.get(qid)
        if not q:
            raise OrgError(f"No question {qid}")
        if q.status != "open":
            raise OrgError(f"Question {qid} is already {q.status}.")
        if q.to_id not in (None, "", "human"):
            raise OrgError(f"Question {qid} is for {self.name_of(q.to_id)}, not the boss.")
        return q

    def ask_back(self, qid: str, text: str = "") -> Question:
        """The boss asks about an open question ("" = explain it). Asking the same thing again before they explain only
        reminds them."""
        q = self._open_for_boss(qid)
        text = (text or "").strip() or self.EXPLAIN
        a = self.explainer(q)
        if not a:
            raise OrgError("There's nobody to explain this: whoever asked can't reply, and there's no Chief of Staff. "
                           "Answer it in your own words instead.")
        a.boss_wrote_ts = time.time()
        if text not in q.asked_back():
            self._add_to_thread(q, "human", text, self.ASK_MAX)
            try:
                from .chat import mirror_ask
                mirror_ask(self, q, a, text)
            except Exception as e:
                self.log_watchdog_error("chat", e)
            self.audit("human", "ask_back", q.id, {"asked_by": q.from_id, "question": q.text[:300], "text": text[:2000]})
        whose = "your question" if a.id == q.from_id else f"{self.name_of(q.from_id)}'s question"
        self._drop_ask_back(q)
        self.notify(a.id, {"kind": "ask_back", "ref": q.id, "text":
            f"The boss doesn't follow {whose} {q.id} yet and asks: " + "\n".join(q.asked_back())[-2000:] +
            "\nCall explain_question now. Answer what they asked in plain words, for someone who hasn't seen the work: what "
            "is being decided, why it matters, what each option leads to, and what you recommend. The question stays open "
            "and they answer it after reading: don't ask it again and don't withdraw it.\n"
            f"The question was: {q.text[:1500]}"})
        return q

    def add_boss_note(self, qid: str, text: str) -> Question:
        """Words of the boss's that belong on an open card and are neither an answer nor a question (said in a chat while
        the card waits). They show on the card and go with the answer when it comes (decisions.boss_notes). Nobody has
        to explain them."""
        q = self._open_for_boss(qid)
        text = " ".join((text or "").split())
        if text and text[:self.ASK_MAX - 1] not in [m["text"][:self.ASK_MAX - 1] for m in q.thread if m["by"] == "human"]:
            self._add_to_thread(q, "human", text, self.ASK_MAX, note=True)
            self.audit("human", "note", q.id, {"asked_by": q.from_id, "text": text[:2000]})
        return q

    REPLY = ("\nFirst reply to the boss, once, with explain_question (question_id={}): in one to three plain sentences, what you "
             "take from their answer and what happens next. If it opens a choice only they can make, look into it and ask that "
             "as a new question; never the same one again.")

    def reply_due(self, q: Question, a: Agent | None) -> str:
        """What a leader reads with the boss's answer to their own question: the boss hears back, not only the staff."""
        mine = a is not None and a.id == q.from_id and a.kind == "leader" and q.status == "answered" and q.answered_by == "human"
        return self.REPLY.format(q.id) if mine and not q.replied else ""

    def _reply(self, q: Question, a: Agent, text: str) -> Question:
        if a.id != q.from_id or q.answered_by != "human":
            raise OrgError(f"{q.id} isn't a question of yours that the boss answered.")
        if q.replied:
            raise OrgError(f"You already replied on {q.id}. News goes in your next report.")
        text = (text or "").strip()
        if not text:
            raise OrgError("Write the reply.")
        q.replied = True
        self._add_to_thread(q, a.id, text, self.EXPLAIN_MAX)
        head = next((ln.strip() for ln in q.text.splitlines() if ln.strip()), "")[:160]
        self._feed("report", f"Reply to your answer on \"{head}\"\n{q.thread[-1]['text']}", from_id=a.id, question_id=q.id)
        self.log(a, "system", f"Replied to the boss on {q.id}")
        return q

    def explain_question(self, qid: str, *, by: str, text: str) -> Question:
        """The asker or the Chief of Staff answers what the boss asked back. It shows on the question's card. After the boss
        answered, the asker replies to that once."""
        a, q = self.live(by), self.questions.get(qid)
        if q is not None and q.status == "answered":
            return self._reply(q, a, text)
        q = self._open_for_boss(qid)
        if by != q.from_id and not self._is_comms(by):
            raise OrgError(f"{qid} isn't your question to explain.")
        if not any(m["by"] == "human" for m in q.thread):
            raise OrgError(f"The boss hasn't asked anything about {qid}.")
        text = (text or "").strip()
        if not text:
            raise OrgError("Write the explanation.")
        self._add_to_thread(q, by, text, self.EXPLAIN_MAX)
        self._drop_ask_back(q)
        head = next((ln.strip() for ln in q.text.splitlines() if ln.strip()), "")[:160]
        self._feed("report", f"Explained \"{head}\" (still waiting for your answer)\n{q.thread[-1]['text']}", from_id=by,
                   question_id=q.id)
        self.log(a, "system", f"Explained {q.id} to the boss")
        return q

    def pass_to_boss(self, qid: str, *, by: str) -> Question:
        """Hand a question asked to the Chief of Staff on to the boss, word for word. It keeps its id and its asker, so
        the boss's answer goes straight back to whoever asked. by: the Chief of Staff, or "system" (pass_overdue)."""
        q = self.questions.get(qid)
        if not q:
            raise OrgError(f"No question {qid}")
        if q.status != "open":
            raise OrgError(f"Question {qid} is already {q.status}.")
        if q.to_id == "human":
            raise OrgError(f"The boss already has {qid}.")
        if not self._is_comms(q.to_id) or by not in (q.to_id, "system"):
            raise OrgError("Only a question asked to the Chief of Staff can be passed to the boss.")
        comms = self.agents[q.to_id]
        comms.inbox[:] = [ev for ev in comms.inbox if ev.get("ref") != q.id]
        q.to_id = "human"
        self.bus.emit("question", q.to_dict())
        self._dirty = True
        self.notify("human", {"kind": "question", "ref": q.id, "from": q.from_id, "images": q.images, "pairs": q.pairs,
                              "text": f"Question {q.id} from {self.name_of(q.from_id)}: {q.text}"})
        if by == "system":
            self.log(comms, "system", f"Passed {q.id} to the boss: it waited here too long")
            self.notify(comms.id, {"kind": "passed_on", "ref": q.id, "text":
                f"Workforce passed question {q.id} (\"{q.text[:160]}\") to the boss, because it was still waiting with "
                "you. The answer goes straight to whoever asked: don't ask the boss about it yourself."})
        else:
            self.log(comms, "system", f"Passed {q.id} to the boss")
        self.emit_agent(comms)
        return q

    def _put_to_boss(self, q: Question, asked: list[Question]) -> list[Question]:
        """The Chief of Staff's own questions to the boss that are linked to q: about_question, or its id in the text.
        Never guessed from the wording or the time: a wrong guess would drop q, or leave it waiting for good."""
        return [x for x in asked if x.ts >= q.ts and (q.id in x.about or q.id in x.text)]

    def pass_overdue(self, now: float | None = None) -> None:
        """A question left with the Chief of Staff: the boss can't see it there, and nobody else will answer it. After
        question_pass_s the Chief of Staff is reminded; after as long again it goes to the boss. The wait starts over
        while the boss has the Chief of Staff's own question about it, so there's time to relay the answer. Reminders
        are kept in memory: after a restart they get a new one first, so old questions don't all go to the boss at once
        before the Chief of Staff has had a turn."""
        after = float(self.cfg["limits"].get("question_pass_s", 1800) or 0)
        comms = self.comms_agent()
        waits = self.__dict__.setdefault("_question_waits", {})     # question id -> [waiting since, reminded at]
        if not after or not comms:
            return
        from .decisions import asker_gone
        now = now or time.time()
        waiting = [q for q in self.questions.values() if q.status == "open" and q.to_id == comms.id and not asker_gone(self, q)]
        for qid in set(waits) - {q.id for q in waiting}:
            del waits[qid]
        asked = [x for x in self.questions.values() if x.from_id == comms.id and x.to_id == "human"] if waiting else []
        remind = []
        for q in waiting:
            wait = waits.setdefault(q.id, [q.ts, 0.0])
            about = self._put_to_boss(q, asked)
            if any(x.status == "open" for x in about):
                wait[:] = [now, 0.0]
            elif not wait[1]:
                if now - wait[0] > after:
                    wait[1] = now
                    remind.append(q)
            elif now - wait[1] > after:
                if any(x.status == "cancelled" and x.answered_by == "human" for x in about) and \
                        not any(x.status == "answered" for x in about):
                    self._drop_dismissed(q)       # the boss already said they won't decide this: never ask again
                else:
                    self.pass_to_boss(q.id, by="system")
        if remind:
            self.notify(comms.id, {"kind": "reminder", "text":
                "Still waiting for YOUR answer; the boss can't see these:\n"
                + "\n".join(f"- {q.id} from {self.name_of(q.from_id)}: {q.text.strip()[:160]}" for q in remind)
                + "\nFor each: if it's settled, or the boss already answered you about it, call answer_question now. If only "
                "the boss can decide, call pass_question_to_boss (withdraw your own question first if you already have one "
                f"open about it). Any left in {max(1, round(after / 60))} minutes go to "
                "the boss."})

    def _drop_dismissed(self, q: Question) -> None:
        waited_on = q.future is not None and not q.future.done()      # withdraw_question wakes whoever waits on it
        self.withdraw_question(q.id, by="system", reason="the boss dismissed it when the Chief of Staff asked")
        if not waited_on and q.from_id in self.agents:
            self.notify(q.from_id, {"kind": "withdrawn", "ref": q.id, "text":
                f"The boss won't decide your question {q.id} (\"{q.text[:200]}\"). Use your judgment and carry on; "
                "don't ask it again."})

    def open_questions_from(self, agent_id: str) -> list[Question]:
        return sorted((q for q in self.questions.values() if q.from_id == agent_id and q.status == "open"),
                      key=lambda q: q.ts)

    def _asks_more(self, x: Question) -> bool:
        """Whether a passed-on card also asks something of the Chief of Staff's own: several choices on it, or it
        replaced a card (or one before that) that wasn't about anybody's question."""
        from .decisions import parse
        return parse(x.text)["multi"] or any(
            not p.about or self._asks_more(p) for p in self.questions.values()
            if p.id != x.id and p.from_id == x.from_id and p.ts <= x.ts and p.withdraw_reason == f"replaced by {x.id}")

    def withdraw_question(self, qid: str, *, by: str, reason: str) -> Question:
        """The asker takes back an open question (settled, overtaken, or replaced by a newer one). The card leaves the
        boss's panel, the reason goes to the feed, and anyone waiting on the answer carries on."""
        q = self.questions.get(qid)
        if not q:
            raise OrgError(f"No question {qid}")
        if by not in ("human", "system") and q.from_id != by:
            raise OrgError(f"{qid} isn't your question; you can only withdraw your own.")
        if q.status != "open":
            raise OrgError(f"Question {qid} is already {q.status}.")
        reason = (reason or "").strip() or "no longer needed"
        q.closed_ts = time.time()
        q.status, q.withdraw_reason = "cancelled", reason
        self._drop_ask_back(q)
        q.answered_by = "human" if by == "human" else "system"      # "human": the boss dismissed it
        self.bus.emit("question", q.to_dict())
        self._dirty = True
        if q.future and not q.future.done():   # a worker blocked on it carries on
            q.future.set_result(f"Question withdrawn ({reason}). Use your best judgment and continue.")
        who = self.name_of(q.from_id)
        if q.to_id == "human":
            self._feed("withdrawn", f"{who} withdrew a question: \"{q.text.strip().splitlines()[0][:160]}\"\n"
                                    f"Reason: {reason}", from_id=q.from_id, question_id=q.id)
        else:
            target = self.agents.get(q.to_id)
            if target:
                before = len(target.inbox)
                target.inbox[:] = [ev for ev in target.inbox if ev.get("ref") != q.id]
                if len(target.inbox) == before:   # already seen: tell them not to answer it
                    self.notify(target.id, {"kind": "withdrawn", "ref": q.id, "text":
                        f"{who} withdrew question {q.id} (\"{q.text[:160]}\"): {reason}. No answer needed."}, wake=False)
                self.emit_agent(target)
        if q.from_id in self.agents:
            self.log(self.agents[q.from_id], "system", f"Withdrew {q.id}: {reason}")
        # The card the Chief of Staff put to the boss for it goes too, unless the boss is talking about it or it covers more.
        for x in [x for x in self.questions.values() if x.status == "open" and x.to_id == "human" and x.from_id == q.to_id
                  and q.id in x.about and not x.thread and not self._asks_more(x)]:
            if not any((o := self.questions.get(i)) and o.status == "open" for i in x.about):
                self.withdraw_question(x.id, by="system", reason=f"{who} took back what it asked: {reason}")
                self.notify(x.from_id, {"kind": "withdrawn", "ref": x.id, "text":
                    f"Your question {x.id} to the boss is off their list, because {who} withdrew {q.id}: {reason}. "
                    "Don't ask it again unless someone asks you to."}, wake=False)
        return q

    def is_always_allowed(self, tool: str, key: str) -> bool:
        return (tool, key) in self.always_allowed

    def allow_always(self, tool: str, key: str) -> None:
        """The boss answered "approve always": this exact action skips the approval gate in this company from now on."""
        self.always_allowed.add((tool, key))
        self._dirty = True
        self._feed("system", f"Always allowed in this company from now on: {tool} {key[:300]}", from_id="system")

    def expire_question(self, qid: str) -> None:
        q = self.questions.get(qid)
        if q and q.status == "open":
            q.status, q.closed_ts = "expired", time.time()
            self._dirty = True
            self.bus.emit("question", q.to_dict())

    def _report_directive(self, by: str, directive_id: str | None) -> str | None:
        """The directive a report is about: the one named, or the agent's only open one. A manager can't report on (or
        close) somebody else's."""
        named = self.directives.get(directive_id or "")
        if named and named.to_id != by and self.agents[by].parent_id:
            return None
        ds = [d for d in self.directives.values() if d.to_id == by and d.status == "open"]
        return directive_id or (ds[0].id if len(ds) == 1 else None)

    def report_line(self, by: str, directive_id: str | None = None, question: bool = False) -> Agent | None:
        """Who reads this agent's report_to_boss: None = the human boss. The Chief of Staff, on a brief they wrote. A
        manager's own boss, for a report (never a question) when the human boss isn't dealing with that manager: no
        directive or task from them that's open or finished in the last day, and nothing written to them in the last
        day. What one department tells another isn't for the human boss."""
        a, comms = self.live(by), self.comms_agent()
        d = self.directives.get(self._report_directive(by, directive_id) or "")
        if d and d.origin_id and comms and comms.id != by:
            return comms
        parent = self.agents.get(a.parent_id or "")
        if question or not parent or not parent.alive or (d and d.to_id == by):
            return None
        since, got = time.time() - 86400, [x for x in self.directives.values() if x.to_id == by]
        if (a.boss_wrote_ts > since
                or any(x.from_id == "human" and (x.status == "open" or (x.closed_ts or 0) > since) for x in got)
                or any(t.assignee_id == by and t.assigned_by == "human" and (t.open or t.updated_ts > since)
                       for t in self.tasks.values())):
            return None
        # Several briefs open and none named, or just finished: the Chief of Staff wrote them, and tells the boss.
        return comms if comms and any(x.origin_id and (x.status == "open" or (x.closed_ts or 0) > since) for x in got) else parent

    def report_to_boss(self, by: str, text: str, directive_id: str | None = None, close: bool = False,
                       needs_reply: bool = False, images=None, pairs=None, approval: bool = False,
                       about: list | None = None) -> list[str]:
        """Returns the pictures attached. about: ids of the questions a needs_reply question is about."""
        a = self.live(by)
        about = list(dict.fromkeys(about or [])) if needs_reply else []
        if unknown := [x for x in about if x not in self.questions]:
            raise OrgError(f"No question {', '.join(unknown)} (about_question takes the ids of questions asked to you).")
        imgs, prs = self.check_images(text, images, pairs)
        if approval and not imgs:
            raise OrgError("This asks to approve image work: attach the images (images: [paths]) so they can be seen.")
        if directive_id and directive_id not in self.directives:
            raise OrgError(f"No directive {directive_id}")
        comms = reader = self.report_line(by, directive_id, question=needs_reply)
        directive_id = self._report_directive(by, directive_id)
        d = self.directives.get(directive_id or "")
        if close and d:
            kickoff.check_close(self, by, d)
            checkins.check_close(self, by, d)
        if reader and not (d and d.origin_id):      # their own boss. Somebody else's directive isn't theirs to close
            shown = f"\nImages attached: {', '.join(imgs)}" if imgs else ""
            self.notify(reader.id, {"kind": "report", "from": by, "text": f"Report from {a.name} ({a.title}):\n{text}{shown}"})
            self.log(a, "system", f"Reported to {reader.name}.")
            return imgs
        if reader:
            # The boss's Chief of Staff owns the conversation with the boss: report to them instead.
            if needs_reply:
                q = self.ask(by, text, to_id=comms.id, images=imgs, pairs=prs, approval=approval, about=about)
                q.request_id = d.id
            else:
                shown = (f"\nImages attached (pass them on to the boss with images=[...]): {', '.join(imgs)}"
                         if imgs else "")
                self.notify(comms.id, {"kind": "report", "ref": d.id, "from": by, "text":
                    f"{'FINAL report' if close else 'Progress report'} from {a.name} ({a.title}) on brief {d.id} "
                    f"(the boss's directive {d.origin_id}):\n{text}{shown}"})
            if close:
                self._close_directive(d, by)
                self._retro(a, d)
            self.log(a, "system", f"Reported on {d.id} to {comms.name}.")
            return imgs
        qid = None
        if needs_reply:
            q = Question(new_id("q"), by, "human", text, images=imgs, pairs=prs, approval=approval, about=about,
                         request_id=d.id if d else "")
            self.questions[q.id] = q
            self.bus.emit("question", q.to_dict())
            qid = q.id
        item = self._feed("question" if needs_reply else "report", text, from_id=by, directive_id=directive_id,
                          question_id=qid, images=imgs, pairs=prs)
        if close and d:
            first = d.status != "closed"
            self._close_directive(d, by)
            if first and d.from_id == "human" and not d.origin_id and not needs_reply and not self.halted:
                self.bus.emit("request_done", {"id": d.id, "report": item.id,
                                               "request": plans._short(redact(d.text), 72),
                                               "answer": plans._short(item.text.strip().partition("\n")[0], 240)})
            if a.role_tag != "comms":
                self._retro(a, d)
        self.log(a, "system", f"Reported to the boss{' (directive ' + d.id + ' closed)' if close and d else ''}.")
        return imgs

    def _close_directive(self, d: Directive, by: str = "system") -> None:
        if d.status != "closed":
            d.status, d.closed_ts = "closed", time.time()
            self.bus.emit("directive", d.to_dict())
            self._dirty = True
            self.audit(by, "directive_closed", d.id, {"origin_id": d.origin_id})
            kickoff.on_close(self, d)
            checkins.on_close(self, d)

    # ------------------------------------------------------------------ self-improvement
    def _retro(self, a: Agent, d: Directive) -> None:
        if not self.cfg.get("improvement", {}).get("retrospectives"):
            return
        tasks = [t for t in self.tasks.values() if t.directive_id == d.id]
        failed = [t for t in tasks if t.status == "failed"]
        fired = {x for t in tasks for x in t.attempts[:-1]}
        self.notify(a.id, {"kind": "retro", "ref": d.id, "text":
            f"Retrospective for {d.id} (\"{d.text[:120]}\"): {len(tasks)} tasks, {len(failed)} failed, "
            f"{len(fired)} reassignment(s). Briefly: record 1-3 concrete lessons (record_lesson), coach or re-tier people "
            f"whose work fell short (coach / set_tier), and restructure if the org got in the way. Then end_turn."})

    def _count_for_review(self, leader_id: str) -> None:
        every = int(self.cfg.get("improvement", {}).get("review_every_tasks") or 0)
        if not every or leader_id not in self.agents or not self.agents[leader_id].alive:
            return
        n = self._review_counts.get(leader_id, 0) + 1
        if n >= every:
            n = 0
            self.notify(leader_id, {"kind": "review", "text": self.review_text(leader_id)})
        self._review_counts[leader_id] = n

    def review_text(self, leader_id: str) -> str:
        from .config import METERED, real_provider
        lines = ["PERFORMANCE REVIEW of your direct reports:"]
        tips = []
        for r in sorted(self.reports(leader_id), key=lambda x: x.hired_ts):
            n = r.tasks_done + r.tasks_failed
            rate = f"{round(100 * r.tasks_done / n)}%" if n else "n/a"
            paid = real_provider(self.cfg["tiers"].get(r.tier, {})) in METERED
            tok = (r.tokens_in + r.tokens_out) // max(1, n)
            lines.append(f"- {r.name} ({r.id}) {r.title}, tier {r.tier} ({'paid' if paid else 'free'}): {r.tasks_done} done, "
                         f"{r.tasks_failed} failed, success {rate}, stuck {r.times_stuck}x, ~{tok:,} tokens/task"
                         + (", has coaching notes" if r.guidance else "") + pip.review_line(r))
            if n >= 2 and r.tasks_failed / n >= 0.5:
                tips.append(f"{r.name} fails often: coach them, upgrade their tier, or replace them.")
            elif paid and n >= 3 and r.tasks_failed == 0 and r.kind == "worker":
                tips.append(f"{r.name} is reliable on a paid tier: try a cheaper/free tier (set_tier) to save plan usage.")
            if r.times_stuck >= 2:
                tips.append(f"{r.name} gets stuck repeatedly: simplify their tasks or move them to a stronger tier.")
        if tips:
            lines.append("Suggestions: " + " ".join(tips))
        lines.append("Act on what matters (coach, set_tier, fire/replace, restructure, record_lesson), then end_turn.")
        return "\n".join(lines)

    @staticmethod
    def clean_triggers(raw) -> list[str]:
        """Trigger words for a lesson: a list, or one string separated by commas. Lowercase, de-duplicated, at most 12.
        A trigger shorter than 3 characters or a common word ("the", "and", ...) would fire on almost any task: dropped."""
        if not raw:
            return []
        items = raw.split(",") if isinstance(raw, str) else [str(x) for x in raw]
        out: list[str] = []
        for w in items:
            w = " ".join(w.lower().split())[:40]
            if len(w) >= TRIGGER_MIN and w not in STOPWORDS and w not in out:
                out.append(w)
        return out[:12]

    @staticmethod
    def trigger_hit(word: str, hay: str) -> bool:
        """Whether a trigger word (or phrase) appears in lowercase text as a whole word, or as its simple plural:
        "cover" matches "cover" and "covers", not "discover" or "coverage"."""
        return word in hay and re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?:s|es)?(?![a-z0-9])", hay) is not None

    def record_lesson(self, by: str, topic: str, text: str, triggers=None) -> dict:
        lesson = {"id": new_id("ls"), "ts": time.time(), "author_id": by, "topic": topic.strip()[:60] or "general",
                  "text": redact(text.strip()[:600])}
        if words := self.clean_triggers(triggers):
            lesson["triggers"] = words
        self.lessons.append(lesson)
        self.lessons = self.lessons[-500:]
        lesson_history.record(self, lesson, "create", by)
        if by in self.agents:
            self.log(self.agents[by], "note", f"Lesson recorded ({lesson['topic']}): {lesson['text']}")
        self.bus.emit("lesson", lesson)
        self._write_playbook()
        self._dirty = True
        return lesson

    def suggest_shared_lesson(self, by: str, topic: str, text: str, triggers=None) -> bool:
        """Staff think a lesson would help every business: it waits for the boss's yes (shared_playbook.py). True when
        it's waiting or already shared. The lesson itself is recorded either way, so a refusal is no error."""
        if not self.shared:
            return False
        try:
            return self.shared.add(self, topic, text, triggers, by=by, suggested=True)["status"] in ("suggested", "active")
        except OrgError:
            return False

    def set_lesson_triggers(self, lesson_id: str, triggers, by: str = "human") -> dict:
        return lesson_history.edit(self, lesson_id, by=by, triggers=triggers or [])

    def retire_lesson(self, lesson_id: str, by: str = "human", reason: str = "") -> dict:
        """Take an out-of-date lesson out of the playbook (for example a workaround Workforce no longer needs), so
        nobody keeps acting on it. Logged in the audit log and the feed."""
        lesson = next((l for l in self.lessons if l.get("id") == lesson_id), None)
        if not lesson:
            raise OrgError(f"No lesson {lesson_id}")
        self.lessons = [l for l in self.lessons if l is not lesson]
        self.retired_lessons.add(lesson_id)
        # What it merged goes too, except a source the boss has brought back (reverted): that one is live on its own.
        live_ids = {l.get("id") for l in self.lessons}
        self.retired_lessons |= {x.get("id") for x in (lesson.get("sources") or []) if x.get("id") and x.get("id") not in live_ids}
        lesson_history.record(self, lesson, "retire", by, reason)
        self.audit(by, "lesson_retire", lesson_id, {"text": lesson["text"][:600], "reason": reason[:300]})
        self._feed("system", f"{self.name_of(by)} retired a playbook lesson ({lesson.get('topic', 'general')}): \"{lesson['text'][:160]}\""
                             + (f" Reason: {reason[:200]}" if reason else ""), from_id=by if by in self.agents else "system")
        self.bus.emit("playbook", {"retired": lesson_id})
        self._write_playbook()
        self._dirty = True
        return lesson

    def _write_playbook(self) -> None:
        by_topic: dict[str, list[dict]] = {}
        for l in self.lessons:
            by_topic.setdefault(l["topic"], []).append(l)
        out = ["# Company playbook", "", "Lessons the company has learned. Agents read the relevant ones before they work.", ""]
        for topic in sorted(by_topic):
            out.append(f"## {topic}")
            out += [f"- {l['text']} _({self._lesson_authors(l)}, {time.strftime('%Y-%m-%d', time.localtime(l['ts']))}"
                    + (f"; when: {', '.join(l['triggers'])}" if l.get("triggers") else "") + ")_"
                    for l in by_topic[topic]]
            out.append("")
        try:
            (self.root / "PLAYBOOK.md").write_text("\n".join(out), encoding="utf-8")
        except OSError:
            pass

    def _lesson_authors(self, l: dict) -> str:
        """Who wrote a lesson; a merged one (memory.py) names everyone whose lessons went into it."""
        ids = [s.get("author_id") for s in l.get("sources") or []] or [l.get("author_id")]
        return ", ".join(dict.fromkeys(self.name_of(i) for i in ids))

    def relevant_lessons(self, query: str, n: int | None = None, trigger_text: str | None = None, title: str = "",
                         who: "Agent | None" = None) -> list[dict]:
        """Lessons for a prompt, at most n: those that fit trigger_text best (the task's title and instructions, or a
        leader's new events; query when there is none). A lesson with triggers goes in only when one of its trigger words
        appears there, and the best TRIGGERED of those always do. who: the reader, whose own lessons count for more; for a
        leader, those that fit query (what they lead) do too. When few share a word with it, up to BROAD_LESSONS others still go in, what
        the boss likes before the newest; leaders get more of what the boss likes.
        Lessons shared by all businesses (shared_playbook.py) get up to a third of the places, and any this business's
        own leave free."""
        from .shared_playbook import COMPUTER, same
        n = n or int(self.cfg.get("improvement", {}).get("max_lessons_in_prompt", 8))
        shared = [e for e in self.shared.active() if e["topic"] != COMPUTER] if self.shared else []
        if not shared:
            return self._rank_lessons(self.lessons, query, n, trigger_text, title, who)
        theirs = {same(t): e for e in shared for t in (e.get("original"), e["text"]) if t}
        both = self._rank_lessons(shared, query, n, trigger_text, title, who, broad=n)     # the boss chose these for everyone
        both.sort(key=lambda e: not self.clean_triggers(e.get("triggers")))      # one whose trigger came up first
        out, ids = both[:n // 3], {e["id"] for e in both[:n // 3]}
        own = []
        for l in self.lessons:       # one shared from here still counts as this business's own, in the shared wording
            e = theirs.get(same(l["text"]))
            if not e:
                own.append(l)
            elif e["id"] not in ids:
                ids.add(e["id"])         # two of its lessons can match one shared lesson (its old and new words)
                own.append({**l, "text": e["text"]})
        out += self._rank_lessons(own, query, n - len(out), trigger_text, title, who)
        there = {same(l["text"]) for l in out}
        return out + [e for e in both if same(e["text"]) not in there][:n - len(out)]

    def _rank_lessons(self, lessons: list[dict], query: str, n: int, trigger_text: str | None, title: str = "",
                      who: "Agent | None" = None, broad: int = BROAD_LESSONS) -> list[dict]:
        hay = (query if trigger_text is None else trigger_text).lower()
        about = {id(l): kind(f"{l['topic']} {l['text']}") for l in lessons}
        fit = {i: s for i, (s, _) in fits(about, kind(hay.strip() or query), kind(title), least=4, loose=True).items()}
        leads = who is not None and who.kind == "leader"
        if leads:           # their events can be a few words: what they lead counts half
            for i, (s, _) in fits(about, kind(query), least=4, loose=True).items():
                fit[i] = fit.get(i, 0) + s / 2
        good, rest = [], []
        for l in lessons:
            trig = self.clean_triggers(l.get("triggers"))       # saved before the stopword rule too
            hits = sum(self.trigger_hit(w, hay) for w in trig)
            if trig and not hits:
                continue
            by = {l.get("author_id"), *(s.get("author_id") for s in l.get("sources") or [])}
            own = who is not None and (who.id in by or l["topic"] == who.title[:60])     # finish() files a lesson under their title
            score = fit.get(id(l), 0) + min(hits, 3) / 2 + own
            (good if trig or id(l) in fit else rest).append((score, l["ts"], l))
        ranked = [l for _, _, l in sorted(good, key=lambda x: x[:2], reverse=True)]
        sure = [l for l in ranked if self.clean_triggers(l.get("triggers"))][:min(TRIGGERED, max(1, n // 2))]
        others = [l for l in ranked if not any(l is s for s in sure)][:max(0, n - len(sure))]
        out = [l for l in ranked if any(l is x for x in sure + others)]
        likes = lambda l: "boss" in l["topic"].lower()   # noqa: E731
        rest.sort(key=lambda x: (likes(x[2]), x[1]), reverse=True)
        if leads:
            broad = max(broad, min(n // 2, sum(likes(l) for _, _, l in rest)))
        return out + [l for _, _, l in rest[:min(n - len(out), broad)]]

    def coach(self, by: str, agent_id: str, guidance: str) -> None:
        a = self.live(agent_id)
        self._authorize(by, a.id)
        before = a.guidance
        a.guidance = guidance.strip()[:2500]
        self.audit(by, "coach", a.id, {"before": before, "after": a.guidance})
        self.log(a, "note", f"Coaching notes from {self.name_of(by)}: {a.guidance}")
        rt = self.runtimes.get(a.id)
        if a.kind == "worker" and rt:
            rt.pending_notes.append(f"{self.name_of(by)} updated your coaching notes:\n{a.guidance}")
        self.emit_agent(a)
        self._feed("hr", f"{self.name_of(by)} coached {a.name}.", from_id=by)

    def model_options(self, agent_id: str) -> dict:
        a = self.live(agent_id)
        return {"choices": model_picker.options(self, a), "current": a.model_label}

    def change_models(self, by: str, who: list[str], model: str, origin_id: str | None = None,
                      said: list[str] | None = None, asked: str = "", confirmed: bool = False) -> dict:
        """The Chief of Staff changes staff models because the boss asked: the same personal choice the boss can make on a
        profile. who: ids, or "claude", "gpt", "local" or "everyone". Returns {changed: [(agent, before, after)], same,
        no: [(agent, their choices)]}. Nothing changes when a name or the request is wrong.

        The boss's words come from their request (a directive), or from a chat: said is what they just wrote there, and
        asked the Chief of Staff's own question right before it, which a plain yes answers. confirmed: they already said yes
        to exactly this change, put to them by Workforce (chat.py)."""
        if not self._is_comms(by):
            raise OrgError("Only the Chief of Staff can do this.")
        d = None
        if said is None and not confirmed:
            mine = [d for d in self.directives.values() if d.to_id == by and d.status == "open" and d.from_id == "human"]
            d = self.directives.get(origin_id or "") if origin_id else mine[0] if len(mine) == 1 else None
            if d not in mine:
                raise OrgError("Only when the boss asks for it. Which of the boss's requests is this? Give origin_directive_id"
                               + (": " + ", ".join(f"{x.id} ({x.text[:60]})" for x in mine) if mine else "; none is open."))
        if not (model or "").strip():
            raise OrgError("Say which model, e.g. 'Opus 5.6', or 'default'.")
        people = {}
        for w in who:
            group = w.strip().lower()
            for a in ([x for x in self.agents.values() if x.alive and group in ("everyone", model_picker.family(self.cfg, x))]
                      if group in ("everyone", "claude", "gpt", "local") else [self.live(w.strip())]):
                people[a.id] = a
        if not people:
            raise OrgError("That's nobody. Give agent ids, or 'claude', 'gpt', 'local' or 'everyone'.")
        groups = [w for w in who if w.strip().lower() in ("everyone", "claude", "gpt", "local")]
        # The version they'd really get, for "opus" too: the boss may have named another one.
        rows = [model_picker.find(model_picker.options(self, a), model) for a in people.values()]
        model = next((r["label"] for r in rows if r), model)
        scope = {"group": bool(groups), "several": len(people) > 1}
        if d:
            # A request from a chat has a title and a summary that staff wrote (chat.py): only the boss's own words count.
            said = [re.split(r"\n\n[^\n]+'s summary of that chat ", re.split(
                r"The boss's own words, from a chat with [^\n]*:\n", d.text, maxsplit=1)[-1])[0]]
            replies = [(q.text, q.answer) for q in self.questions.values() if q.from_id == by and q.request_id == d.id
                       and q.status == "answered" and q.answered_by == "human"]
        else:
            replies = [(asked, "\n".join(said))] if asked else []
        choices = {a.id: (model_picker.chosen(self.cfg, a), r) for a, r in zip(people.values(), rows)}
        if all(r and r["id"] and r["label"] == now for now, r in choices.values()):      # nothing to change, so nothing to ask
            return {"changed": [], "same": list(people.values()), "no": []}
        if not (confirmed or any(model_picker.asked_for(x, model, **scope) for x in [*said, *(a for _, a in replies)])
                or any(model_picker.said_yes(answer) and model_picker.asked_for(q, model, question=True, **scope)
                       for q, answer in replies)):
            whom = ", ".join(groups or [a.name for a in people.values()])
            where = f" in {d.id}" if d else ""
            how = (f"report_to_boss with needs_reply=true and directive_id {d.id}, " if d else "")
            raise NotAsked(f"The boss's own words{where} don't clearly ask for {model} for {whom}, so nothing was changed. If "
                           f"you think they want it, ask them first: {how}a yes-or-no question naming the model and who gets it. "
                           "After a yes, call this again.", model)
        out = {"changed": [], "same": [], "no": []}
        for a in people.values():
            rows = model_picker.options(self, a)
            row = model_picker.find(rows, model)
            before = model_picker.chosen(self.cfg, a)
            if row is None:
                out["no"].append((a, [r["label"] for r in rows if r["id"]]))
            elif row["id"] == a.model_choice or (row["id"] and row["label"] == before):
                out["same"].append(a)
            else:
                self.set_model(a.id, row["id"], by=by)
                out["changed"].append((a, before, model_picker.chosen(self.cfg, a)))
        if out["changed"]:
            self._feed("hr", f"{self.name_of(by)} changed models, as the boss asked: "
                       + "; ".join(f"{a.name} from {old} to {new}" for a, old, new in out["changed"]) + ".", from_id=by)
        return out

    def set_model(self, agent_id: str, choice: str, by: str = "human") -> Agent:
        """The boss's pick, from the dashboard or through change_models. Shared tier settings and running calls are
        untouched."""
        a = self.live(agent_id)
        selected = next((row for row in model_picker.options(self, a) if row["id"] == choice), None)
        if not selected:
            raise OrgError("That model is unavailable for this person. Reopen the list and choose another.")
        old = model_picker.chosen(self.cfg, a)
        a.model_choice = choice
        rt = self.runtimes[a.id]
        rt._providers.clear()
        tier = rt.effective_tier()
        if rt._pinned_tier and not self.whole_agent(a, tier) and not self.whole_agent(a, rt._pinned_tier):
            rt._pinned_tier = tier
        new = model_picker.chosen(self.cfg, a)
        who = "The boss" if by == "human" else f"{self.name_of(by)}, as the boss asked,"
        self.log(a, "system", f"{who} chose {new}." if choice else f"{who} restored the default model, {new}.")
        self.audit(by, "model", a.id, {"before": old, "after": new, "default": not choice})
        self.emit_agent(a)
        return a

    def set_tier(self, by: str, agent_id: str, tier: str, reason: str = "") -> Agent:
        from .config import tier_available
        a = self.live(agent_id)
        self._authorize(by, a.id)
        if tier not in self.cfg["tiers"]:
            raise OrgError(f"Unknown tier '{tier}'.")
        h = self.cfg["hiring"]
        allowed = (h["leader_tiers"] + [h["top_tier"]]) if a.kind == "leader" else h["worker_tiers"]
        if by not in ("human", "system") and tier not in allowed:
            raise OrgError(f"Tier '{tier}' isn't allowed for a {a.kind}. Options: {', '.join(allowed)}")
        tc = self.cfg["tiers"][tier]
        if a.kind == "leader" and tc.get("real_provider", tc["provider"]) in WORKER_ONLY:
            raise OrgError("Leaders can't use a whole-agent tier.")
        if not tier_available(self.cfg, tier):
            raise OrgError(f"Tier '{tier}' isn't available on this machine.")
        now = time.time()
        a.tier_moves = [m for m in a.tier_moves if now - m[0] < 1800]
        if by not in ("human", "system") and tier != a.tier:
            scheduler = ("Ollama and ComfyUI already take turns on the GPU: Workforce's scheduler holds model work while "
                         "an image job runs, and the other way round. Waiting for the GPU is normal and doesn't count "
                         "against anyone. Don't change tiers to avoid GPU conflicts; every switch to a Claude tier "
                         "spends Claude usage.")
            if infra.GPU_DODGE.search(reason or ""):
                raise OrgError(f"{scheduler} If you have a different reason to move {a.name}, give that one.")
            if len(a.tier_moves) >= 2 and tier in {m[1] for m in a.tier_moves}:
                raise OrgError(f"{a.name} has already been moved between tiers {len(a.tier_moves)} times in the last 30 "
                               f"minutes. {scheduler} Leave them on {a.tier} for now.")
        old = a.tier
        a.tier, a.provider, a.model = tier, tc["provider"], str(tc.get("model", ""))
        rt = self.runtimes.get(a.id)
        if rt:
            rt.effective_tier()
        if old != tier:
            a.tier_moves.append([now, old, tier])
        self.log(a, "system", f"Moved from tier {old} to {tier} by {self.name_of(by)}: {reason}")
        self.emit_agent(a)
        self._feed("hr", f"{self.name_of(by)} moved {a.name} from {old} to {tier}: {reason}", from_id=by)
        self.audit(by, "tier", a.id, {"before": old, "after": tier, "reason": reason})
        return a

    # ------------------------------------------------------------------ context watch and restarts
    def note_model_call(self, a: Agent, ctx_tokens: int, tier: str) -> None:
        """After each model call: how full the agent's context is, and whether its task looks like a runaway."""
        from .config import context_window
        if ctx_tokens > 0:
            gpt_backup.claude_worked(self, tier, a)
        if a.current_task_id:
            a.task_steps += 1
        if a.progress != a.progress_seen:
            a.progress_seen, a.progress_step = a.progress, a.task_steps
        if ctx_tokens > 0:
            win = context_window(self.cfg, tier)
            a.ctx_tokens, a.ctx_window = int(ctx_tokens), win
            a.ctx_pct = round(100.0 * ctx_tokens / win, 1) if win else 0.0
        self._watch_context(a, tier)
        self.emit_agent(a)

    def whole_agent(self, a: Agent, tier: str = "") -> bool:
        """Runs as a whole agent program (Claude Code, Codex, OpenClaw, Hermes), on its own tier or the one given. It
        keeps its own context in check, and a restart throws its whole session away."""
        from .config import real_provider
        return real_provider(self.cfg["tiers"].get(tier or a.effective_tier or a.tier, {})) in WORKER_ONLY

    def _watch_context(self, a: Agent, tier: str = "") -> None:
        lim = self.cfg["limits"]
        if a.stuck_infra or not a.alive:      # outages and GPU waits are never the agent's fault
            return
        t = self.tasks.get(a.current_task_id or "")
        # A whole-agent run looks after its own context, and a leader starts every turn from a fresh briefing: neither
        # is restarted or reported for its size. (Restarting Claude Code at a fixed size redid most of its work.)
        whole = self.whole_agent(a, tier)
        if whole or a.kind != "worker":
            a.ctx_alerted = False
            return self._watch_runaway(a, t, whole)
        warn, restart = float(lim.get("ctx_warn_pct") or 0), float(lim.get("ctx_restart_pct") or 0)
        warn_tok, compact_tok = int(lim.get("ctx_warn_tokens") or 0), int(lim.get("ctx_compact_tokens") or 0)
        # Whichever comes first: a share of the window, or a size in tokens (every step re-sends the whole context,
        # so a worker at 100K spends 100K tokens a step long before its window is full).
        over_restart = (restart and a.ctx_pct >= restart) or (compact_tok and a.ctx_tokens >= compact_tok)
        over_warn = (warn and a.ctx_pct >= warn) or (warn_tok and a.ctx_tokens >= warn_tok)
        if t and over_restart:
            if t.restarts < int(lim.get("max_ctx_restarts", 3)):
                self.compact(a.id, t.id, f"context {self._ctx_text(a)}")
                return
            if not a.ctx_alerted:
                a.ctx_alerted = True
                self._watch_alert(a, f"{a.name}'s context is {self._ctx_text(a)} on {t.id} \"{t.title}\", after "
                                     f"{t.restarts} automatic compactions. Consider splitting the task, cancel_task, or "
                                     f"asking {self.name_of(t.assigned_by)}.")
            return
        if over_warn:
            if not a.ctx_alerted:
                a.ctx_alerted = True
                when = " or ".join(([f"{compact_tok:,} tokens"] if compact_tok else []) + ([f"{restart:.0f}%"] if restart else []))
                # With the automatic compaction on there's nothing to decide yet: it's on their context watch, no wake-up.
                self._watch_alert(a, f"{a.name}'s context is {self._ctx_text(a)}"
                                     f"{' on ' + t.id + ' ' + repr(t.title) if t else ''}. "
                                     + (f"Workforce compacts a worker's context by itself at {when}: nothing to do now."
                                        if when else "restart_agent gives them a fresh context now."), wake=not when)
        elif a.ctx_alerted:
            a.ctx_alerted = False
        self._watch_runaway(a, t)

    def _watch_runaway(self, a: Agent, t: Task | None, whole: bool = False) -> None:
        why = self.runaway_reason(a, t)
        if why and not a.runaway:
            a.runaway = why
            boss = self.name_of(t.assigned_by)
            self._watch_alert(a, f"{a.name} looks like a runaway on {t.id} \"{t.title}\": {why}. Options: " + (
                f"ask {boss}, or cancel_task if the work is wasted. Don't restart them for this: it throws away their "
                "whole session and they start over." if whole else
                f"restart_agent (fresh context), cancel_task, or ask {boss}."))

    @staticmethod
    def _ctx_text(a: Agent) -> str:
        return f"{a.ctx_tokens:,} tokens" + (f" ({a.ctx_pct:.0f}% of {a.ctx_window:,})" if a.ctx_window else "")

    def compact(self, agent_id: str, task_id: str, reason: str) -> str:
        """Shrink a worker's context and keep it on its task. Workforce's own tool loop is compacted in place at its
        next step (a summary written by the worker's own model, plus handoff notes, replace the conversation). Any
        other run is restarted with a fresh context and handoff notes. The context watch never asks this for a step
        that ran on Claude Code, Codex, OpenClaw or Hermes: they keep their own context in check (see whole_agent)."""
        a = self.agents.get(agent_id)
        if not a or not a.alive or a.current_task_id != task_id or a.id in self._restarting:
            return ""
        self._restarting.add(a.id)
        rt = self.runtimes.get(a.id)
        if rt is not None and getattr(rt, "can_compact", lambda _t: False)(task_id):
            rt.compact_reason = reason
            return (f"{a.name}'s context will be compacted at their next step: a summary of the work so far and "
                    f"handoff notes replace the conversation. Same task, same run.")
        asyncio.get_running_loop().call_soon(self._auto_restart, a.id, task_id, reason)
        return f"{a.name} will be restarted with a fresh context and handoff notes."

    def note_compacted(self, a: Agent, t: Task, reason: str, before: int) -> None:
        self._restarting.discard(a.id)
        t.restarts += 1
        a.restarts += 1
        a.ctx_tokens, a.ctx_pct, a.ctx_alerted, a.runaway = 0, 0.0, False, ""
        a.progress_step = a.task_steps
        self.log(a, "system", f"COMPACTED context ({before:,} tokens) into a summary and handoff notes: {reason}")
        self.audit("system", "compact", a.id, {"reason": reason, "tokens_before": before}, task_id=t.id)
        self.emit_agent(a)
        self.emit_task(t)
        self._feed("hr", f"Workforce compacted {a.name}'s context ({before // 1000}K tokens) on {t.id} \"{t.title}\": "
                         f"{reason}. Same task, same run.", from_id="system")

    def median_task_tokens(self) -> int:
        used = sorted(t.tokens for t in self.tasks.values() if t.status == "done" and t.tokens > 0)
        return used[len(used) // 2] if len(used) >= 5 else 0

    def runaway_reason(self, a: Agent, t: Task | None) -> str:
        if not t or a.kind != "worker":
            return ""
        from .config import real_provider
        lim = self.cfg["limits"]
        n = int(lim.get("runaway_steps") or 0)
        # Claude Code, Codex, OpenClaw and Hermes can't report progress, so only Workforce's own tool loop is held to it.
        if n and not self.whole_agent(a) and a.task_steps - a.progress_step >= n:
            return f"{a.task_steps - a.progress_step} model calls without reporting progress"
        f = float(lim.get("runaway_token_factor") or 0)
        med = self.median_task_tokens() if f else 0
        if self.whole_agent(a) and ultra.active(self):
            f *= 3      # subagents and a review take several times the usual tokens
        if med and t.tokens > max(f * med, 50_000):
            return f"{t.tokens // 1000}k tokens so far, {t.tokens / med:.0f}x the median task"
        return ""

    def _watch_alert(self, a: Agent, text: str, wake: bool = True) -> None:
        """Tell the Chief of Staff (it watches context and runaways), or the agent's leader when there isn't one."""
        comms = self.comms_agent()
        if comms and comms.id != a.id:
            self.notify(comms.id, {"kind": "alert", "ref": a.id, "text": "CONTEXT WATCH: " + text}, wake=wake)
        else:
            self.notify(a.parent_id or "human", {"kind": "alert", "ref": a.id, "text": "CONTEXT WATCH: " + text}, wake=False)

    def _auto_restart(self, agent_id: str, task_id: str, reason: str = "") -> None:
        self._restarting.discard(agent_id)
        a = self.agents.get(agent_id)
        if a and a.alive and a.current_task_id == task_id:
            try:
                self.restart_agent(a.id, by="system", reason=reason or f"context {a.ctx_pct:.0f}% full", fresh=True)
            except OrgError:
                pass

    def restart_handoff(self, a: Agent, t: Task, reason: str, summary: str = "") -> str:
        lines = [f"You were restarted with a fresh context ({reason}). Your earlier conversation is gone: these notes "
                 f"replace it. Check the workspace for what you already made, and don't redo finished parts.",
                 f"Task: {t.id} \"{t.title}\". Progress you reported: {a.progress or 0}%."]
        if summary:
            lines.append("Summary of your work so far (written when your context was compacted):\n" + summary)
        qs = [q for q in self.questions.values() if q.from_id == a.id and q.status in ("open", "answered")
              and q.ts >= t.created_ts]
        if qs:
            from .decisions import saved
            lines.append("Your questions on it:\n" + "\n".join(
                f"- {q.text[:300]}" + (f" -> answer: {q.answer[:300]}" if q.answer else " (no answer yet)")
                + (f" (all of it: {saved(self, q)})" if saved(self, q) else "")
                for q in qs[-5:]))
        lines.append(self._handoff(a, reason="before the restart"))
        if t.handoff_notes:
            lines.append("Earlier handoff notes:\n" + t.handoff_notes[-1500:])
        return "\n\n".join(lines)

    def restart_agent(self, agent_id: str, *, by: str, reason: str = "", fresh: bool = False) -> str:
        """Give an agent a fresh context: stop its current run and give it the same task again, with handoff notes
        (task, progress, last actions, questions) instead of the long conversation. No firing, no replacement."""
        a = self.live(agent_id)
        if by == a.id:
            raise OrgError("You can't restart yourself.")
        if not self._is_comms(by):
            self._authorize(by, a.id)
        if by not in ("human", "system") and a.stuck_infra:
            raise OrgError(f"{a.name} is held up by {a.stuck_infra}, which a restart won't fix. Their work resumes, and "
                           f"blocked tasks are retried, when it's back.")
        reason = reason or "fresh context"
        t = self.tasks.get(a.current_task_id or "") if a.kind == "worker" else None
        rt = self.runtimes.get(a.id)
        if (not fresh and t is not None and t.open and rt is not None
                and getattr(rt, "can_compact", lambda _t: False)(t.id)):
            # Workforce's own tool loop: compact in place (summary + handoff notes), no need to stop the run.
            msg = self.compact(a.id, t.id, f"{reason} (asked by {self.name_of(by)})")
            if msg:
                self._feed("hr", f"{self.name_of(by)} asked for a fresh context for {a.name}: {reason}", from_id=by)
                self.audit(by, "restart", a.id, {"reason": reason, "how": "compact"}, task_id=t.id)
                return msg
        old_pct = a.ctx_pct
        a.ctx_tokens, a.ctx_pct, a.ctx_alerted, a.runaway = 0, 0.0, False, ""
        if t is None or not t.open:
            self.log(a, "system", f"Context reset by {self.name_of(by)}: {reason}")
            self.emit_agent(a)
            self.audit(by, "restart", a.id, {"reason": reason, "how": "meter reset"})
            if a.kind == "leader":
                return f"{a.name} is a leader: each turn already starts from a fresh briefing. Context meter reset."
            return f"{a.name} has no task running. Context meter reset; their next task starts fresh anyway."
        t.handoff_notes = self.restart_handoff(a, t, reason)
        t.restarts += 1
        a.restarts += 1
        a.task_steps = a.progress_step = 0
        a.current_task_id = None
        rt = self.runtimes.get(a.id)
        if rt:
            rt.abort_task(t.id)
        t.status, t.updated_ts = "queued", time.time()
        if t.id in a.queue:
            a.queue.remove(t.id)
        a.queue.insert(0, t.id)
        if rt:
            rt.wake()
        msg = (f"{self.name_of(by)} restarted {a.name} with a fresh context on {t.id} \"{t.title}\""
               f"{f' (context was {old_pct:.0f}% full)' if old_pct else ''}: {reason}")
        self.log(a, "system", f"RESTARTED with a fresh context by {self.name_of(by)}: {reason}")
        self.audit(by, "restart", a.id, {"reason": reason, "how": "fresh context", "context_pct": old_pct}, task_id=t.id)
        self.emit_task(t)
        self.emit_agent(a)
        self._feed("hr", msg, from_id=by)
        return msg + ". Same task, same person; handoff notes replace the old conversation."

    # ------------------------------------------------------------------ stuck detection
    def flag_stuck(self, a: Agent, reason: str) -> None:
        if not a.alive or a.stuck:
            return
        # A stall is never infrastructure: the reason may quote a refusal that mentions a rate limit or an outage.
        why = None if reason.startswith("Stalled") else (
            infra.cause(reason) or (infra.cause(a.activity) if reason.startswith("No activity") else None))
        a.stuck, a.stuck_reason = True, reason
        a.stuck_infra = why[1] if why else ""
        a.stuck_plain = plain.stuck(self, a)
        t = self.tasks.get(a.current_task_id or "")
        if why:
            # Infrastructure, not the agent: not counted, no auto-replace, and no new leader turn to spend on it.
            self.__dict__.setdefault("_held", {})[a.id] = (why[0], time.time())   # resume_held retries it when it's back
            self.log(a, "error", f"BLOCKED: {reason} ({why[1]}; not counted against {a.name})")
            self.emit_agent(a)
            self.notify(a.parent_id or "human", {"kind": "alert", "ref": a.id, "plain": a.stuck_plain, "text":
                        f"{a.name} ({a.id}) is held up by {why[1]}: {reason}. That's not {a.name}'s fault: don't fire, "
                        f"replace or re-tier them for it. Work resumes, and blocked tasks are retried, when it's back."},
                        wake=False)
            return
        a.times_stuck += 1
        self.log(a, "error", f"STUCK: {reason}")
        self.emit_agent(a)
        head = (f"ALERT: {a.name} ({a.id}, {a.title}, tier {a.tier}) looks stuck: {reason}."
                + (f" Current task: {t.id} \"{t.title}\"." if t else ""))
        text = head + " Options: send_message with guidance, reassign_task, or fire with replace=true (maybe a stronger tier)."
        self.notify(a.parent_id or "human", {"kind": "alert", "ref": a.id, "plain": a.stuck_plain, "text": text})
        comms = self.comms_agent()
        if (not a.parent_id and a.kind == "leader" and comms and comms.id != a.id and reason.startswith(("Stalled", "Repeating"))
                and not self.cfg["limits"].get("auto_replace_stuck")):
            # Nobody is above a top leader, so the boss would have to notice the alert. The Chief of Staff gets it
            # too and can write to them (message): say what to do next, or take it to the boss if it's theirs to decide.
            # Only for what a message can fix: a failing brain fails again the moment the message wakes it, and a
            # replaced leader is gone. Otherwise each lap would cost a Chief of Staff turn, for ever.
            self.notify(comms.id, {"kind": "alert", "ref": a.id, "text": head + " Nobody is above them, so this is "
                        "yours: send_message to them saying exactly what to do next (what the refusal asked for, if a "
                        "call of theirs was refused). Use report_to_boss only if the boss has to decide something."})
        if self.cfg["limits"].get("auto_replace_stuck"):
            asyncio.get_running_loop().call_soon(self._auto_replace, a.id, reason)

    def _auto_replace(self, agent_id: str, reason: str) -> None:
        a = self.agents.get(agent_id)
        if a and a.alive and a.stuck:
            try:
                self.fire(a.id, by="system", reason=f"Auto-replaced: {reason}", replace=True)
            except OrgError:
                pass

    def resume_held(self, now: float | None = None) -> list[str]:
        """A leader whose turn failed because Ollama, ComfyUI or the Claude limit was out stays in error with its events
        kept. Once that's back (the same test as blocked tasks), retry it. Workers come back through retry_blocked."""
        held = self.__dict__.get("_held") or {}
        now = now or time.time()
        done = []
        for aid, (service, ts) in list(held.items()):
            a = self.agents.get(aid)
            if not a or not a.alive or not a.stuck or not a.stuck_infra:
                held.pop(aid, None)
                continue
            tries = self.__dict__.setdefault("_held_tries", {}).get(aid, 0)
            if a.kind == "worker" or a.status != ERROR:
                continue
            if service == "claude" and gpt_backup.picks_up(self, a, model_picker.route(self.cfg, a), a.id, a.stuck_reason, ts, now):
                held.pop(aid, None)
                self.resume(a.id, by="system", reason="GPT is covering for Claude")
                done.append(a.id)
                continue
            if not self._svc_back(service, ts, tries, now):
                continue
            if tries and now - ts < float(self.cfg["limits"].get("infra_retry_s", 60)) * (2 ** (tries - 1)):
                continue                          # it failed again right after a retry: back off 1, 2, 4... minutes
            held.pop(aid, None)
            if tries >= int(self.cfg["limits"].get("infra_max_retries", 3)) + 2:
                self._feed("alert", f"{a.name} ({a.title}) keeps failing on {a.stuck_infra} even though it looks back up. "
                                    f"Retried {tries} times; leaving it for you: check that service, then press Retry.",
                           from_id="system")
                self._held_tries.pop(aid, None)
                continue
            self._held_tries[aid] = tries + 1
            why = a.stuck_infra
            self.resume(a.id, by="system", reason=f"{why} is over")
            self.log(a, "system", f"Trying again: {why} is over.")
            done.append(a.id)
        return done

    def unflag_stuck(self, a: Agent) -> None:
        if a.stuck:
            a.stuck, a.stuck_reason, a.stuck_plain, a.stuck_infra = False, "", "", ""
            self.log(a, "system", "No longer stuck.")
            self.emit_agent(a)

    @staticmethod
    def quiet_limit(a: Agent, tier: dict, default: float) -> float:
        """How long someone may be silent before they count as stuck. Claude Code says nothing while a command runs (ten
        minutes at most), and nothing at all while it waits for one it left running in the background, such as a long render."""
        if "stuck_after_s" in tier:
            return float(tier["stuck_after_s"])
        if tier.get("provider") != "claude_code":
            return default
        waits = ((a.activity or "").lstrip("* ").upper().startswith("WAITING FOR")
                 or any("running in background with ID" in l.text for l in list(a.log)[-6:]))
        return max(default, 3 * 3600 if waits else 900)

    def check_quiet(self, now: float) -> None:
        default = float(self.cfg["limits"]["stuck_after_s"])
        for a in list(self.agents.values()):
            tc = self.cfg["tiers"].get(a.effective_tier or a.tier, {})
            limit = default if self.cfg.get("mock_mode") else self.quiet_limit(a, tc, default)
            if a.alive and not a.stuck and a.status in ACTIVE_STATES and now - a.last_activity_ts > limit:
                self.flag_stuck(a, f"No activity for {int(now - a.last_activity_ts)}s while {a.status}")

    def _look_for_gpt(self) -> None:
        from .config import offer_gpt
        if offer_gpt(self.cfg):              # signed in to or out of ChatGPT since the last look
            for o in self.ledger.orgs:
                o.agents_changed()

    async def _watchdog(self) -> None:
        while True:
            await asyncio.sleep(2)
            now = time.time()
            checks = [("stuck staff", lambda: self.check_quiet(now)), ("ChatGPT sign-in", self._look_for_gpt)]
            if not self.ledger.restarting:       # nothing is nudged, retried or started while a restart waits
                checks += [
                    ("idle directives", lambda: self.check_idle_directives(now)),
                    ("idle staff", lambda: self.check_idle_capacity(now)),
                    ("blocked tasks", lambda: self.retry_blocked(now)),
                    ("held leaders", lambda: self.resume_held(now)),
                    ("GPT standing in", lambda: self._watch_claude(now)),
                    ("GPT's pace", lambda: gpt_pace.tick(self)),
                    ("GPT backup", lambda: gpt_backup.tick(self)), ("work GPT couldn't do", lambda: cover_failures.tick(self, now)),
                    ("budgets", lambda: budgets.tick(self, now)),
                    ("Claude handback", lambda: cover_review.due(self)),
                    ("roadmap", lambda: roadmaps.tick(self, now)),
                    ("wide research", self._research_tick),
                    ("waiting work", lambda: self.check_waiting_work(now)),
                    ("Ultra mode", self.check_ultra),
                    ("waiting questions", lambda: self.pass_overdue(now))]
            for name, tick in checks:
                try:   # one failing check never stops the watchdog
                    tick()
                except Exception as e:  # noqa: BLE001
                    self.log_watchdog_error(name, e)

    def _research_tick(self) -> None:
        from . import research
        research.tick(self)

    def log_watchdog_error(self, what: str, e: Exception) -> None:
        """A watchdog check failed: say so once per kind of error, and carry on."""
        errorlog.note("watchdog check", e)
        key = f"{what}:{type(e).__name__}:{e}"
        seen = self.__dict__.setdefault("_watchdog_errors", set())
        if key not in seen:
            seen.add(key)
            self._feed("alert", f"Watchdog: the {what} check failed ({type(e).__name__}: {e}); everything else carries on.",
                       from_id="system")

    # ------------------------------------------------------------------ work piling up on one worker
    def _waiting_work(self, a: Agent) -> list[Task]:
        """The queued tasks an assistant could help with: none while paused or held up by a service, and not the ones
        that wait for the boss."""
        rt = self.runtimes.get(a.id)
        if self.halted or not rt or rt.paused or a.stuck_infra:
            return []
        queued = [t for i in a.queue if (t := self.tasks.get(i)) and t.status == "queued" and t.assignee_id == a.id]
        return [t for t in queued if not t.waiting_for and not roadmaps.holds_start(self, t) and not gpt_pace.waits(self, a, t)
                and (t.research_only or not plans.waiting(self, self.directives.get(t.directive_id or "")))]

    def check_waiting_work(self, now: float | None = None) -> None:
        """Tell a leader when tasks pile up on one worker, so they can ask the boss about an assistant. No model call."""
        lim = self.cfg["limits"]
        most = int(lim.get("assist_hint_tasks", 3) or 0)
        if most <= 0:
            return
        now = now or time.time()
        was, since = self.__dict__.get("_piled_since", {}), {}     # task id -> waiting for that worker since (not saved)
        self._piled_since = since
        for a in list(self.agents.values()):
            waiting = (self._waiting_work(a) if a.alive and a.kind == "worker" and a.role_tag != "temp"
                       and not a.helps and not self.assistants(a.id) else [])
            for t in waiting:
                since[t.id] = was.get(t.id) if was.get(t.id, ("",))[0] == a.id else (a.id, now)
            wait = float(lim.get("assist_hint_wait_s", 900)) / (2 if ultra.active(self) else 1)
            waiting = [t for t in waiting if now - since[t.id][1] >= wait]
            if len(waiting) < most:
                continue
            waited = min(now - since[t.id][1] for t in waiting)
            lead = self.agents.get(a.parent_id or "")
            if (now - a.assist_told_ts < float(lim.get("assist_hint_again_s", 7 * 86400))
                    or not lead or not lead.alive or lead.kind != "leader" or self._over_budget(lead.id)
                    or len([r for r in self.reports(lead.id) if r.role_tag != "temp"]) >= ultra.max_reports(self)):
                continue
            a.assist_told_ts = now
            self.emit_agent(a)
            titles = ", ".join(f'"{t.title}"' for t in waiting[:5])
            more = f" and {len(waiting) - 5} more" if len(waiting) > 5 else ""
            what = ("If some are separate pieces, hire an assistant for them now (hire with assists): Ultra mode is on, so "
                    "don't ask the boss first." if ultra.active(self) else
                    "If some are separate pieces, ask the boss whether to hire an assistant for them, with "
                    "report_to_boss (needs_reply=true): say what the assistant would do and that it uses more AI. Hire "
                    "only on a yes.")
            self.notify(lead.id, {"kind": "system", "ref": a.id, "text":
                f"Work is piling up on {a.name} ({a.id}): {len(waiting)} tasks have waited for {int(waited // 60)} minutes or more: "
                f"{titles}{more}. {what} If the tasks must be done one after another, leave it."})

    # ------------------------------------------------------------------ stalls: open directives nobody is moving
    @staticmethod
    def _busy_inbox(a: Agent) -> bool:
        """Is something waiting in their inbox that will wake them? A quiet note (an FYI) doesn't count: it may sit unread
        for days, and counting it would switch off the stall and idle checks for everyone above."""
        return any(not e.get("quiet") for e in a.inbox)

    def directive_moving(self, d: Directive) -> bool:
        """Is anything still happening for this directive? Open tasks in the owner's team, briefs out with other
        leaders, a question waiting for an answer, or someone in the team busy."""
        if plans.pending(self, d) or kickoff.held(self, d) or roadmaps.with_boss(self, d) or checkins.held(self, d):
            return True   # waiting on the boss's answer to its plan, roadmap or kickoff questions: that's the boss's move, not a stall
        owner = d.to_id
        below = {x.id for x in self.subtree(owner)}
        team = below | {owner}
        if any(t.open and not parked.stalled(t) and (t.directive_id == d.id or t.assigned_by in team or t.assignee_id in below)
               for t in self.tasks.values()):
            return True
        # A brief belongs to one request, but may say it takes another along ("merge with dr_..."): both are under way.
        if any(b.status == "open" and (b.origin_id == d.id or (b.from_id == owner and takes_along(b.text, d.id)))
               for b in self.directives.values()):
            return True
        if any(q.status == "open" and q.from_id in team for q in self.questions.values()):
            return True
        return any(self.agents[x].status in (*ACTIVE_STATES, BLOCKED) or self._busy_inbox(self.agents[x]) for x in below)

    def _stale(self, d: Directive, now: float | None = None) -> bool:
        too_old = float(self.cfg["limits"].get("directive_stale_after_s", 3 * 86400) or 0)
        return bool(too_old) and (now or time.time()) - d.ts > too_old   # long-forgotten directives aren't chased

    def stalled_directives(self, a: Agent) -> list[Directive]:
        return [d for d in self.directives.values() if d.to_id == a.id and d.status == "open"
                and not self._stale(d) and not self.directive_moving(d)]

    def stalled_tasks(self, a: Agent) -> list[Task]:
        """Tasks a leader was given and nobody works on: nothing open below, no question out, nobody busy. A leader works
        only in its turns, so a task it says it handed over, but didn't, would wait for ever: whoever gave it out only
        sees an open task."""
        mine = [t for t in self.tasks.values() if t.assignee_id == a.id and t.open and not t.waiting_for]
        if not mine or self._busy_inbox(a):       # its next turn is on its way, perhaps for this very task
            return []
        below = {x.id for x in self.subtree(a.id)}
        team = below | {a.id}
        if (any(t.open and not parked.stalled(t) and (t.assigned_by in team or t.assignee_id in below) for t in self.tasks.values())
                or any(b.status == "open" and b.from_id in team for b in self.directives.values())
                or any(q.status == "open" and q.from_id in team for q in self.questions.values())
                or any(self.agents[x].status in (*ACTIVE_STATES, BLOCKED) or self._busy_inbox(self.agents[x]) for x in below)):
            return []
        return mine

    def stalled_note(self, a: Agent, d: Directive | Task) -> str:
        return self.task_stall_note(a, d) if isinstance(d, Task) else self.stall_note(a, d)

    def task_stall_note(self, a: Agent, t: Task) -> str:
        parts = [x for x in self.tasks.values() if x.parent_task_id == t.id and x.status == "done"]
        if parts:       # "hand it over" would have the same work done a second time
            last = max(parts, key=lambda x: x.updated_ts)
            return (f"SYSTEM CHECK: your task {t.id} \"{t.title}\" is still open and nobody is working on it. Your team already "
                    f"finished {len(parts)} part{'s' if len(parts) > 1 else ''} of it, last {last.id} \"{last.title}\":\n"
                    f"{quoted(last.result, 1500)}\nIs that what was asked for? Then finish yours now with complete_task. Is something "
                    "missing? Assign only that piece, and name it; never the whole task again. If it has to wait, use complete_task "
                    "with waiting_for. What you look up has to be read before you end your turn, not in the same step."
                    + self._refused_note(a))
        return (f"SYSTEM CHECK: your task {t.id} \"{t.title}\" is still open and nobody is working on it: no task is open in "
                "your team, whatever your last summary said. Hand it over now with assign_task, or finish it with complete_task "
                "(with waiting_for if it has to wait for something). Don't end your turn without one of those."
                + self._refused_note(a))

    def _report_target(self, a: Agent, d: Directive) -> str:
        comms = self.comms_agent()
        if d.origin_id and comms and comms.id != a.id:
            return f"{comms.name} ({comms.title}) with report_to_boss"
        return "the boss with report_to_boss"

    def stall_note(self, a: Agent, d: Directive) -> str:
        plan = kickoff.stall_note(self, d) or checkins.stall_note(self, d) or plans.stall_note(self, a, d)
        left = parked.naming(self, d)
        if plan:
            return plan + left + self._refused_note(a)
        team = "your team has nothing moving" if left else "your team's tasks are all done"
        return (f"SYSTEM CHECK: {team} and your directive {d.id} is still open: review the "
                f"results and report to {self._report_target(a, d)} (close_directive=true if it's delivered), or "
                f"assign the next tasks. Don't end your turn without one of those. If only the boss's OK is missing and they "
                f"dismissed that card, close it and say what is ready and waits for them: closing isn't approval, and they can "
                f"pick it up whenever they like.\nDirective {d.id}: {plans.clip_text(d.text, 600)}"
                + left + self._refused_note(a))

    def _refused(self, a: Agent) -> list[tuple[str, str]]:
        return [(n, e.removeprefix("ERROR:").strip()) for n, e in self.__dict__.get("_turn_refused", {}).get(a.id) or []][-3:]

    def _refused_note(self, a: Agent) -> str:
        """What the leader's last turn tried and was refused. A model can end its turn saying "assigned" after a refusal,
        and then waits for work nobody has: the wake-up says what really happened and what the refusal asked for."""
        r = self._refused(a)
        if not r:
            return ""
        return ("\nIn your last turn this was REFUSED, so it did not happen, whatever your summary said:\n"
                + "\n".join(f"- {n}: {e[:500]}" for n, e in r) + "\nDo what each refusal says; repeat a call only if the refusal tells you how.")

    def after_turn(self, a: Agent, tools_used: list[str], empty: bool, refused=()) -> None:
        """A leader's turn ended. If it left an open directive with nothing moving and didn't report, wake it again
        (up to limits.stall_retries times), then escalate as stuck. An empty reply (a local model ending its turn
        with nothing) counts toward the same cap. refused: (tool, why) for what the turn tried to do and couldn't."""
        self.__dict__.get("_held_tries", {}).pop(a.id, None)   # a turn ran: a later outage starts its retries afresh
        self.__dict__.setdefault("_turn_refused", {})[a.id] = list(refused)   # the idle check reads it long after: cleared below
        if not a.alive:
            return
        roadmaps.after_turn(self, a)
        asked = {"report_to_boss", "ask_boss", "submit_plan", "ask_kickoff", "check_in", "settle_check_in", "send_roadmap"} & set(tools_used)
        stalled = [] if asked else self.stalled_directives(a) or self.stalled_tasks(a)
        if not stalled and not empty:
            a.stalls = 0
            self._turn_refused.pop(a.id, None)      # it didn't stall: nothing for the idle check to repeat
            if a.stuck and a.stuck_reason.startswith("Stalled"):
                self.unflag_stuck(a)
            return
        a.stalls += 1
        self._dirty = True
        retries = int(self.cfg["limits"].get("stall_retries", 2))
        if not stalled:
            return   # an empty reply while work is still moving: counted, nothing to nudge
        d = stalled[0]
        task = isinstance(d, Task)
        if a.stalls <= retries:
            self.log(a, "system", f"Turn ended with {'task' if task else 'directive'} {d.id} open and nothing moving: waking it "
                                  f"again ({a.stalls}/{retries}).")
            self.notify(a.id, {"kind": "nudge", "ref": d.id, "text": self.stalled_note(a, d)})
            return
        self._escalate_stall(a, d)

    def _escalate_stall(self, a: Agent, d: Directive | Task) -> None:
        task = isinstance(d, Task)
        if not task and kickoff.ask_default(self, d):
            a.stalls = 0
            return
        tier = a.effective_tier or a.tier
        local = self.cfg["tiers"].get(tier, {}).get("real_provider", self.cfg["tiers"].get(tier, {}).get("provider")) == "ollama"
        why = (f"Stalled on {'task' if task else 'directive'} {d.id}: its team has nothing open, but it ended {a.stalls} turns in a row "
               f"without reporting or assigning the next tasks")
        if r := self._refused(a):       # the likely cause, for whoever reads the alert
            why += f". Its last {r[-1][0]} was refused: {r[-1][1][:300].rstrip('.')}"
        if local:
            why += (f". It runs on a local model ({tier}: {self.cfg['tiers'][tier].get('model', '?')}); a stronger "
                    f"tier (set_tier to manager, or fire with replace on a Claude tier) may fix this")
        self.flag_stuck(a, why)

    def check_idle_directives(self, now: float | None = None) -> None:
        """Open directives with nothing moving (directive_moving, per directive) for limits.directive_idle_after_s. Wake
        the owner of the oldest such directive once, then post one alert; one of either per that interval."""
        after = float(self.cfg["limits"].get("directive_idle_after_s", 300) or 0)
        if not after:
            return
        now = now or time.time()
        live = [d for d in self.directives.values() if d.status == "open" and d.to_id in self.agents
                and self.agents[d.to_id].alive and self.agents[d.to_id].status != PAUSED and not self._stale(d, now)
                and not plans.pending(self, d) and not roadmaps.with_boss(self, d) and not kickoff.held(self, d)]   # waiting for the boss's Go isn't idle
        quiet = self.__dict__.setdefault("_idle_quiet", {})     # directive id -> since when nothing has moved on it
        if getattr(self, "_idle_since", None) is None:     # when one was last chased; None after a start or a pause
            self._idle_since = now
            quiet.clear()
        asked = {q.request_id for q in self.questions.values() if q.status == "open"}   # asked by someone outside the team
        idle = [d for d in live if not (d.id in asked or self.directive_moving(d) or self._busy_inbox(self.agents[d.to_id])
                                        or self.agents[d.to_id].status in (*ACTIVE_STATES, BLOCKED))]
        for gone in set(quiet) - {d.id for d in idle}:
            del quiet[gone]
        for d in idle:
            quiet.setdefault(d.id, now)
        handled = self.__dict__.setdefault("_idle_handled", {})
        due = [d for d in idle if now - quiet[d.id] >= after and handled.get(d.id, 0) < 2]
        if not due or now - self._idle_since < after:
            return
        d = min(due, key=lambda x: x.ts)
        stage = handled.get(d.id, 0)
        self._idle_since = quiet[d.id] = now
        owner = self.agents[d.to_id]
        if stage == 0:
            handled[d.id] = 1
            self.log(owner, "system", f"Directive {d.id} idle for {int(after)}s with nothing open: waking its owner.")
            self.notify(owner.id, {"kind": "nudge", "ref": d.id, "text": self.stall_note(owner, d)})
        elif stage == 1:
            handled[d.id] = 2
            name = plain.request_title(self, d)
            self._feed("alert", f"Nothing is happening on {name}. {owner.title} was asked to report or hand out the next "
                                f"step, but nothing moved. Send {owner.title} a message saying what to do next, or close "
                                "the request if you no longer need it.", from_id="system", directive_id=d.id)

    def check_idle_capacity(self, now: float | None = None) -> None:
        """No directive from the boss, yet staff sit idle for a long while: wake the top leader to pick the next steps
        from the business plan. At most once per limits.self_direct_every_s, and only while Claude has room (the top
        leader usually runs on Claude)."""
        lim = self.cfg["limits"]
        after = float(lim.get("self_direct_after_s", 1800) or 0)
        if not after or self.cfg.get("mock_mode"):
            return
        now = now or time.time()
        top = next((a for a in self.top_leaders() if a.alive and a.role_tag != "comms"), None)
        if (not top or top.status != IDLE and top.status != WAITING or self._busy_inbox(top) or top.status == PAUSED
                or any(d.status == "open" for d in self.directives.values())
                or self.kickoff_next and (lim.get("kickoff_questions", False) or checkins.on(self))
                or any(q.checkin and q.status == "open" for q in self.questions.values())):     # a new business waits for its first request
            self._capacity_idle_since = None
            return
        idle = [a for a in self.agents.values() if a.alive and a.role_tag != "comms" and a.status == IDLE and not a.queue
                and not any(t.open and t.assignee_id == a.id for t in self.tasks.values())]
        if len(idle) < 2:
            self._capacity_idle_since = None
            return
        since = getattr(self, "_capacity_idle_since", None)
        if since is None:
            self._capacity_idle_since = now
            return
        last = getattr(self, "_capacity_nudged", 0.0)
        if now - since < after or now - last < float(lim.get("self_direct_every_s", 7200) or 7200):
            return
        from .recovery import room
        if self.runtimes.get(top.id) and self.runtimes[top.id].is_paid() and room(self, top, top.tier):
            return
        self._capacity_nudged = now
        names = ", ".join(f"{a.name}" for a in idle[:8]) + (f" and {len(idle) - 8} more" if len(idle) > 8 else "")
        from .goals import line as goal_line, most_urgent
        goal = most_urgent(self)
        goal_s = (f" Most urgent business goal: {goal_line(self, goal)[2:]}. Start with work that moves it."
                  if goal else "")
        self.log(top, "system", f"{len(idle)} people idle for {int((now - since) / 60)} min with no directive: waking the top leader.")
        self.notify(top.id, {"kind": "nudge", "text": (
            f"SYSTEM CHECK: {len(idle)} people on your team have had nothing to do for {int((now - since) / 60)}+ minutes "
            f"({names}), and the boss has no open directive. " + (
            f"Bring them what to do next, as options. {checkins.HOW} Until they choose, only finish what they already chose; "
            "start nothing new." if checkins.on(self) else
            "Don't wait: pick the next most valuable steps toward a "
            "finished, sellable product from your plan and assign them now, in parallel, to the idle people who fit. "
            "Build real things (no new plans or reviews of documents), spend no money and sign up for nothing. If truly "
            "nothing can move without the boss, ask ONE short question naming exactly what is blocked.") + goal_s)})

    # ------------------------------------------------------------------ persistence
    async def _saver(self) -> None:
        while True:
            await asyncio.sleep(3)
            if self._dirty:
                self._dirty = False
                try:
                    self.save_state()
                except OSError:
                    pass

    def save_state(self) -> None:
        if self.newer:
            return
        data = {
            "version": STATE_VERSION,
            "daily_tokens": self.daily_tokens,
            "agents": [{**a.to_dict(), "log": [e.to_dict() for e in list(a.log)[-150:]]} for a in self.agents.values()],
            "tasks": [t.to_dict() for t in self.tasks.values()],
            "questions": [q.to_saved() for q in self.questions.values()],
            "directives": [d.to_dict() for d in self.directives.values()],
            "feed": [f.to_dict() for f in self.feed],
            "lessons": self.lessons,
            "retired_lessons": sorted(self.retired_lessons)[-2000:],
            "reverted_lessons": {k: v for k, v in self.reverted_lessons.items()
                                 if time.time() - v < lesson_history.REVERT_HOLD_S},
            "brain": self.brain,
            "brain_declined": self.brain_declined,
            "goals": self.goals,
            "goal_proposals": self.goal_proposals,
            "eval_sets": self.eval_sets,
            "eval_proposals": self.eval_proposals,
            "routines": [r.to_state() for r in self.routines.values()],
            "boss_briefs": self.boss_briefs,
            "roadmaps": self.roadmaps,
            "artifacts": self.artifacts,
            "chats": self.chats,
            "settings": {"brain_mode": self.brain_mode, "local_reason": self.local_reason, "claude_usage": self.claude_usage,
                         "ultra": self.ultra, "ultra_auto": self.ultra_auto, "ultra_resting": self.ultra_resting,
                         "claude_daily_token_budget": self.cfg["limits"].get("claude_daily_token_budget", 0),
                         "claude_plan": self.ledger.plan, "claude_sub_log": self.ledger.sub_log,
                         "gpt_plan": self.ledger.gpt_plan, "gpt_week": self.ledger.gpt_week, "gpt_usage": self.ledger.gpt_usage,
                         "claude_limit": self.ledger.claude_limit, "gpt_cover_said": self.gpt_cover_said,
                         "cover_reviews": self.cover_reviews, "review_after": self.review_after, "gpt_standin": self.gpt_standin,
                         "claude_plan_local_pct": self.cfg["limits"].get("claude_plan_local_pct", 0),
                         "kickoff_next": self.kickoff_next,
                         "system": running.system(), "agent_system": self.agent_system,
                         "always_allowed": sorted([t, k] for t, k in self.always_allowed)},
            "company_budget": self.company_budget,
        }
        tmp = self.meta / "state.json.tmp"
        tmp.write_text(redact(json.dumps(data, default=str)), encoding="utf-8")
        os.replace(tmp, self.meta / "state.json")

    def load_state(self) -> bool:
        path = self.meta / "state.json"
        if not path.exists():
            return False
        data = json.loads(path.read_text(encoding="utf-8"))
        if is_newer(path):
            self.newer = True
            raise OrgError(NEWER)
        self.daily_tokens = data.get("daily_tokens") or daily_tokens.fresh()
        for d in data.get("agents", []):
            log = d.pop("log", [])
            a = Agent(**known(Agent, d))
            a.model_label = model_picker.label(model_picker.settings(self.cfg, a, a.effective_tier or a.tier))
            a.log = deque((LogEntry(**known(LogEntry, e)) for e in log), maxlen=2000)
            self.agents[a.id] = a
        for d in data.get("tasks", []):
            t = Task(**known(Task, d))
            if "first_started_ts" not in d and (t.status != "queued" or t.bounces or t.handoff_notes or t.result
                                                or t.restarts or t.recovery):
                t.first_started_ts = t.updated_ts or t.created_ts   # saved before this field: it had started already
            t.on_gpt = False      # nothing runs yet
            self.tasks[t.id] = t
        for d in data.get("questions", []):
            q = Question(**known(Question, d))
            self.questions[q.id] = q
        for d in data.get("directives", []):
            self.directives[d["id"]] = Directive(**known(Directive, d))
        for d in data.get("feed", []):
            self.feed.append(FeedItem(**known(FeedItem, d)))
        self.lessons = data.get("lessons", [])
        self.retired_lessons = set(data.get("retired_lessons") or [])
        rv = data.get("reverted_lessons")
        self.reverted_lessons = {str(k): float(v) for k, v in rv.items() if isinstance(v, (int, float))} \
            if isinstance(rv, dict) else {}
        lesson_history.migrate(self)         # lessons saved before history existed get their v1
        self.company_budget = dict(data.get("company_budget") or {})
        budgets.migrate(self)
        self.brain = [c for c in data.get("brain") or [] if isinstance(c, dict) and c.get("text")]
        self.brain_declined = [str(x) for x in data.get("brain_declined") or []]
        from . import goals as _goals
        self.goals = _goals.load(data.get("goals"))
        self.goal_proposals = _goals.load_proposals(data.get("goal_proposals"))
        from . import evals as _evals
        self.eval_sets = _evals.load(data.get("eval_sets"))
        self.eval_proposals = _evals.load_proposals(data.get("eval_proposals"))
        self.eval_runs = _evals.load_runs(self.meta)
        from .routines import load as load_routines
        self.routines = load_routines(data.get("routines"))
        from .boss_brief import load as load_briefs
        self.boss_briefs = load_briefs(data.get("boss_briefs"))
        self.roadmaps = roadmaps.load(data.get("roadmaps"))
        from .artifacts import load as load_artifacts
        self.artifacts = load_artifacts(data.get("artifacts"))
        from .chat import load as load_chats
        self.chats = load_chats(data.get("chats"))
        st = data.get("settings") or {}
        self.agent_system = dict(st.get("agent_system") or {})
        if was := st.get("system"):      # anyone with no word yet was last on the business's system
            for aid in self.agents:
                self.agent_system.setdefault(aid, was)
        if st:
            saved = st.get("brain_mode") or ("local" if st.get("local_only") else "auto")
            self.brain_mode = "local" if self.cfg.get("local_only") else saved
            self.local_reason = "config" if self.cfg.get("local_only") else st.get("local_reason")
            if self.local_reason is None and self.brain_mode == "local":   # saved before reasons were kept
                last = next((f.text for f in reversed(self.feed) if f.text.startswith("LOCAL mode (")), "")
                self.local_reason = last[len("LOCAL mode ("):].split("):", 1)[0]
            self.ultra, self.ultra_resting = bool(st.get("ultra")), bool(st.get("ultra_resting"))
            self.ultra_auto = self.ultra and bool(st.get("ultra_auto"))
            self.ledger.merge_saved(st.get("claude_usage"))
            self.ledger.merge_saved(st.get("gpt_usage"), gpt=True)
            self.always_allowed = {(str(t), str(k)) for t, k in st.get("always_allowed") or []}
            if st.get("claude_daily_token_budget") and not self.cfg["limits"].get("claude_daily_token_budget"):
                self.cfg["limits"]["claude_daily_token_budget"] = st["claude_daily_token_budget"]
            self.ledger.merge_saved_plan(st.get("claude_plan"), st.get("claude_sub_log"))
            self.ledger.merge_saved_gpt_plan(st.get("gpt_plan"))
            self.ledger.merge_saved_gpt_week(st.get("gpt_week"))
            self.ledger.claude_limit = self.ledger.claude_limit or st.get("claude_limit") or {}
            self.gpt_cover_said = st.get("gpt_cover_said") or {}
            self.cover_reviews = dict(list((st.get("cover_reviews") or {}).items())[-cover_review.MAX_RECORDS:])
            self.review_after = st.get("review_after") or 0.0
            self.gpt_standin = bool(st.get("gpt_standin"))
            self.kickoff_next = bool(st.get("kickoff_next"))
            if st.get("claude_plan_local_pct") and not self.cfg["limits"].get("claude_plan_local_pct"):
                self.cfg["limits"]["claude_plan_local_pct"] = st["claude_plan_local_pct"]
        self._recover(resume.RESTARTED, " ".join(filter(None, ["The system restarted.", resume.opening(self)])))
        self.feed.append(FeedItem(new_id("fd"), "system", "Company restored from saved state.", "system"))
        return True

    def _recover(self, task_note: str, leader_note: str) -> None:
        """Nobody is running any more (a restart, or the business was paused): put interrupted work back in line."""
        for q in self.questions.values():
            if q.status != "open":
                continue
            asker = self.agents.get(q.from_id)
            # A worker who will carry on their conversation is still waiting for this answer.
            kept = bool(asker and asker.kind == "worker" and not q.detached and resume.has(self, asker.current_task_id))
            if (self.halted or kept) and not q.gated_tool:   # paused: it can still be answered, and the answer waits for them
                t = self.tasks.get((asker and asker.kind == "worker" and asker.current_task_id) or "")
                if (q.future or kept) and t:
                    t.handoff_notes = (t.handoff_notes + "\n\n" if t.handoff_notes else "") + \
                        f"You asked {self.name_of(q.to_id)} ({q.id}): {q.text[:300]}\n{resume.ASKED_END}"
                if q.future or kept:
                    q.future, q.detached = None, True
            elif q.gated_tool or (asker and asker.kind == "worker" and not q.detached):
                q.status, q.closed_ts = "expired", time.time()   # nobody is waiting on it any more (a gated call asks again if still wanted)
        for a in self.agents.values():
            if not a.alive:
                continue
            a.stuck, a.stuck_reason, a.stuck_plain, a.stuck_infra = False, "", "", ""
            if a.status != PAUSED:
                a.status = IDLE
            if a.kind == "worker":
                if a.current_task_id and a.current_task_id in self.tasks:
                    t = self.tasks[a.current_task_id]
                    if t.open:
                        t.status = "queued"
                        t.handoff_notes = (t.handoff_notes + "\n\n" if t.handoff_notes else "") + \
                            task_note
                        a.queue.insert(0, t.id)
                a.current_task_id = None
                a.queue = [i for i in dict.fromkeys(a.queue) if i in self.tasks and self.tasks[i].open]
                for i in a.queue:
                    self.tasks[i].status = "queued"
            elif self.has_open_work(a) or a.inbox or any(d.status == "open" and d.to_id == a.id
                                                          for d in self.directives.values()):
                # Open tasks, unread messages, or a directive it was working on (a CEO writing the business plan):
                # wake it so the work carries on.
                tail = (" Review your briefing and make sure work is moving (including any open directive you were "
                        "working on).")
                if not any(tail in str(e.get("text", "")) for e in a.inbox):   # one is enough, however often
                    a.inbox.append({"ts": time.time(), "kind": "system", "text": leader_note + tail})

    # ------------------------------------------------------------------ snapshot
    def config_view(self) -> dict:
        from .config import resolve_local, tier_available
        tiers = {k: {"label": v.get("label", k), "provider": v.get("real_provider", v["provider"]), "model": v.get("model", ""),
                     "use_for": v.get("use_for", ""), "local_fallback": resolve_local(self.cfg, k),
                     "available": tier_available(self.cfg, k)} for k, v in self.cfg["tiers"].items()}
        return {"tiers": tiers, "hiring": self.cfg["hiring"], "mock": self.cfg.get("mock_mode", False),
                "workspace": str(self.root), "stuck_after_s": self.cfg["limits"]["stuck_after_s"],
                "ollama": self.cfg["ollama"].get("enabled"), "comfyui": self.cfg["comfyui"].get("enabled")}

    def agents_changed(self, note: str | None = None) -> None:
        """Tiers or installed agents changed (an install, or an agent you added): tell the dashboard and the company."""
        if note:
            self._feed("system", note, "system")
        self.bus.emit("config", self.config_view())
        self.bus.emit("settings", self.settings())
        self._dirty = True

    def snapshot(self) -> dict:
        return {
            "agents": [a.to_dict() for a in self.agents.values()],
            "tasks": [t.to_dict() for t in self.tasks.values()],
            "questions": [q.to_dict() for q in self.questions.values()],
            "directives": [d.to_dict() for d in self.directives.values()],
            "feed": [f.to_dict() for f in self.feed],
            "logs": {a.id: [e.to_dict() for e in list(a.log)[-80:]] for a in self.agents.values()},
            "settings": self.settings(),
            "compute": self.compute.status(),
            "lessons": self.lessons[-300:],
            "shared_lessons": self.shared.visible() if self.shared else [],
            "brain": self.brain,
            "goals": self.goals,
            "routines": [r.to_dict() for r in self.routines.values()],
            "config": self.config_view(),
        }
