"""Is a whole local agent (Hermes, OpenClaw) alive, and what is it doing?

Such a run prints nothing until it's finished, and one answer of a local model can take many minutes, so from outside a
slow run looks like a hung one. Two things tell them apart:

- Hermes' own log (`logs/agent.log` in its home): one line per model call and per tool. Only step numbers, sizes, times
  and tool names are taken from it, never what was asked or answered.
- Ollama: whether the run's model is loaded and answering (`ComputePool.model_state`). Only when Hermes uses one of the
  Ollamas on this computer that Workforce knows. With any other server, Workforce can't tell slow from stuck, and then it
  never ends the run.

Hermes does its work in a gateway process that its command starts in the background and that outlives the command. So
ending the command doesn't always end the work; `stop_gateway` asks Hermes itself to end it."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

from .agent_setup import hermes_config, hermes_settings
from .discover import is_local_url
from .secrets import scrubbed_env

SLOW_S = 120          # one step this long: say it's slow, not stuck
LONGEST_STEP = 6      # times stuck_after_s: the longest single step, even while the model looks busy (90 min at 900 s)
STOP_TIMEOUT_S = 45   # Hermes lets its gateway finish up for 30 s at most

_LINE = re.compile(r"^\S+ \S+ [A-Z]+ (?:\[(?P<session>[^\]\s]+)\] )?[\w.]+: (?P<text>.*)$")
_TURN = re.compile(r"conversation turn: session=(\S+) .*?msg=['\"](.*)$")
_CALL = re.compile(r"API call #\d+: .*?\bout=(\d+|\?).*?\blatency=([\d.]+)s")
_TOOL = re.compile(r"[Tt]ool ([\w.-]{1,40}) (?:completed|returned)")

_followed: set[str] = set()    # sessions of the runs being watched now, so one run isn't kept alive by another


def _port(url: str) -> int | None:
    """The port of an address on this computer, else None."""
    try:
        return (urlparse(url).port or 80) if is_local_url(url) else None
    except ValueError:
        return None


def local_model(ollamas=()) -> tuple[str, int | None]:
    """(model, context size) Hermes is set to use on one of `ollamas` (addresses) on this computer, or ('', None).
    Another server on this computer (LM Studio, llama.cpp) doesn't count: Ollama knows nothing about its models."""
    data = hermes_settings()
    try:
        model = data["model"]
        provider = str(model.get("provider") or "")
        # Hermes uses the model's own base_url for these two only; a saved provider ("custom:name") has its own.
        where = model if provider in ("custom", "ollama") else data["providers"][provider.removeprefix("custom:")]
        port = _port(str(where.get("base_url") or ""))
        if port is None or port not in {_port(u) for u in ollamas}:
            return "", None
        return str(model.get("default") or ""), int(model.get("context_length") or 0) or None
    except (KeyError, TypeError, ValueError, AttributeError):
        return "", None


def ago(s: float) -> str:
    return f"{int(s // 10) * 10} s" if s < 60 else f"{int(s // 60)} min"


def _plain(s: str) -> str:
    return re.sub(r"\W+", "", s.replace("\\n", " "))


class RunWatch:
    """Follows one run. `read()` takes in what's new in Hermes' log; `look()` says alive, dead or '' (can't tell)."""

    def __init__(self, prompt: str, model: str = "", limit: float = 900, hermes: bool = False):
        self.model, self.limit, self.hermes = model, limit, hermes
        self.want = _plain(prompt[:400])
        self.log: Path | None = hermes_config().parent / "logs" / "agent.log" if hermes else None
        self.pos, self.rest = self._size(), b""      # only what's written from now on
        self.session, self.steps, self.tool, self.speed = "", 0, "", 0.0
        self.heard = self.told = self.step_at = self.model_at = time.monotonic()
        self.state = ""

    def _size(self) -> int:
        try:
            return self.log.stat().st_size if self.log else 0
        except OSError:
            return 0

    def close(self) -> None:
        _followed.discard(self.session)

    def hear(self) -> None:
        """The run printed something: a sign of life."""
        self.heard = time.monotonic()

    def read(self) -> list[str]:
        """The steps finished since the last look, one plain line each."""
        size = self._size()
        if size < self.pos:             # Hermes started a new log file
            self.pos, self.rest = 0, b""
        if not self.log or size == self.pos:
            return []
        try:
            with self.log.open("rb") as f:
                f.seek(self.pos)
                data = self.rest + f.read(4_000_000)
                self.pos = f.tell()
        except OSError:
            return []
        *lines, self.rest = data.split(b"\n")
        return [s for raw in lines if (s := self._line(raw.decode("utf-8", errors="replace").rstrip()))]

    def _line(self, line: str) -> str:
        m = _LINE.match(line)
        if not m:
            return ""
        session, text = m["session"], m["text"]
        turn = _TURN.match(text)
        if turn and not self.session:
            said = _plain(turn[2].rstrip("'\"").rstrip("."))
            if len(said) >= 10 and self.want.startswith(said) and turn[1] not in _followed:
                self.session = turn[1]
                _followed.add(self.session)
                self.heard = self.step_at = time.monotonic()
            return ""
        if not session or not self.session or (session != self.session and session in _followed):
            return ""
        self.heard = time.monotonic()      # another session is ours too when Hermes moved a long chat to a new one
        if session != self.session:
            return ""
        if tool := _TOOL.match(text):
            self.tool = tool[1]
        elif call := _CALL.match(text):
            self.steps += 1
            self.step_at = time.monotonic()
            out, took = (0 if call[1] == "?" else int(call[1])), float(call[2])
            if out < 50 or took <= 0:      # too short to say how fast the model is
                return f"Step {self.steps} done in {took:.0f} s"
            self.speed = out / took
            return f"Step {self.steps} done in {took:.0f} s ({out} tokens, {self.speed:.0f} a second)"
        return ""

    def look(self, state: str) -> tuple[str, str]:
        """('alive' | 'dead' | '', what to show on the staff card). `state` is the model's, from compute.model_state.
        '' leaves it to the usual stuck check, which counts from the last 'alive'."""
        now, self.state = time.monotonic(), state
        new, self.told = self.heard > self.told, self.heard
        if state in ("busy", "loaded", "waiting"):
            self.model_at = now
        quiet = now - self.heard
        if not self.session:            # nothing to follow: only a model that's certainly answering is a sign of life
            if state == "busy" and quiet > SLOW_S:
                return "alive", f"No output for {ago(quiet)}, but its model is answering: slow, not stuck"
            if self.hermes:
                return "", (f"Hermes is starting ({ago(quiet)})" if quiet <= SLOW_S else
                            f"Hermes is running, but its log has shown no steps for {ago(quiet)}")
            return "", ""
        step, last = f"Step {self.steps + 1}", f" Last tool: {self.tool}." if self.tool else ""
        if state in ("", "loaded"):     # it may be loaded for someone else: only Hermes' log says something
            if quiet <= SLOW_S:
                return "alive" if new else "", f"{step}: working, {ago(now - self.step_at)} so far.{last}"
            why = ("Its model is loaded, but that may be for someone else" if state else
                   "Its model isn't known to run in this computer's Ollama")
            return "alive" if new else "", (f"{step}: nothing new in Hermes' log for {ago(quiet)}. {why}, so Workforce "
                                            f"can't tell if it's slow or stuck.{last}")
        unseen = now - max(self.heard, self.model_at)
        if unseen > self.limit or quiet > self.limit * LONGEST_STEP:
            return "dead", ""
        if unseen > SLOW_S:
            return "alive", (f"{step}: no sign of life for {ago(unseen)}. Workforce ends the run at "
                             f"{ago(self.limit)}.{last}")
        took = now - self.step_at
        if state == "waiting":
            return "alive", f"{step}: waiting for its turn on the GPU, {ago(took)} since the last step.{last}"
        if took < SLOW_S:
            return "alive", f"{step}: working, {ago(took)} so far.{last}"
        speed = f", about {self.speed:.0f} tokens a second" if self.speed else ""
        return "alive", f"{step}: working, {ago(took)} so far{speed}. Slow, not stuck.{last}"

    def why_dead(self) -> str:
        quiet = ago(time.monotonic() - self.heard)
        if self.state == "down":
            return f"Ollama is not reachable, and Hermes did nothing for {quiet}. Workforce ended the run."
        if self.state == "busy":
            return f"Hermes got no answer from its model for {quiet} on one step. Workforce ended the run."
        return (f"No sign of life from Hermes for {quiet}: no new step in its log, and its model wasn't working. "
                f"Workforce ended the run.")


def _own_gateway() -> bool:
    """Is Hermes' gateway one that its command started by itself, with at most one job? A gateway you run yourself, or
    one that's working for someone else too, is never stopped."""
    try:
        st = json.loads((hermes_config().parent / "gateway_state.json").read_text(encoding="utf-8"))
        return (st.get("gateway_state") == "running" and "--idle-exit" in st.get("argv", [])
                and int(st.get("active_agents") or 0) <= 1)
    except (OSError, ValueError, TypeError, AttributeError):
        return False


async def stop_gateway(cli: str) -> bool:
    """End the work of a Hermes run the clean way, with Hermes' own `gateway stop`. False when that isn't possible."""
    if not await asyncio.to_thread(_own_gateway):
        return False
    kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {}
    try:
        proc = await asyncio.create_subprocess_exec(
            cli, "gateway", "stop", "--interrupt", env=scrubbed_env(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, **kw)
    except OSError:
        return False
    try:
        return await asyncio.wait_for(proc.wait(), STOP_TIMEOUT_S) == 0
    except asyncio.TimeoutError:
        return False
    finally:
        if proc.returncode is None:
            proc.kill()
