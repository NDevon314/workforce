"""Import tab API: Claude Code sessions (including Nimbalyst's) and claude.ai data exports."""
from __future__ import annotations

import json
import os
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from . import importer as imp
from .files_api import free_name
from .org import OrgError

MAX_UPLOAD = 300 * 1024 ** 2


class ContinueIn(BaseModel):
    session_id: str
    note: str = ""
    to_id: str | None = None


class SessionIn(BaseModel):
    session_id: str


class ConvIn(BaseModel):
    uuid: str


class StartBusinessIn(BaseModel):
    session_id: str | None = None   # a Claude Code session
    uuid: str | None = None         # or a claude.ai conversation
    name: str = ""
    approve_first: bool = True
    note: str = ""


class LessonItem(BaseModel):
    topic: str = "imported"
    text: str


class LessonsIn(BaseModel):
    lessons: list[LessonItem]


def import_router(get_org, same_site, companies=None) -> APIRouter:
    """companies: the business registry, so a session can start a new business (None in single-company setups)."""
    r = APIRouter()
    guard = [Depends(same_site)]

    def session(session_id: str) -> dict:
        path = imp.session_file(session_id)
        if not path:
            raise HTTPException(404, "No Claude Code session with that id on this computer.")
        return imp.read_session(path)

    def write_import(folder: str, name: str, text: str, org=None) -> str:
        org = org or get_org()
        dest = org.root / "imports" / folder
        dest.mkdir(parents=True, exist_ok=True)
        target = free_name(dest, name)
        target.write_text(text, encoding="utf-8")
        return target.relative_to(org.root).as_posix()

    def export_file():
        return get_org().meta / "imports" / "claude-ai-conversations.json"

    def load_export() -> list[dict]:
        f = export_file()
        if not f.exists():
            return []
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            return []

    def conv(uuid: str) -> dict:
        c = next((c for c in load_export() if c["uuid"] == uuid), None)
        if not c:
            raise HTTPException(404, "No conversation with that id in the imported export.")
        return c

    # ------------------------------------------------------------------ Claude Code
    @r.get("/api/import/claude-code/sessions")
    async def sessions(q: str = ""):
        root = imp.projects_dir()
        return {"available": root.is_dir(), "where": imp.display_dir(), "sessions": imp.list_sessions(q)}

    @r.get("/api/import/claude-code/sessions/{session_id}/lessons")
    async def session_lessons(session_id: str):
        s = session(session_id)
        return {"candidates": imp.lesson_candidates(s["events"], imp.topic_for(s["project"], s["title"]))}

    @r.post("/api/import/claude-code/continue", dependencies=guard)
    async def continue_session(body: ContinueIn):
        s = session(body.session_id)
        org = get_org()
        try:
            d = org.directive(imp.continue_directive(s, body.note), body.to_id or None)
        except OrgError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "directive": d.to_dict()}

    @r.post("/api/import/claude-code/markdown", dependencies=guard)
    async def session_markdown(body: SessionIn):
        s = session(body.session_id)
        day = (s["started"] or time.strftime("%Y-%m-%d"))[:10]
        path = write_import("claude-code", f"{day}-{imp.slug(s['title'])}.md", imp.session_markdown(s))
        return {"ok": True, "path": path}

    # ------------------------------------------------------------------ lessons
    @r.post("/api/import/lessons", dependencies=guard)
    async def save_lessons(body: LessonsIn):
        org = get_org()
        saved = [org.record_lesson("human", l.topic or "imported", l.text) for l in body.lessons[:30] if l.text.strip()]
        return {"ok": True, "saved": len(saved)}

    # ------------------------------------------------------------------ claude.ai export
    @r.post("/api/import/claude-ai/upload", dependencies=guard)
    async def upload_export(request: Request):
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_UPLOAD:
                raise HTTPException(413, "That file is over 300 MB.")
            chunks.append(chunk)
        try:
            convs = imp.conversations(imp.read_export(b"".join(chunks)))
        except ValueError as e:
            raise HTTPException(400, str(e))
        f = export_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(convs), encoding="utf-8")
        os.replace(tmp, f)
        return {"ok": True, "conversations": len(convs)}

    @r.get("/api/import/claude-ai")
    async def list_export():
        return {"conversations": [{"uuid": c["uuid"], "name": c["name"], "created_at": c.get("created_at"),
                                   "updated_at": c.get("updated_at"), "messages": len(c["messages"])}
                                  for c in load_export()]}

    @r.get("/api/import/claude-ai/{uuid}/lessons")
    async def conv_lessons(uuid: str):
        c = conv(uuid)
        return {"candidates": imp.lesson_candidates(c["messages"], imp.topic_for(None, c["name"]))}

    @r.post("/api/import/claude-ai/markdown", dependencies=guard)
    async def conv_markdown(body: ConvIn):
        c = conv(body.uuid)
        day = str(c.get("created_at") or time.strftime("%Y-%m-%d"))[:10]
        path = write_import("claude-ai", f"{day}-{imp.slug(c['name'])}.md", imp.conversation_markdown(c))
        return {"ok": True, "path": path}

    # ------------------------------------------------------------------ start a business from a session
    def free_business_name(name: str) -> str:
        from .companies import NAME_MAX
        base = " ".join(name.split())[:NAME_MAX - 3].strip() or "New business"
        taken = {m["name"].lower() for m in companies.meta.values()}
        cand, n = base, 2
        while cand.lower() in taken:
            cand, n = f"{base} {n}", n + 1
        return cand

    @r.post("/api/import/start_business", dependencies=guard)
    async def start_business(body: StartBusinessIn):
        from .companies import CompanyError
        if companies is None:
            raise HTTPException(400, "Starting a business needs the business menu, which isn't available here.")
        if bool(body.session_id) == bool(body.uuid):
            raise HTTPException(400, "Choose one Claude Code session or one claude.ai conversation.")
        if body.session_id:
            s = session(body.session_id)
            title, events, project, sid = s["title"], s["events"], s["project"], s["id"]
            source, folder = "Claude Code session", "claude-code"
            day = (s["started"] or time.strftime("%Y-%m-%d"))[:10]
            md = imp.session_markdown(s)
        else:
            c = conv(body.uuid)   # from the export imported into the business you're looking at
            title, events, project, sid = c["name"], c["messages"], None, None
            source, folder = "claude.ai conversation", "claude-ai"
            day = str(c.get("created_at") or time.strftime("%Y-%m-%d"))[:10]
            md = imp.conversation_markdown(c)
        try:
            summary = await companies.create(free_business_name(body.name or title))
        except CompanyError as e:
            raise HTTPException(400, str(e))
        org = companies.orgs[summary["id"]]
        path = write_import(folder, f"{day}-{imp.slug(title)}.md", md, org=org)
        try:
            org.directive(imp.business_plan_directive(
                source=source, title=title, transcript=path, events=events, cfg=org.cfg,
                approve_first=body.approve_first, note=body.note, project=project, session_id=sid))
        except OrgError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "company": companies.summary(summary["id"]), "transcript": path}

    return r
