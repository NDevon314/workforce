"""HTTP API for routines (recurring tasks): list, add, change, delete, run now. See routines.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import routines
from .org import OrgError


class RoutineIn(BaseModel):
    title: str
    brief: str
    assignee_id: str
    schedule: str


class RoutinePatch(BaseModel):
    enabled: bool | None = None
    schedule: str | None = None
    title: str | None = None
    brief: str | None = None
    assignee_id: str | None = None
    hook_queue: bool | None = None     # webhook calls queue up while the last run is open, instead of being skipped


def routines_router(cur_org, same_site) -> APIRouter:
    r = APIRouter()

    def guard(fn):
        try:
            return fn()
        except OrgError as e:
            raise HTTPException(404 if str(e).startswith("No routine ") else 400, str(e))

    @r.get("/api/routines")
    async def list_routines():
        return {"routines": [x.to_dict() for x in cur_org().routines.values()], "examples": routines.EXAMPLES}

    @r.post("/api/routines", dependencies=[Depends(same_site)])
    async def add(body: RoutineIn):
        return guard(lambda: routines.create(cur_org(), by="human", title=body.title, brief=body.brief,
                                             assignee_id=body.assignee_id, schedule=body.schedule)).to_dict()

    @r.patch("/api/routines/{rid}", dependencies=[Depends(same_site)])
    async def change(rid: str, body: RoutinePatch):
        return guard(lambda: routines.update(cur_org(), rid, by="human", enabled=body.enabled, schedule=body.schedule,
                                             title=body.title, brief=body.brief, assignee_id=body.assignee_id,
                                             hook_queue=body.hook_queue)).to_dict()

    @r.delete("/api/routines/{rid}", dependencies=[Depends(same_site)])
    async def delete(rid: str):
        guard(lambda: routines.cancel(cur_org(), rid, by="human"))
        return {"ok": True}

    @r.post("/api/routines/{rid}/run", dependencies=[Depends(same_site)])
    async def run(rid: str):
        return guard(lambda: routines.run_now(cur_org(), rid, by="human")).to_dict()

    return r
