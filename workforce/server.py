from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .config import ROOT
from .metrics import Metrics
from .org import Org, OrgError
from .tools.base import ToolError, safe_path

STATIC = ROOT / "static"


class DirectiveIn(BaseModel):
    text: str
    to_id: str | None = None


class TextIn(BaseModel):
    text: str


class FireIn(BaseModel):
    reason: str = "Fired by the boss"
    replace: bool = False
    tier: str | None = None


class HireIn(BaseModel):
    kind: str = "leader"
    tier: str | None = None
    title: str
    specialty: str = ""
    name: str | None = None
    parent_id: str | None = None
    first_task: str | None = None   # optional: give them work right away


class LayerIn(BaseModel):
    over: list[str]
    title: str
    specialty: str = ""
    tier: str | None = None


class MoveIn(BaseModel):
    new_parent_id: str | None = None


class PromoteIn(BaseModel):
    title: str
    tier: str | None = None


class BudgetIn(BaseModel):
    tokens: int | None = None


class SettingsIn(BaseModel):
    local_only: bool | None = None
    brain_mode: str | None = None
    claude_daily_token_budget: int | None = None


class TierIn(BaseModel):
    tier: str
    reason: str = "Set by the boss"


class LessonIn(BaseModel):
    topic: str
    text: str


class AnswerIn(BaseModel):
    answer: str


def create_app(cfg: dict) -> FastAPI:
    org = Org(cfg)
    metrics = Metrics(org)

    def full_snapshot() -> dict:
        snap = org.snapshot()
        snap["metrics"] = metrics.compute()
        return snap

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await org.start(load=not cfg.get("fresh"))
        mtask = asyncio.get_running_loop().create_task(metrics.run_forever())
        yield
        mtask.cancel()
        await org.stop()

    app = FastAPI(title="Workforce", lifespan=lifespan)
    app.state.org = org
    from .setup_api import same_site, setup_router; app.include_router(setup_router(lambda: org))  # noqa: E702
    from .files_api import files_router; app.include_router(files_router(lambda: org, same_site))  # noqa: E702
    # Phone and remote access: sign-in for anything not coming from this computer (see auth.py, remote.py).
    from .auth import AuthMiddleware  # noqa: E402
    from .remote import remote_router; app.include_router(remote_router(lambda: cfg, same_site))  # noqa: E702
    app.add_middleware(AuthMiddleware)
    app.state.metrics = metrics

    def guard(fn):
        try:
            return fn()
        except (OrgError, ToolError) as e:
            raise HTTPException(400, str(e))

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.get("/api/state")
    async def state():
        return JSONResponse(full_snapshot())

    @app.get("/api/metrics")
    async def get_metrics():
        return JSONResponse(metrics.compute())

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()
        q = org.bus.subscribe()
        try:
            await sock.send_text(json.dumps({"type": "snapshot", "data": full_snapshot()}, default=str))
            while True:
                ev = await q.get()
                batch = [ev]
                while not q.empty() and len(batch) < 200:
                    batch.append(q.get_nowait())
                await sock.send_text(json.dumps({"type": "batch", "data": batch}, default=str))
        except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            pass
        finally:
            org.bus.unsubscribe(q)

    @app.post("/api/directives")
    async def directive(body: DirectiveIn):
        d = guard(lambda: org.directive(body.text, body.to_id or None))
        return d.to_dict()

    @app.post("/api/hire")
    async def hire(body: HireIn):
        def go():
            a = org.hire(kind=body.kind, tier=body.tier or None, title=body.title, specialty=body.specialty,
                         parent_id=body.parent_id or None, by="human", name=body.name)
            if body.first_task:
                if a.kind == "leader":
                    org.directive(body.first_task, to_id=a.id)
                else:
                    org.assign(by="human", assignee_id=a.id, title=body.first_task[:80], instructions=body.first_task)
            elif a.kind == "leader":
                org.notify(a.id, {"kind": "system", "text": f"The boss hired you directly as {a.title}. Charter: {a.specialty}. "
                                  "Plan how you'll staff this, and start your notebook. Real work arrives as directives or assignments."})
            if a.parent_id:
                org.notify(a.parent_id, {"kind": "system", "text": f"The boss hired {a.name} ({a.title}) onto your team."}, wake=False)
            return a
        return guard(go).to_dict()

    @app.post("/api/agents/{agent_id}/message")
    async def message(agent_id: str, body: TextIn):
        guard(lambda: org.message("human", agent_id, body.text))
        return {"ok": True}

    @app.post("/api/agents/{agent_id}/fire")
    async def fire(agent_id: str, body: FireIn):
        fired, repl = guard(lambda: org.fire(agent_id, by="human", reason=body.reason, replace=body.replace,
                                              new_tier=body.tier or None))
        return {"fired": fired.id, "replacement": repl.id if repl else None}

    @app.post("/api/agents/{agent_id}/pause")
    async def pause(agent_id: str):
        guard(lambda: org.pause(agent_id))
        return {"ok": True}

    @app.post("/api/agents/{agent_id}/resume")
    async def resume(agent_id: str):
        guard(lambda: org.resume(agent_id))
        return {"ok": True}

    @app.post("/api/agents/{agent_id}/move")
    async def move(agent_id: str, body: MoveIn):
        guard(lambda: org.move(agent_id, body.new_parent_id or None, by="human"))
        return {"ok": True}

    @app.post("/api/agents/{agent_id}/promote")
    async def promote(agent_id: str, body: PromoteIn):
        return guard(lambda: org.promote(agent_id, by="human", title=body.title, tier=body.tier or None)).to_dict()

    @app.post("/api/agents/{agent_id}/budget")
    async def budget(agent_id: str, body: BudgetIn):
        guard(lambda: org.set_budget(agent_id, body.tokens))
        return {"ok": True}

    @app.post("/api/insert_layer")
    async def insert_layer(body: LayerIn):
        return guard(lambda: org.insert_layer(body.over, title=body.title, specialty=body.specialty,
                                              tier=body.tier or None, by="human")).to_dict()

    @app.post("/api/settings")
    async def settings(body: SettingsIn):
        if body.claude_daily_token_budget is not None:
            org.set_claude_budget(body.claude_daily_token_budget)
        if body.local_only is not None:
            guard(lambda: org.set_local_only(body.local_only, reason="Set by the boss"))
        if body.brain_mode is not None:
            guard(lambda: org.set_brain_mode(body.brain_mode, reason="Set by the boss"))
        return org.settings()

    @app.get("/api/recommend")
    async def recommend(task: str = ""):
        from .recommend import recommend as rec
        return rec(org, task)

    @app.get("/api/playbook")
    async def playbook():
        p = org.root / "PLAYBOOK.md"
        return {"text": p.read_text(encoding="utf-8") if p.exists() else "", "lessons": org.lessons}

    @app.post("/api/lessons")
    async def add_lesson(body: LessonIn):
        return org.record_lesson("human", body.topic, body.text)

    @app.post("/api/agents/{agent_id}/guidance")
    async def guidance(agent_id: str, body: TextIn):
        guard(lambda: org.coach("human", agent_id, body.text))
        return {"ok": True}

    @app.post("/api/agents/{agent_id}/tier")
    async def set_tier(agent_id: str, body: TierIn):
        return guard(lambda: org.set_tier("human", agent_id, body.tier, body.reason)).to_dict()

    @app.get("/api/agents/{agent_id}/log")
    async def agent_log(agent_id: str):
        a = org.agents.get(agent_id)
        if not a:
            raise HTTPException(404)
        return [e.to_dict() for e in a.log]

    @app.post("/api/questions/{qid}/answer")
    async def answer(qid: str, body: AnswerIn):
        guard(lambda: org.answer(qid, by="human", answer=body.answer))
        return {"ok": True}

    @app.post("/api/tasks/{task_id}/cancel")
    async def cancel(task_id: str, body: TextIn):
        guard(lambda: org.cancel_task(task_id, by="human", reason=body.text))
        return {"ok": True}

    @app.get("/api/files")
    async def files(path: str = "."):
        p = guard(lambda: safe_path(org.root, path))
        if not p.is_dir():
            raise HTTPException(404)
        out = []
        for c in sorted(p.iterdir(), key=lambda c: (c.is_file(), c.name.lower())):
            if c.name.startswith((".workforce", ".upload-", ".edit-")) or c.name in (".git", "node_modules", "__pycache__"):
                continue
            out.append({"name": c.name, "path": str(c.relative_to(org.root)), "dir": c.is_dir(),
                        "size": c.stat().st_size if c.is_file() else None, "mtime": c.stat().st_mtime})
        return out

    @app.get("/api/file")
    async def file(path: str):
        p = guard(lambda: safe_path(org.root, path))
        if not p.is_file():
            raise HTTPException(404)
        return FileResponse(p)

    return app
