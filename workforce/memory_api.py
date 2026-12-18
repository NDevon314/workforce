"""HTTP API for the memory clean-up (memory.py): status, run now, undo the last one."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from . import memory


def memory_router(cur_org, same_site) -> APIRouter:
    r = APIRouter()

    @r.get("/api/memory")
    async def status():
        return memory.status(cur_org())

    @r.post("/api/memory/consolidate", dependencies=[Depends(same_site)])
    async def consolidate():
        """Start a clean-up now (no waiting for a quiet GPU or the every-few-hours limit). It runs in the background;
        the result goes to the feed."""
        try:
            memory.start_now(cur_org())
        except memory.CleanupError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "started": True}

    @r.post("/api/memory/undo", dependencies=[Depends(same_site)])
    async def undo():
        try:
            return {"ok": True, "text": memory.undo(cur_org())}
        except memory.CleanupBusy as e:
            raise HTTPException(409, str(e))
        except memory.CleanupError as e:
            raise HTTPException(400, str(e))

    return r
