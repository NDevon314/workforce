"""HTTP API for the Gallery: list the outputs agents wrote, approve them, or reject one with a reason. See artifacts.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import artifacts, guardrails
from .org import OrgError


class ApproveIn(BaseModel):
    paths: list[str]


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
        rules = guardrails.load(org)

        def findings(a):   # guardrail findings in the file as it is now (cached by size and time)
            try:
                return guardrails.file_findings(org, a["path"], rules) if a["kind"] != "image" else []
            except Exception:   # noqa: BLE001 - the gallery still lists it
                return []
        return {"artifacts": [{**artifacts.view(org, a), "findings": findings(a)} for a in rows], **artifacts.facets(org)}

    @r.post("/api/artifacts/approve", dependencies=[Depends(same_site)])
    async def approve(body: ApproveIn):
        org = cur_org()
        done = guard(lambda: artifacts.approve(org, body.paths, by="human"))
        return {"ok": True, "approved": [a["path"] for a in done]}

    @r.post("/api/artifacts/reject", dependencies=[Depends(same_site)])
    async def reject(body: RejectIn):
        org = cur_org()
        out = guard(lambda: artifacts.reject(org, body.path, body.reason, by="human"))
        return {"ok": True, "task_id": out["task_id"], "assignee_id": out["assignee_id"],
                "artifact": artifacts.view(org, out["artifact"])}

    return r
