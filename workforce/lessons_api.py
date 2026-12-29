"""HTTP API for playbook lesson history (lesson_history.py): read a lesson's versions with word diffs, edit it, revert
it to one version, and pin it so the memory clean-up leaves it alone. Also the Playbook all businesses share
(shared_playbook.py): share a lesson, and approve, decline, edit or stop sharing one."""
from __future__ import annotations

from typing import Literal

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


class ShareIn(BaseModel):
    suggest: bool = False       # put it on the waiting list instead of sharing it straight away


class ToolIn(BaseModel):
    id: str


class SharedTextIn(BaseModel):
    text: str


def lessons_router(cur_org, same_site) -> APIRouter:
    r = APIRouter()

    def guard(fn):
        try:
            return fn()
        except OrgError as e:
            raise HTTPException(404 if str(e).startswith(("No lesson ", "No shared lesson ")) else 400, str(e))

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

    # ------------------------------------------------------------------ shared by all businesses
    @r.get("/api/found-tools")
    async def tools_found():
        found = cur_org().found_tools
        return {"tools": sorted(found.visible(), key=lambda e: -e["ts"]) if found else []}

    @r.post("/api/found-tools/remove", dependencies=[Depends(same_site)])
    async def tool_remove(body: ToolIn):
        cur_org().found_tools.remove(body.id)
        return {"ok": True}

    def shared():
        org = cur_org()
        if not org.shared:
            raise OrgError("There's no shared Playbook here.")
        return org, org.shared

    @r.post("/api/lessons/{lesson_id}/share", dependencies=[Depends(same_site)])
    async def share(lesson_id: str, body: ShareIn):
        def go():
            org, sp = shared()
            l = next((l for l in org.lessons if l.get("id") == lesson_id), None)
            if not l:
                raise OrgError(f"No lesson {lesson_id}")
            return sp.add(org, l["topic"], l["text"], l.get("triggers"), suggested=body.suggest)
        return guard(go)

    @r.post("/api/shared-lessons/{entry_id}/edit", dependencies=[Depends(same_site)])
    async def shared_edit(entry_id: str, body: SharedTextIn):
        def go():
            org, sp = shared()
            return sp.edit(org, entry_id, body.text)
        return guard(go)

    @r.post("/api/shared-lessons/{entry_id}/approve", dependencies=[Depends(same_site)])
    async def shared_approve(entry_id: str, body: SharedTextIn):
        def go():
            org, sp = shared()
            return sp.approve(org, entry_id, body.text)
        return guard(go)

    @r.post("/api/shared-lessons/{entry_id}/{action}", dependencies=[Depends(same_site)])
    async def shared_action(entry_id: str, action: Literal["decline", "retire"]):
        def go():
            org, sp = shared()
            return getattr(sp, action)(org, entry_id)
        return guard(go)

    return r
