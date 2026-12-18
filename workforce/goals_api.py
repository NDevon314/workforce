"""HTTP API for business goals: list, add, edit, delete, and update progress. See goals.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import goals
from .org import OrgError


class GoalIn(BaseModel):
    text: str
    metric: str = ""
    target: float | None = None
    current: float | None = None
    due: str = ""
    owner_id: str = ""
    notes: str = ""


class GoalPatch(BaseModel):
    id: str
    text: str | None = None
    metric: str | None = None
    target: float | None = None      # send null to make it a yes/no goal
    current: float | None = None
    due: str | None = None           # "" clears the date
    status: str | None = None
    owner_id: str | None = None      # "" clears the owner
    notes: str | None = None


class ProgressIn(BaseModel):
    id: str
    current: float | None = None
    status: str | None = None
    note: str = ""


def goals_router(cur_org, same_site) -> APIRouter:
    r = APIRouter()

    def guard(fn):
        try:
            return fn()
        except OrgError as e:
            raise HTTPException(404 if str(e).startswith("No goal ") else 400, str(e))

    @r.get("/api/goals")
    async def list_goals():
        org = cur_org()
        return {"goals": org.goals, "statuses": goals.STATUSES, "summary": goals.summary(org),
                "in_prompts": goals.prompt_block(org), "today": goals.today()}

    @r.post("/api/goals", dependencies=[Depends(same_site)])
    async def add(body: GoalIn):
        return guard(lambda: goals.add(cur_org(), body.text, metric=body.metric, target=body.target,
                                       current=body.current or 0, due=body.due, owner_id=body.owner_id,
                                       notes=body.notes, by="human"))

    @r.patch("/api/goals", dependencies=[Depends(same_site)])
    async def edit(body: GoalPatch):
        kw = {k: getattr(body, k) for k in ("text", "metric", "current", "due", "status", "owner_id", "notes")}
        if "target" in body.model_fields_set:
            kw["target"] = body.target
        return guard(lambda: goals.update(cur_org(), body.id, by="human", **kw))

    @r.post("/api/goals/progress", dependencies=[Depends(same_site)])
    async def progress(body: ProgressIn):
        return guard(lambda: goals.progress(cur_org(), body.id, by="human", current=body.current,
                                            status=body.status or None, note=body.note))

    @r.delete("/api/goals", dependencies=[Depends(same_site)])
    async def delete(id: str):
        guard(lambda: goals.delete(cur_org(), id, by="human"))
        return {"ok": True}

    return r
