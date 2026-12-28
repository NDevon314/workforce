"""Restart at a good moment: nobody starts anything new, whoever is in the middle of something gets to a place to stop,
then Workforce closes. Workers' conversations are kept (resume.py), so they carry on where they stopped.

While it waits, `ledger.restarting` is true: every business shares the ledger, and each place that starts work looks at
it. This is not a pause: nobody's saved state says they're paused."""
from __future__ import annotations

import asyncio
import importlib
import inspect
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from . import discover

LOOK_S = 0.5
CANT_STOP = "Workforce was started in a way it can't stop itself: press Ctrl+C in its window."
CANT_START = "This copy of Workforce can't start itself again yet. Restart with start_again off, then open it again."


def close_workforce(app, companies, keep_helpers: bool, why: str) -> bool:
    """Save and close the app (the Quit button, and a restart). keep_helpers leaves Ollama and ComfyUI running.
    False when this copy can't stop itself."""
    stop = getattr(app.state, "request_exit", None)
    if stop is None:
        return False
    if keep_helpers:
        app.state.keep_helpers = True
        app.state.close_helpers = False
    discover.quit_log(f"{why} requested. keep_helpers={app.state.keep_helpers}.")
    for o in companies.active_orgs():
        o.save_state()
    asyncio.get_running_loop().call_later(0.5, stop)   # let this reply reach the page first
    return True


def _starter():
    return getattr(importlib.import_module("workforce.app"), "start_new_copy", None)


class Restarter:
    def __init__(self, app, companies):
        self.app, self.companies = app, companies
        self.deadline: float | None = None
        self.start_again = self.keep_helpers = self.closing = False
        self._job: asyncio.Task | None = None
        self._said: tuple | None = None

    @property
    def active(self) -> bool:
        return self.deadline is not None

    def waiting(self) -> list[dict]:
        """Who Workforce is still waiting for."""
        out = []
        for org in self.companies.active_orgs():
            for rt in list(org.runtimes.values()):
                if rt.agent.alive and (doing := rt.busy_with()):
                    out.append({"business": org.company_name, "name": rt.agent.name, "doing": doing})
            for aid, live in getattr(org, "chat_live", {}).items():
                if live.get("typing") and aid in org.agents:
                    out.append({"business": org.company_name, "name": org.agents[aid].name, "doing": "Writing you a reply"})
        return out

    def status(self) -> dict:
        return {"active": self.active, "waiting": self.waiting() if self.active else [],
                "deadline_ts": self.deadline, "closing": self.closing}

    def _emit(self) -> None:
        s = self.status()
        key = (s["active"], s["closing"], s["deadline_ts"], [(w["business"], w["name"]) for w in s["waiting"]])
        if key != self._said:
            self._said = key
            for org in self.companies.active_orgs():
                org.bus.emit("restart", s)

    def begin(self, minutes: float, start_again: bool, keep_helpers: bool = False) -> dict:
        """Start waiting. Asked again while waiting, only the deadline changes."""
        if not self.closing:
            if not self.active:
                if getattr(self.app.state, "request_exit", None) is None:
                    raise ValueError(CANT_STOP)
                if start_again and _starter() is None:
                    raise ValueError(CANT_START)
                self.start_again, self.keep_helpers = start_again, start_again or keep_helpers
                self.companies.ledger.restarting = True
            self.deadline = time.time() + minutes * 60
            if not self._job or self._job.done():
                self._job = asyncio.get_running_loop().create_task(self._run(), name="restart")
            self._emit()
        return self.status()

    def cancel(self) -> dict:
        """Everyone carries on, those stopped at a step included."""
        if self.closing:
            raise ValueError("Workforce is already closing.")
        if self.active:
            self._job.cancel()
            self._carry_on()
        return self.status()

    def _carry_on(self) -> None:
        self.deadline = self._job = None
        self.companies.ledger.restarting = False
        for org in self.companies.active_orgs():
            for rt in list(org.runtimes.values()):
                rt.wake()
            if getattr(org, "chat_wake", None):
                org.chat_wake.set()
        self._emit()

    async def _run(self) -> None:
        while time.time() < self.deadline and self.waiting():
            self._emit()
            await asyncio.sleep(LOOK_S)
        self.closing = True
        self._emit()
        try:
            if self.start_again:
                started = _starter()()
                if inspect.isawaitable(started):
                    started = await started
                if started is False:
                    raise RuntimeError("the new copy didn't start")
            close_workforce(self.app, self.companies, self.keep_helpers, "Restart" if self.start_again else "Quit when ready")
        except Exception as e:  # noqa: BLE001 - better to stay open than to close with nothing to come back
            self.closing = False
            self._carry_on()
            for org in self.companies.active_orgs():
                org._feed("alert", f"Workforce didn't restart: it couldn't start a new copy ({e}). Everyone is carrying on.",
                          from_id="system")


class RestartWhenIn(BaseModel):
    minutes: float = Field(5, ge=0, le=1440)     # 0: now
    start_again: bool = True
    keep_helpers: bool = False      # with start_again off, for an update: Ollama and ComfyUI finish what they're doing


def restart_router(restarter: Restarter, same_site) -> APIRouter:
    r = APIRouter()

    def guard(fn):
        try:
            return fn()
        except ValueError as e:
            raise HTTPException(400, str(e))

    @r.get("/api/restart")
    async def status():
        return restarter.status()

    @r.post("/api/restart", dependencies=[Depends(same_site)])
    async def begin(body: RestartWhenIn | None = None):
        body = body or RestartWhenIn()
        return guard(lambda: restarter.begin(body.minutes, body.start_again, body.keep_helpers))

    @r.delete("/api/restart", dependencies=[Depends(same_site)])
    async def cancel():
        return guard(restarter.cancel)

    return r
