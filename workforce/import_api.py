"""Import tab API: Claude Code sessions (including Nimbalyst's) and claude.ai data exports."""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections import OrderedDict

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from . import importer as imp
from . import nimbalyst_share as nshare
from .files_api import free_name
from .org import OrgError

MAX_UPLOAD = 300 * 1024 ** 2
SHARE_CACHE = 10


class ContinueIn(BaseModel):
    session_id: str
    note: str = ""
    to_id: str | None = None


class SessionIn(BaseModel):
    session_id: str


class ConvIn(BaseModel):
    uuid: str


class ShareIn(BaseModel):
    url: str = ""        # a Nimbalyst share link, with its #key=… (sent in the body so it never lands in a log)
    share_id: str = ""   # or the id of one already previewed


class ShareContinueIn(ShareIn):
    note: str = ""
    to_id: str | None = None


class StartBusinessIn(BaseModel):
    session_id: str | None = None   # a Claude Code session
    uuid: str | None = None         # or a claude.ai conversation
    share_url: str = ""             # or a Nimbalyst share link
    share_id: str = ""              # (or the id of one already previewed)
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

    # ------------------------------------------------------------------ Nimbalyst share links
    # share id -> (fingerprint of the link's key, decrypted share): the last few, in memory only. A link reuses the
    # cached copy only when its key matches; later actions may name the share id alone.
    shares: OrderedDict[str, tuple[str, dict]] = OrderedDict()

    async def share(url: str = "", share_id: str = "") -> dict:
        try:
            check = ""
            if url.strip():
                _, share_id, key = nshare.parse_share_url(url)
                check = hashlib.sha256(key).hexdigest()
            hit = shares.get(share_id)
            if hit and (not check or hit[0] == check):
                shares.move_to_end(share_id)
                return hit[1]
            if not url.strip():
                raise nshare.ShareError("Paste the share link again: Workforce no longer has that share in memory.")
            s = await nshare.fetch_share(url)
        except nshare.ShareError as e:
            raise HTTPException(e.status, str(e))
        shares[s["share_id"]] = (check, s)
        shares.move_to_end(s["share_id"])
        while len(shares) > SHARE_CACHE:
            shares.popitem(last=False)
        return s

    def share_info(s: dict) -> dict:
        ev = nshare.events(s)
        preview = [{"role": e["role"], "text": " ".join(e["text"].split())[:300]}
                   for e in ev if e["role"] in ("user", "assistant")][:4]
        return {"share_id": s["share_id"], "title": s["title"], "kind": s["kind"], "provider": s["provider"],
                "message_count": nshare.message_count(s), "chars": len(s.get("text") or ""), "preview": preview}

    def share_file(s: dict, org=None) -> str:
        return write_import("nimbalyst-share", f"{s['fetched']}-{imp.slug(s['title'])}.md", nshare.share_markdown(s), org=org)

    @r.post("/api/import/nimbalyst-share/preview", dependencies=guard)
    async def share_preview(body: ShareIn):
        return share_info(await share(body.url, body.share_id))

    @r.post("/api/import/nimbalyst-share/continue", dependencies=guard)
    async def share_continue(body: ShareContinueIn):
        s = await share(body.url, body.share_id)
        org = get_org()
        path = share_file(s, org)
        try:
            d = org.directive(nshare.continue_directive(s, path, body.note), body.to_id or None)
        except OrgError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "directive": d.to_dict(), "transcript": path}

    @r.post("/api/import/nimbalyst-share/markdown", dependencies=guard)
    async def share_save(body: ShareIn):
        return {"ok": True, "path": share_file(await share(body.url, body.share_id))}

    @r.post("/api/import/nimbalyst-share/lessons", dependencies=guard)
    async def share_lessons(body: ShareIn):
        s = await share(body.url, body.share_id)
        return {"candidates": imp.lesson_candidates(nshare.events(s), imp.topic_for(None, s["title"]))}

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
        picked = [bool(body.session_id), bool(body.uuid), bool(body.share_url.strip() or body.share_id.strip())]
        if sum(picked) != 1:
            raise HTTPException(400, "Choose one Claude Code session, one claude.ai conversation or one Nimbalyst share.")
        if picked[2]:
            sh = await share(body.share_url, body.share_id)
            title, events, project, sid = sh["title"], nshare.events(sh), None, None
            source = "Nimbalyst shared session" if sh["kind"] == "session" else "Nimbalyst shared file"
            md = None
        elif body.session_id:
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
            summary = await companies.create(free_business_name(body.name or title), kickoff=False)   # "approve first" covers it
        except CompanyError as e:
            raise HTTPException(400, str(e))
        org = companies.orgs[summary["id"]]
        path = share_file(sh, org) if md is None else write_import(folder, f"{day}-{imp.slug(title)}.md", md, org=org)
        try:
            org.directive(imp.business_plan_directive(
                source=source, title=title, transcript=path, events=events, cfg=org.cfg,
                approve_first=body.approve_first, note=body.note, project=project, session_id=sid))
        except OrgError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "company": companies.summary(summary["id"]), "transcript": path}

    return r
