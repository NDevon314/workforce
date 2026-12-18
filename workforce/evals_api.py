"""HTTP API for eval sets: sets and cases (add, edit, delete), a case from a finished task, runs in the background,
and the run history with a comparison to the run before. See evals.py."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import evals
from .org import OrgError


class SetIn(BaseModel):
    name: str
    role: str = ""
    target: str = ""


class SetPatch(BaseModel):
    name: str | None = None
    role: str | None = None
    target: str | None = None


class CaseIn(BaseModel):
    title: str
    instructions: str = ""
    grader: dict | str


class CasePatch(BaseModel):
    title: str | None = None
    instructions: str | None = None
    grader: dict | str | None = None


class RunIn(BaseModel):
    tier: str | None = None


def _status(msg: str) -> int:
    if msg.startswith(("No eval set ", "No case ", "No task ")):
        return 404
    if msg.startswith(("An eval run is already going", "No eval run is going")):
        return 409
    return 400


def evals_router(cur_org, same_site) -> APIRouter:
    r = APIRouter()

    def guard(fn):
        try:
            return fn()
        except OrgError as e:
            raise HTTPException(_status(str(e)), str(e))

    async def checked(grader):
        """Clean the grader; a new regex is also tried on long text in a separate process, off the event loop."""
        g = guard(lambda: evals.clean_grader(grader))
        if g["type"] == "regex":
            try:
                await asyncio.to_thread(evals.probe_regex, g["pattern"])
            except OrgError as e:
                raise HTTPException(400, str(e))
        return g

    @r.get("/api/evals")
    async def list_sets():
        org = cur_org()
        return {"sets": [evals.set_summary(org, s) for s in org.eval_sets], "running": evals.running(org),
                "tiers": evals.chat_tiers(org.cfg), "judge_tier": evals.JUDGE_TIER, "graders": evals.GRADERS}

    @r.post("/api/evals", dependencies=[Depends(same_site)])
    async def add_set(body: SetIn):
        return guard(lambda: evals.add_set(cur_org(), body.name, role=body.role, target=body.target, by="human"))

    @r.get("/api/evals/{set_id}")
    async def get_set(set_id: str):
        return guard(lambda: evals.detail(cur_org(), set_id))

    @r.patch("/api/evals/{set_id}", dependencies=[Depends(same_site)])
    async def edit_set(set_id: str, body: SetPatch):
        return guard(lambda: evals.update_set(cur_org(), set_id, by="human", name=body.name, role=body.role,
                                              target=body.target))

    @r.delete("/api/evals/{set_id}", dependencies=[Depends(same_site)])
    async def delete_set(set_id: str):
        guard(lambda: evals.delete_set(cur_org(), set_id, by="human"))
        return {"ok": True}

    @r.post("/api/evals/{set_id}/cases", dependencies=[Depends(same_site)])
    async def add_case(set_id: str, body: CaseIn):
        guard(lambda: evals.get(cur_org(), set_id))
        g = await checked(body.grader)
        return guard(lambda: evals.add_case(cur_org(), set_id, body.title, body.instructions, g, by="human"))

    @r.patch("/api/evals/{set_id}/cases/{case_id}", dependencies=[Depends(same_site)])
    async def edit_case(set_id: str, case_id: str, body: CasePatch):
        guard(lambda: evals.get_case(evals.get(cur_org(), set_id), case_id))
        g = await checked(body.grader) if body.grader is not None else None
        return guard(lambda: evals.update_case(cur_org(), set_id, case_id, by="human", title=body.title,
                                               instructions=body.instructions, grader=g))

    @r.delete("/api/evals/{set_id}/cases/{case_id}", dependencies=[Depends(same_site)])
    async def delete_case(set_id: str, case_id: str):
        guard(lambda: evals.delete_case(cur_org(), set_id, case_id, by="human"))
        return {"ok": True}

    @r.post("/api/evals/{set_id}/cases/from_task/{task_id}", dependencies=[Depends(same_site)])
    async def case_from_task(set_id: str, task_id: str):
        return guard(lambda: evals.case_from_task(cur_org(), set_id, task_id, by="human"))

    @r.post("/api/evals/{set_id}/cancel", dependencies=[Depends(same_site)])
    async def cancel(set_id: str):
        org = cur_org()
        guard(lambda: evals.get(org, set_id))
        return {"ok": True, "cancelled": guard(lambda: evals.cancel(org, set_id, by="human"))}

    @r.post("/api/evals/{set_id}/run", dependencies=[Depends(same_site)])
    async def run(set_id: str, body: RunIn | None = None):
        tier = body.tier if body else None
        return {"ok": True, "running": guard(lambda: evals.start_run(cur_org(), set_id, tier=tier or None, by="human"))}

    return r
