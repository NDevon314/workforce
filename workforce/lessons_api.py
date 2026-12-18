"""HTTP API for playbook lesson history (lesson_history.py): read a lesson's versions with word diffs, edit it, revert
it to one version, and pin it so the memory clean-up leaves it alone."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import lesson_history
from .models import OrgError


class LessonEditIn(BaseModel):
    text: str | None = None
    topic: str | None = None
    triggers: list[str] | str | None = None
    why: str = ""


class RevertIn(BaseModel):
    v: int


class PinIn(BaseModel):
    pinned: bool = True


def lessons_router(cur_org, same_site) -> APIRouter:
    r = APIRouter()

    def guard(fn):
        try:
            return fn()
        except OrgError as e:
            raise HTTPException(404 if str(e).startswith("No lesson ") else 400, str(e))

    @r.get("/api/lessons/{lesson_id}/history")
    async def history(lesson_id: str):
        return guard(lambda: lesson_history.view(cur_org(), lesson_id))

    @r.post("/api/lessons/{lesson_id}/edit", dependencies=[Depends(same_site)])
    async def edit(lesson_id: str, body: LessonEditIn):
        return guard(lambda: lesson_history.edit(cur_org(), lesson_id, by="human", text=body.text, topic=body.topic,
                                                 triggers=body.triggers, why=body.why))

    @r.post("/api/lessons/{lesson_id}/revert", dependencies=[Depends(same_site)])
    async def revert(lesson_id: str, body: RevertIn):
        return guard(lambda: lesson_history.revert(cur_org(), lesson_id, body.v, by="human"))

    @r.post("/api/lessons/{lesson_id}/pin", dependencies=[Depends(same_site)])
    async def pin(lesson_id: str, body: PinIn):
        return guard(lambda: lesson_history.pin(cur_org(), lesson_id, body.pinned, by="human"))

    return r
