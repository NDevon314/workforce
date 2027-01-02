from __future__ import annotations

import asyncio
import contextvars
import json
import mimetypes
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs

from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import discover, errorlog, gpt_plan, history, roadmaps, running, storage_place
from .companies import Companies, CompanyError
from .config import ROOT
from .org import NEWER, OrgError
from .tools.base import ToolError, safe_path

STATIC = ROOT / "static"


class DirectiveIn(BaseModel):
    text: str
    to_id: str | None = None
    plan: bool = False        # "Plan first": the leader's plan needs the boss's Go before work goes out


class TextIn(BaseModel):
    text: str


class RetireIn(BaseModel):
    reason: str = ""


class GpuReserveIn(BaseModel):
    minutes: float = 30       # 0 ends the reservation
    why: str = ""


class RestartIn(BaseModel):
    reason: str = "Restarted by the boss with a fresh context"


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
    cost_usd: float | None = None
    period: str | None = None      # day | week | month | total (blank keeps the current one)


class SettingsIn(BaseModel):
    local_only: bool | None = None
    brain_mode: str | None = None
    ultra: bool | None = None
    ultra_auto: bool | None = None      # true: on, by the pace of the Claude plan. false: on without it, or off as it was
    claude_daily_token_budget: int | None = None
    claude_plan_local_pct: float | None = None


class ModelIn(BaseModel):
    choice: str


class TierIn(BaseModel):
    tier: str
    reason: str = "Set by the boss"


class LessonIn(BaseModel):
    topic: str
    text: str
    triggers: list[str] | str | None = None


class TriggersIn(BaseModel):
    triggers: list[str] | str = []


class TaskIn(BaseModel):
    title: str
    instructions: str = ""
    done_checks: list | str | None = None   # definition of done: list of checks, or one per line (donechecks.py)


class AnswerIn(BaseModel):
    answer: str
    note: str = ""


class CompanyIn(BaseModel):
    name: str
    brief: str = ""
    skip_questions: bool = False   # just start: no kickoff questions (kickoff.py)


class QuitIn(BaseModel):
    keep_helpers: bool = False


class ViewIn(BaseModel):
    view: str


class RestoreIn(BaseModel):
    path: str
    id: str
    now: str | None = None      # /api/history's "now" when the boss looked: refused if the file changed since


class NameIn(BaseModel):
    name: str


# Which business a request is for: the X-Company header, or ?company= (links, images, the WebSocket).
_current: contextvars.ContextVar[str | None] = contextvars.ContextVar("company", default=None)


def _company_from_scope(scope) -> str | None:
    for k, v in scope.get("headers") or []:
        if k == b"x-company":
            return v.decode("latin-1").strip() or None
    q = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
    return (q.get("company") or [None])[0] or None


class _Current:
    """Stands in for the business selected by the current request (so every route stays a plain org.x call)."""

    def __init__(self, resolve):
        object.__setattr__(self, "_resolve", resolve)

    def __getattr__(self, name):
        return getattr(self._resolve(), name)

    def __setattr__(self, name, value):
        setattr(self._resolve(), name, value)


def create_app(cfg: dict) -> FastAPI:
    errorlog.start(cfg)
    companies = Companies(cfg)

    def cur_id() -> str:
        cid = _current.get()
        return cid if cid in companies.orgs else companies.default_id

    def cur_org():
        return companies.get(cur_id())

    org = _Current(cur_org)
    metrics = _Current(lambda: companies.metrics[cur_id()])

    def full_snapshot() -> dict:
        from .decisions import dashboard_questions
        snap = org.snapshot()
        snap["questions"] = list(dashboard_questions(org, snap["questions"]))
        snap["recovery_ms"] = app.state.recovery_ms
        snap["metrics"] = metrics.compute()
        cid = cur_id()
        snap["company"] = {k: companies.meta[cid].get(k) for k in ("id", "name", "color")}
        snap["companies"] = companies.list()
        return snap

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        errorlog.watch_server()   # here: uvicorn has set up its own logging by now
        if app.state.mark_running:
            app.state.recovery_ms = running.mark(companies.base, True)      # before any business writes anything
        await companies.start(load=not cfg.get("fresh"))
        updates.start()
        backups.start()
        managing = asyncio.create_task(app.state.manager.run_forever())
        app.state.push.start()   # says what waits when the phone's quiet hours end
        app.state.on_start()   # find Ollama/ComfyUI, set up OpenClaw/Hermes (in the background)
        marker = companies.base / "running.json"
        host = cfg["server"].get("bound_host") or "127.0.0.1"
        host = "127.0.0.1" if host in ("0.0.0.0", "::") else host
        marking = (asyncio.create_task(running.keep(marker, cfg["server"]["bound_port"], app.state.server, host))
                   if app.state.mark_running else None)
        yield
        discover.quit_log("Shutdown started. Saving businesses before stopping helpers.")
        if marking:
            marking.cancel()
            running.remove(marker)   # first, so a slow or stuck shutdown isn't taken for a crash
        _setup.closing = True
        managing.cancel()
        updates.stop()
        backups.stop()
        app.state.push.stop()
        storage_place.stop()     # a copy to a new folder carries on at the next start
        gpt_plan.stop()          # a reading of the ChatGPT plan's limits is never waited for
        await companies.stop()
        if app.state.mark_running:
            running.mark(companies.base, False)     # only now that the businesses are saved
        try:
            if not app.state.close_helpers:
                reason = "quick restart requested" if app.state.keep_helpers else "demo or unmanaged server"
                discover.quit_log(f"Leaving helpers open. Reason: {reason}.")
            elif not app.state.serving():
                discover.quit_log("Leaving helpers open. This server never started listening.")
            else:
                closed = await asyncio.to_thread(discover.stop_helpers, cfg, companies.compute.hosts)
                if closed:
                    print("Closed " + " and ".join(closed) + ".")
            discover.quit_log("Shutdown finished.")
        except Exception as exc:
            discover.quit_log(f"Helper shutdown interrupted ({type(exc).__name__}).")
            raise
        finally:
            running.release(app.state.only_copy)   # businesses are saved, a waiting copy may start
            errorlog.stop()

    @asynccontextmanager
    async def watched(app: FastAPI):
        done = errorlog.watch_freezes(asyncio.get_running_loop())
        try:
            async with lifespan(app):
                yield
        finally:
            done.set()

    app = FastAPI(title="Workforce", lifespan=watched)
    app.state.companies = companies
    app.state.keep_helpers = False
    app.state.close_helpers = False   # the real app turns this on: quitting closes Ollama and ComfyUI too
    app.state.serving = lambda: True  # ...but not one that never got its port: another program may be using them
    app.state.recovery_ms = 0
    app.state.mark_running = False    # and this: running.json is there while it runs (see running.py)
    app.state.only_copy = -1          # ...and this: what running.only_copy() returned
    app.state.org = companies.orgs[companies.default_id]
    app.state.metrics = companies.metrics[companies.default_id]

    class SelectCompany:
        """Pick the business for each request; an unknown or archived one gets a clear error, not the wrong company."""

        def __init__(self, asgi):
            self.asgi = asgi

        async def __call__(self, scope, receive, send):
            if scope["type"] not in ("http", "websocket"):
                return await self.asgi(scope, receive, send)
            cid = _company_from_scope(scope)
            if (cid and cid not in companies.orgs and scope["type"] == "http" and scope["path"].startswith("/api/")
                    and not scope["path"].startswith("/api/companies")):
                body = json.dumps({"detail": NEWER if cid in companies.newer else
                                   "That business isn't running (archived or removed).",
                                   "code": "unknown_company"}).encode()
                await send({"type": "http.response.start", "status": 409,
                            "headers": [(b"content-type", b"application/json")]})
                await send({"type": "http.response.body", "body": body})
                return
            token = _current.set(cid if cid in companies.orgs else None)
            try:
                await self.asgi(scope, receive, send)
            finally:
                _current.reset(token)

    app.add_middleware(SelectCompany)
    from .setup_api import same_site, setup_router
    _setup = setup_router(cur_org, companies.active_orgs)
    app.include_router(_setup)
    app.state.on_start = _setup.on_start
    from .files_api import files_router; app.include_router(files_router(cur_org, same_site))  # noqa: E702
    from .import_api import import_router; app.include_router(import_router(cur_org, same_site, companies))  # noqa: E702
    from .routines_api import routines_router; app.include_router(routines_router(cur_org, same_site))  # noqa: E702
    from .manager import Manager, manager_router
    app.state.manager = Manager(companies)
    app.include_router(manager_router(app.state.manager, same_site))
    from .drafts import Drafts, drafts_router; app.include_router(drafts_router(Drafts(companies), same_site))  # noqa: E702
    from .boss_brief import boss_brief_router; app.include_router(boss_brief_router(cur_org, same_site))  # noqa: E702
    from .audit_api import audit_router; app.include_router(audit_router(cur_org))  # noqa: E702
    from .brain_api import brain_router; app.include_router(brain_router(cur_org, same_site))  # noqa: E702
    from .goals_api import goals_router; app.include_router(goals_router(cur_org, same_site))  # noqa: E702
    from .evals_api import evals_router; app.include_router(evals_router(cur_org, same_site))  # noqa: E702
    from .tables_api import tables_router; app.include_router(tables_router(cur_org, same_site))  # noqa: E702
    from .documents_api import documents_router
    app.include_router(documents_router(cur_org, same_site))
    from .artifacts_api import artifacts_router; app.include_router(artifacts_router(cur_org, same_site))  # noqa: E702
    from .search_api import search_router; app.include_router(search_router(cur_org, companies))  # noqa: E702
    # The decision inbox: open questions to the boss in every business, with "accept recommended" (decisions.py).
    from .decisions_api import decisions_router; app.include_router(decisions_router(companies, same_site))  # noqa: E702
    from .guardrails_api import guardrails_router; app.include_router(guardrails_router(cur_org, same_site))  # noqa: E702
    # Event triggers: webhooks that start routines (POST /hooks/..., token-checked) and the watched email inbox.
    from .triggers_api import triggers_router; app.include_router(triggers_router(cur_org, same_site, companies))  # noqa: E702
    # Phone notifications: real push (Web Push) to saved devices when pywebpush is installed; see push.py.
    from .push import PushHub, push_router  # noqa: E402
    from .reports import reports_router
    app.include_router(reports_router(companies, same_site))
    from .notifications import notification_router
    app.include_router(notification_router(companies, same_site))
    from .model_updates import Updates, updates_router      # new versions of the models staff use
    updates = app.state.updates = Updates(companies)
    app.include_router(updates_router(updates, cur_org, same_site))
    from .backup import Backups          # automatic backups to a folder the owner chooses
    from .backup_api import backup_router
    backups = app.state.backups = Backups(companies)
    app.include_router(backup_router(cur_org, backups, same_site))
    push_hub = PushHub(cfg)
    push_hub.orgs = companies.active_orgs
    for _o in companies.orgs.values():
        push_hub.attach(_o)
    companies.on_make.append(push_hub.attach)          # businesses started or restored later
    app.state.push = push_hub
    app.include_router(push_router(push_hub, same_site))
    from .templates_api import templates_router; app.include_router(templates_router(companies, same_site))  # noqa: E702
    from .memory_api import memory_router; app.include_router(memory_router(cur_org, same_site))  # noqa: E702
    from .lessons_api import lessons_router; app.include_router(lessons_router(cur_org, same_site))  # noqa: E702
    from .chat import chat_router; app.include_router(chat_router(cur_org, same_site))  # noqa: E702
    from .whats_new import whats_new_router; app.include_router(whats_new_router(companies, same_site))  # noqa: E702
    from .welcome import welcome_router; app.include_router(welcome_router(companies, same_site))  # noqa: E702
    # Phone and remote access: sign-in for anything not coming from this computer (see auth.py, remote.py).
    # Added after SelectCompany so it runs first: nothing reaches a business without signing in.
    from .auth import AuthMiddleware  # noqa: E402
    from .remote import remote_router; app.include_router(remote_router(lambda: cfg, same_site))  # noqa: E702
    from .problem_report import problem_report_router; app.include_router(problem_report_router(companies, same_site))  # noqa: E702
    app.add_middleware(AuthMiddleware)
    from .restart import CANT_STOP, Restarter, close_workforce, restart_router  # noqa: E402
    app.include_router(restart_router(Restarter(app, companies), same_site))
    app.add_middleware(errorlog.Middleware)   # outermost, so it sees what every layer lets through

    def guard(fn):
        try:
            return fn()
        except (OrgError, ToolError, CompanyError) as e:
            raise HTTPException(400, str(e))

    # ------------------------------------------------------------------ businesses
    @app.post("/api/quit", dependencies=[Depends(same_site)])
    async def quit_workforce(body: QuitIn | None = None):
        """The dashboard's Quit button: save everything, stop every business, close Ollama and ComfyUI, close the app.
        keep_helpers (for a quick restart) leaves Ollama and ComfyUI running."""
        if not close_workforce(app, companies, bool(body and body.keep_helpers), "Dashboard Quit"):
            return {"ok": False, "error": CANT_STOP}
        return {"ok": True}

    @app.get("/api/daily-tokens")
    async def daily_tokens():
        from .daily_tokens import snapshot
        return JSONResponse(snapshot(companies), headers={"Cache-Control": "no-store"})

    @app.get("/api/activity")
    async def activity_monitor():
        from .activity_monitor import snapshot
        return JSONResponse(snapshot(companies), headers={"Cache-Control": "no-store"})

    @app.get("/api/companies")
    async def list_companies():
        return {"current": cur_id(), "companies": companies.list(), "view": companies.view,
                "last_open": companies.last_open if companies.last_open in companies.orgs else ""}

    @app.post("/api/view", dependencies=[Depends(same_site)])
    async def set_view(body: ViewIn):
        return guard(lambda: companies.set_view(body.view))

    @app.post("/api/companies/{cid}/opened", dependencies=[Depends(same_site)])
    async def company_opened(cid: str):
        return guard(lambda: companies.opened(cid))

    @app.post("/api/companies", dependencies=[Depends(same_site)])
    async def new_company(body: CompanyIn):
        try:
            return await companies.create(body.name, body.brief, kickoff=not body.skip_questions)
        except CompanyError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/companies/{cid}/rename", dependencies=[Depends(same_site)])
    async def rename_company(cid: str, body: NameIn):
        return guard(lambda: companies.rename(cid, body.name))

    @app.post("/api/companies/{cid}/pause", dependencies=[Depends(same_site)])
    async def pause_company(cid: str):
        try:
            return await companies.set_paused(cid, True)
        except CompanyError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/companies/{cid}/unpause", dependencies=[Depends(same_site)])
    async def unpause_company(cid: str):
        try:
            return await companies.set_paused(cid, False)
        except CompanyError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/pause-all", dependencies=[Depends(same_site)])
    async def pause_all():
        return await companies.pause_all(True)

    @app.post("/api/ultra-off-all", dependencies=[Depends(same_site)])
    async def ultra_off_all():
        return companies.ultra_off_all()

    @app.post("/api/resume-all", dependencies=[Depends(same_site)])
    async def resume_all():
        return await companies.pause_all(False)

    @app.post("/api/companies/{cid}/archive", dependencies=[Depends(same_site)])
    async def archive_company(cid: str):
        try:
            return await companies.archive(cid)
        except CompanyError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/companies/{cid}/delete", dependencies=[Depends(same_site)])
    async def delete_company(cid: str, body: NameIn):
        try:
            return await companies.delete(cid, body.name)
        except CompanyError as e:
            raise HTTPException(400, str(e))

    @app.post("/api/companies/{cid}/restore", dependencies=[Depends(same_site)])
    async def restore_company(cid: str):
        try:
            return await companies.restore(cid)
        except CompanyError as e:
            raise HTTPException(400, str(e))

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    class _RevalidatedStatic(StaticFiles):
        """The dashboard's own files: the browser checks for a newer copy on every load (a cheap 304 when unchanged),
        so an update shows after a reload instead of an old cached app.js running against a newer server."""
        async def get_response(self, path, scope):
            resp = await super().get_response(path, scope)
            resp.headers["Cache-Control"] = "no-cache"
            return resp

    app.mount("/static", _RevalidatedStatic(directory=STATIC), name="static")

    @app.post("/api/recovery/{stamp}/dismiss", dependencies=[Depends(same_site)])
    async def dismiss_recovery(stamp: int):
        if stamp and stamp == app.state.recovery_ms:
            running.dismiss_recovery(companies.base, stamp)
            app.state.recovery_ms = 0
        return {"recovery_ms": app.state.recovery_ms}

    @app.get("/api/state")
    async def state():
        return JSONResponse(full_snapshot())

    @app.get("/api/metrics")
    async def get_metrics():
        return JSONResponse(metrics.compute())

    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        cid = _current.get()
        requested = _company_from_scope(sock.scope)
        if requested and not cid:
            # Archived or removed business: the page falls back to the default. Accept first: a browser only sees the
            # close code of an accepted socket (closed before that, it reports 1006 and keeps retrying forever).
            await sock.accept()
            await sock.close(code=4404)
            return
        await sock.accept()
        o = companies.get(cid)        # this socket stays on one business, even if it's later archived
        q = o.bus.subscribe()
        try:
            await sock.send_text(json.dumps({"type": "snapshot", "data": full_snapshot()}, default=str))
            while True:
                ev = await q.get()
                batch = [ev]
                while not q.empty() and len(batch) < 200:
                    batch.append(q.get_nowait())
                if any(ev["type"] == "question" for ev in batch):
                    from .decisions import dashboard_questions
                    cards = dashboard_questions(o, (ev["data"] for ev in batch if ev["type"] == "question"))
                    batch = [{**ev, "data": next(cards)} if ev["type"] == "question" else ev for ev in batch]
                await sock.send_text(json.dumps({"type": "batch", "data": batch}, default=str))
        except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            pass
        finally:
            o.bus.unsubscribe(q)

    @app.post("/api/directives")
    async def directive(body: DirectiveIn):
        d = guard(lambda: org.directive(body.text, body.to_id or None, plan=body.plan, typed=True))
        return d.to_dict()

    @app.post("/api/hire")
    async def hire(body: HireIn):
        def go():
            a = org.hire(kind=body.kind, tier=body.tier or None, title=body.title, specialty=body.specialty,
                         parent_id=body.parent_id or None, by="human", name=body.name)
            if body.first_task:
                if a.kind == "leader":
                    org.directive(body.first_task, to_id=a.id, typed=True)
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

    @app.post("/api/gpu/reserve")
    async def gpu_reserve(body: GpuReserveIn):
        """Reserve the GPUs for work outside Workforce (a benchmark, a game, a render): local model and image jobs wait
        until it ends, nothing is auto-started, and once running jobs finish the models are unloaded."""
        r = org.compute.reserve(body.minutes, body.why)
        if r:
            asyncio.get_running_loop().create_task(org.compute.clear_for_reservation())
        org.audit("human", "gpu_reserve", None, {"minutes": body.minutes, "why": body.why})
        return {"ok": True, "reserved": r}

    @app.post("/api/agents/{agent_id}/restart")
    async def restart(agent_id: str, body: RestartIn):
        return {"ok": True, "text": guard(lambda: org.restart_agent(agent_id, by="human", reason=body.reason))}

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
        view = guard(lambda: org.set_budget(agent_id, body.tokens, cost_usd=body.cost_usd, period=body.period or None))
        return {"ok": True, "budget": view}

    @app.post("/api/budget")
    async def company_budget(body: BudgetIn):
        view = guard(lambda: org.set_budget(None, body.tokens, cost_usd=body.cost_usd, period=body.period or None))
        return {"ok": True, "budget": view}

    @app.post("/api/insert_layer")
    async def insert_layer(body: LayerIn):
        return guard(lambda: org.insert_layer(body.over, title=body.title, specialty=body.specialty,
                                              tier=body.tier or None, by="human")).to_dict()

    @app.post("/api/settings")
    async def settings(body: SettingsIn):
        if body.claude_daily_token_budget is not None:
            org.set_claude_budget(body.claude_daily_token_budget)
        if body.claude_plan_local_pct is not None:
            org.set_plan_local_pct(body.claude_plan_local_pct)
        if body.local_only is not None:
            guard(lambda: org.set_local_only(body.local_only, reason="Set by the boss"))
        if body.brain_mode is not None:
            guard(lambda: org.set_brain_mode(body.brain_mode, reason="Set by the boss"))
        if body.ultra is not None:
            org.set_ultra(body.ultra, bool(body.ultra_auto))
        elif body.ultra_auto is not None:
            org.set_ultra(body.ultra_auto or org.ultra, body.ultra_auto)
        return org.settings()

    @app.get("/api/recommend")
    async def recommend(task: str = ""):
        from .recommend import recommend as rec
        return rec(org, task)

    @app.get("/api/playbook")
    async def playbook():
        p = org.root / "PLAYBOOK.md"
        return {"text": p.read_text(encoding="utf-8") if p.exists() else "", "lessons": org.lessons,
                "shared": org.shared.visible() if org.shared else []}

    @app.post("/api/lessons")
    async def add_lesson(body: LessonIn):
        return org.record_lesson("human", body.topic, body.text, triggers=body.triggers)

    @app.post("/api/lessons/{lesson_id}/retire")
    async def lesson_retire(lesson_id: str, body: RetireIn):
        return guard(lambda: org.retire_lesson(lesson_id, by="human", reason=body.reason))

    @app.post("/api/lessons/{lesson_id}/triggers")
    async def lesson_triggers(lesson_id: str, body: TriggersIn):
        return guard(lambda: org.set_lesson_triggers(lesson_id, body.triggers))

    @app.post("/api/agents/{agent_id}/task")
    async def assign_task(agent_id: str, body: TaskIn):
        return guard(lambda: org.assign(by="human", assignee_id=agent_id, title=body.title,
                                        instructions=body.instructions or body.title, done_checks=body.done_checks)).to_dict()

    @app.post("/api/agents/{agent_id}/guidance")
    async def guidance(agent_id: str, body: TextIn):
        guard(lambda: org.coach("human", agent_id, body.text))
        return {"ok": True}

    @app.get("/api/agents/{agent_id}/models")
    async def agent_models(agent_id: str):
        return guard(lambda: org.model_options(agent_id))

    @app.post("/api/agents/{agent_id}/model")
    async def change_model(agent_id: str, body: ModelIn):
        return guard(lambda: org.set_model(agent_id, body.choice)).to_dict()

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
        from .decisions import FILL_MAX, receipt
        if len(body.note) > FILL_MAX:
            raise HTTPException(400, f"Your note is too long: keep it under {FILL_MAX} characters.")
        guard(lambda: org.answer(qid, by="human", answer=body.answer, note=body.note))
        return {"ok": True, "receipt": receipt(org, org.questions[qid])}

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

    async def past(fn, *args):
        """A history call, off the event loop."""
        try:
            return await asyncio.to_thread(fn, org, *args)
        except history.HistoryError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/history")
    async def history_list(path: str = "", limit: int = 50):
        why = await asyncio.to_thread(history.status, org)
        return {"on": not why, "reason": why, "versions": [] if why else await past(history.log, path or None, limit),
                "now": await past(history.now, path) if path and not why else ""}

    @app.get("/api/history/file")
    async def history_file(path: str, id: str):
        data = await past(history.show, path, id)
        return Response(data, media_type=mimetypes.guess_type(path)[0] or "text/plain")

    @app.post("/api/history/restore", dependencies=[Depends(same_site)])
    async def history_restore(body: RestoreIn):
        got = await past(history.restore, body.path, body.id, body.now)
        roadmaps.boss_wrote(org, got["path"])
        org.audit("human", "put_back_file", got["path"], {"version": body.id, "saved": got["from"]})
        org._feed("system", f"You put back {got['path']} as it was saved on {got['from']}.", from_id="system")
        return got

    @app.get("/api/file")
    async def file(path: str):
        p = guard(lambda: safe_path(org.root, path))
        if not p.is_file():
            raise HTTPException(404)
        return FileResponse(p)

    return app
