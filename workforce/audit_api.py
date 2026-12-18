"""The audit log (who did what, read back from .workforce/audit.jsonl) and directive task trees (every task done for
a directive, nested the way the work was delegated)."""
from __future__ import annotations

import csv
import io
import json
import time

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from . import plans

MAX_LIMIT = 10_000


def read_audit(org, agent: str = "", action: str = "", since: float | None = None, limit: int = 200) -> list[dict]:
    """Audit lines, newest first. agent matches who acted or who it was done to; action is one name or a
    comma-separated list; since is a Unix time."""
    path = org.meta / "audit.jsonl"
    if not path.exists():
        return []
    actions = {a.strip() for a in (action or "").split(",") if a.strip()}
    limit = max(1, min(int(limit or 200), MAX_LIMIT))
    out: list[dict] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    for raw in reversed(lines):
        try:
            e = json.loads(raw)
        except ValueError:
            continue   # a line cut short by a crash
        if since is not None and float(e.get("ts") or 0) < since:
            break      # lines are written in time order
        if actions and e.get("action") not in actions:
            continue
        if agent and agent not in ((e.get("actor") or {}).get("id"), (e.get("entity") or {}).get("id")):
            continue
        out.append(e)
        if len(out) >= limit:
            break
    return out


def audit_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["time", "actor_id", "actor", "action", "entity_id", "entity", "task_id", "detail"])
    for e in rows:
        actor, entity = e.get("actor") or {}, e.get("entity") or {}
        w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(e.get("ts") or 0))),
                    actor.get("id", ""), actor.get("name", ""), e.get("action", ""), entity.get("id", ""),
                    entity.get("name", ""), e.get("task_id") or "", json.dumps(e.get("detail") or {}, default=str)])
    return buf.getvalue()


def directive_family(org, did: str) -> list[str]:
    """The directive plus every brief written from it (Chief of Staff briefs have origin_id = the boss's directive)."""
    out, stack = [], [did]
    while stack:
        cur = stack.pop()
        if cur in out:
            continue
        out.append(cur)
        stack.extend(d.id for d in org.directives.values() if d.origin_id == cur)
    return out


def directive_tree(org, did: str) -> dict:
    d = org.directives.get(did)
    if not d:
        raise KeyError(did)
    fam = directive_family(org, did)
    tasks = {t.id: t for t in org.tasks.values() if t.directive_id in fam}
    kids: dict[str | None, list] = {}
    for t in tasks.values():
        parent = t.parent_task_id if t.parent_task_id in tasks else None
        kids.setdefault(parent, []).append(t)

    def node(t, seen: frozenset) -> dict:
        a = org.agents.get(t.assignee_id or "")
        children = [node(c, seen | {t.id}) for c in sorted(kids.get(t.id, []), key=lambda x: x.created_ts)
                    if c.id not in seen]
        return {"id": t.id, "title": t.title, "status": t.status, "assignee_id": t.assignee_id,
                "assignee": a.name if a else None, "assigned_by": t.assigned_by,
                "assigned_by_name": org.name_of(t.assigned_by), "directive_id": t.directive_id,
                "tokens": t.tokens, "tokens_total": t.tokens + sum(c["tokens_total"] for c in children),
                "created_ts": t.created_ts, "updated_ts": t.updated_ts, "children": children}

    roots = [node(t, frozenset()) for t in sorted(kids.get(None, []), key=lambda x: x.created_ts)]
    origin = org.directives.get(d.origin_id or "")
    return {"directive": {"id": d.id, "text": d.text, "status": d.status, "to_id": d.to_id, "to": org.name_of(d.to_id),
                          "origin_id": d.origin_id, "origin_text": origin.text if origin else None,
                          "briefs": [x for x in fam if x != d.id], "ts": d.ts, "closed_ts": d.closed_ts},
            "plan": plans.view(org, did),
            "tasks": roots,
            "totals": {"tasks": len(tasks), "done": sum(1 for t in tasks.values() if t.status == "done"),
                       "open": sum(1 for t in tasks.values() if t.open),
                       "failed": sum(1 for t in tasks.values() if t.status == "failed"),
                       "tokens": sum(t.tokens for t in tasks.values())}}


def audit_router(cur_org) -> APIRouter:
    r = APIRouter()

    @r.get("/api/audit")
    async def get_audit(agent: str = "", action: str = "", since: float | None = None, limit: int = 200):
        return {"entries": read_audit(cur_org(), agent, action, since, limit)}

    @r.get("/api/audit.csv")
    async def get_audit_csv(agent: str = "", action: str = "", since: float | None = None, limit: int = MAX_LIMIT):
        body = audit_csv(read_audit(cur_org(), agent, action, since, limit))
        return Response(body, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="workforce-audit.csv"'})

    @r.get("/api/directives/{did}/tree")
    async def get_tree(did: str):
        try:
            return directive_tree(cur_org(), did)
        except KeyError:
            raise HTTPException(404, f"No directive {did}")

    return r
