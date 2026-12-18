"""HTTP API for the Brain (facts every agent reads): list, add, edit/pin/approve, delete. See brain.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import brain
from .org import OrgError


class FactIn(BaseModel):
    text: str
    category: str = "other"
    source: str = "boss"
    pinned: bool = False


class FactPatch(BaseModel):
    id: str
    text: str | None = None
    category: str | None = None
    pinned: bool | None = None
    approved: bool | None = None


def brain_router(cur_org, same_site) -> APIRouter:
    r = APIRouter()

    def guard(fn):
        try:
            return fn()
        except OrgError as e:
            raise HTTPException(404 if str(e).startswith("No Brain fact ") else 400, str(e))

    @r.get("/api/brain")
    async def list_facts():
        org = cur_org()
        return {"facts": org.brain, "categories": brain.CATEGORIES, "max_chars": brain.MAX_TEXT,
                "in_prompts": brain.prompt_block(org)}

    @r.post("/api/brain", dependencies=[Depends(same_site)])
    async def add(body: FactIn):
        return guard(lambda: brain.add(cur_org(), body.text, body.category, source=body.source or "boss", by="human",
                                       pinned=body.pinned))

    @r.patch("/api/brain", dependencies=[Depends(same_site)])
    async def change(body: FactPatch):
        return guard(lambda: brain.update(cur_org(), body.id, by="human", text=body.text, category=body.category,
                                          pinned=body.pinned, approved=body.approved))

    @r.delete("/api/brain", dependencies=[Depends(same_site)])
    async def delete(id: str):
        guard(lambda: brain.delete(cur_org(), id, by="human"))
        return {"ok": True}

    return r
