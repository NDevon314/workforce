"""HTTP API for the Gallery: list the outputs agents wrote, and comment on, approve, set aside or reject them. See
artifacts.py."""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import artifacts, errorlog, guardrails
from .org import OrgError

FINDINGS_BUDGET_S = 2.0     # time the gallery listing spends scanning files it hasn't scanned before


class ApproveIn(BaseModel):
    paths: list[str]
    aside: list[str] = []


class AsideIn(BaseModel):
    paths: list[str]
    undo: bool = False


class CommentIn(BaseModel):
    path: str
    text: str


class RejectIn(BaseModel):
    path: str
    reason: str


def artifacts_router(cur_org, same_site) -> APIRouter:
    r = APIRouter()

    def guard(fn):
        try:
            return fn()
        except OrgError as e:
            raise HTTPException(404 if str(e).startswith("No output ") else 400, str(e))

    @r.get("/api/artifacts")
    async def list_artifacts(status: str = "", agent: str = "", task: str = "", kind: str = "", limit: int = 200):
        org = cur_org()
        if status and status not in artifacts.STATUSES:
            raise HTTPException(400, f"status is one of: {', '.join(artifacts.STATUSES)}.")
        rows = artifacts.query(org, status=status, agent=agent, task=task, kind=kind, limit=limit)
        others = artifacts.alternatives(org)
        views = [{**artifacts.view(org, a), "alternatives": others.get(a["path"], [])} for a in rows]

        def scan():
            """Guardrail findings in each file as it is now (cached by size and time). Runs off the event loop; once
            FINDINGS_BUDGET_S is used up, only cached results are given (a big PDF is parsed on a later load)."""
            rules = guardrails.load(org)
            deadline = time.monotonic() + FINDINGS_BUDGET_S
            out = []
            for v in views:
                try:
                    late = time.monotonic() > deadline
                    out.append([] if v["kind"] == "image" else
                               guardrails.file_findings(org, v["path"], rules, cached_only=late))
                except Exception as e:   # noqa: BLE001 - the gallery still lists it
                    errorlog.note("guardrail check for the gallery", e)
                    out.append([])
            return out

        found = await asyncio.to_thread(scan)
        guardrails.flush_alerts()
        return {"artifacts": [{**v, "findings": f} for v, f in zip(views, found)], **artifacts.facets(org)}

    @r.post("/api/artifacts/approve", dependencies=[Depends(same_site)])
    async def approve(body: ApproveIn):
        org = cur_org()
        done = guard(lambda: artifacts.approve(org, body.paths, by="human", aside=body.aside))
        return {"ok": True, "approved": [a["path"] for a in done]}

    @r.post("/api/artifacts/aside", dependencies=[Depends(same_site)])
    async def aside(body: AsideIn):
        done = guard(lambda: artifacts.set_aside(cur_org(), body.paths, by="human", undo=body.undo))
        return {"ok": True, "paths": [a["path"] for a in done]}

    @r.post("/api/artifacts/comment", dependencies=[Depends(same_site)])
    async def comment(body: CommentIn):
        org = cur_org()
        out = guard(lambda: artifacts.comment(org, body.path, body.text, by="human"))
        return {"ok": True, "task_id": out["task_id"], "assignee_id": out["assignee_id"],
                "assignee_name": org.name_of(out["assignee_id"]), "artifact": artifacts.view(org, out["artifact"])}

    @r.post("/api/artifacts/reject", dependencies=[Depends(same_site)])
    async def reject(body: RejectIn):
        org = cur_org()
        out = guard(lambda: artifacts.reject(org, body.path, body.reason, by="human"))
        return {"ok": True, "task_id": out["task_id"], "assignee_id": out["assignee_id"],
                "artifact": artifacts.view(org, out["artifact"])}

    return r
