"""Read and review existing business documents without creating another approval queue."""
from __future__ import annotations

import asyncio
import posixpath
import re
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import artifacts, chat, decisions, document_catalog as docs, guardrails, roadmaps
from .models import OrgError

IMAGE = re.compile(r"\.(png|jpe?g|webp|gif|bmp)$", re.I)
PICTURE = re.compile(r"!\[[^\]\n]*\]\(([^)\n]+)\)")
STALE = "This document or its review changed. Reopen it before deciding."


class Review(BaseModel):
    path: str
    version: str
    qid: str = ""
    action: str
    note: str = ""
    quote: str = ""


def _images(org, path, text):
    """Only existing raster images inside this workspace. Never fetch a document-supplied URL."""
    images = {}
    for match in PICTURE.finditer(text):
        src = unquote(match[1].split(' "', 1)[0].strip(" <>")).replace("\\", "/")
        if not IMAGE.search(src) or ":" in src or src.startswith("//"):
            continue
        for base in (posixpath.dirname(path), ""):
            rel = posixpath.normpath(posixpath.join(base, src)).lstrip("/")
            if rel not in images and (p := docs.safe_path(org, rel)):
                images[rel] = docs.file_version(p)
                break
    return images


def _row(org, path):
    row = next((r for r in docs.catalog(org) if r["path"] == path), None)
    p = docs.safe_path(org, path) if row else None
    if not p:
        raise HTTPException(404, "This document is no longer available.")
    return row, p


def _detail(org, path):
    row, p = _row(org, path)
    text, images = "", {}
    if IMAGE.search(path):
        images[path] = row["version"]
    elif p.suffix.lower() == ".pdf":
        text = guardrails.pdf_text(p)
    else:
        if p.stat().st_size > 8 * 1024 * 1024:
            raise HTTPException(413, "This document exceeds the 8 MB reader limit. Open it in Files.")
        text = p.read_text(encoding="utf-8-sig", errors="replace")
        if p.suffix.lower() in (".html", ".htm"):
            text = docs.html_text(text)
        images = _images(org, path, text)
    if docs.file_version(p) != row["version"]:
        raise HTTPException(409, STALE)
    return dict(row, text=text, images=images)


def _card_only(q, row):
    return bool(q and (q.plan_for or q.kickoff_for or q.checkin or q.gated_tool or
                       (not q.roadmap_for and (q.fixed or row.get("card_only") or len(q.images) > 1
                                               or q.pairs or not q.approval))))


def _history(org, row):
    path = row["path"]
    chief = org.comms_agent()
    entries = [dict(text=m["text"], ts=m["ts"]) for m in org.chats.get(chief.id if chief else "", {}).get("msgs", [])
               if m.get("review_path") == path]
    a = next((a for a in org.artifacts if a["path"] == path), {})
    for c in a.get("comments", []):
        if not any(c["text"] in e["text"] for e in entries):
            entries.append(c)
    for q in org.questions.values():
        if q.roadmap_for == path and q.status == "answered" and not any(
                abs(e["ts"] - q.closed_ts) < 1 for e in entries):
            entries.append({"text": q.answer, "ts": q.closed_ts or q.ts})
    return sorted(entries, key=lambda e: e["ts"], reverse=True)[:20]


def _review(org, row, p, body):
    path, action = body.path, body.action
    if action not in ("approve", "change", "comment"):
        raise HTTPException(400, "Choose a review action.")
    note = body.note.strip()
    if action != "approve" and not note:
        raise HTTPException(400, "Write a note first.")
    if body.quote.strip():
        note = f'On this passage:\n"{body.quote.strip()}"\n\n{note}'
    if len(note) > 1900:
        raise HTTPException(400, "Shorten the selection or note to 1,900 characters together.")
    if (row["version"] != body.version or docs.file_version(p) != body.version
            or (row.get("qid") or "") != body.qid or row["older"]):
        raise HTTPException(409, STALE)
    q = org.questions.get(body.qid)
    if body.qid and (not q or q.status != "open" or q.to_id != "human"):
        raise HTTPException(409, STALE)
    if action == "approve" and row["state"] == "Approved":
        raise HTTPException(409, "Already approved.")
    if _card_only(q, row) and action != "comment":
        raise HTTPException(409, "Review the full decision on the original card.")
    roadmap = row.get("roadmap")
    if roadmap and not q and action != "comment":
        q = roadmaps.review(org, path)
    if q and q.roadmap_for and action != "comment":
        rec = roadmaps._files(org).get(path, {})
        if q.roadmap_for != path or rec.get("qid") != q.id or roadmaps._kept(org, path, "sent") != roadmaps._read(p):
            raise HTTPException(409, STALE)
    a = next((a for a in org.artifacts if a["path"] == path), None)
    if q and action == "comment":
        org.add_boss_note(q.id, note)
    elif q:
        if q.roadmap_for:
            answer = "A) Go" if action == "approve" else "B) Change it: " + note
        else:
            answer = "Approved" if action == "approve" else "Please change this: " + note
        org.answer(q.id, by="human", answer=answer)
        if action == "approve":
            if not a:
                artifacts.record(org, path, row["agent_id"])
            artifacts.approve(org, [path])
    else:
        if not a:
            a = artifacts.record(org, path, row["agent_id"])
        if not a:
            raise HTTPException(409, "Couldn't find the output for this document.")
        if action == "approve":
            artifacts.approve(org, [path])
        else:
            artifacts.comment(org, path, ("Please change this: " if action == "change" else "") + note)
    label = {"approve": "You approved", "comment": "You commented on", "change": "You requested changes to"}[action]
    line = f"{label} {row['title']} ({path})." + ("\n" + note if note else "")
    if chief := org.comms_agent():
        m = chat.add(org, chief, "workforce", line, review_path=path)
        chat.emit(org, chief, [m])
    return {"ok": True, "message": line}


def documents_router(cur_org, same_site):
    router = APIRouter()

    @router.get("/api/documents")
    async def listing():
        return {"documents": await asyncio.to_thread(docs.catalog, cur_org())}

    @router.get("/api/documents/read")
    async def read(path: str):
        org = cur_org()
        try:
            row = await asyncio.to_thread(_detail, org, path)
        except OSError:
            raise HTTPException(409, STALE)
        q = org.questions.get(row.get("qid"))
        return dict(row, history=_history(org, row), card_only=_card_only(q, row),
                    question=q.text if q else "")

    @router.post("/api/documents/review", dependencies=[Depends(same_site)])
    async def review(body: Review):
        org = cur_org()
        try:
            row, p = await asyncio.to_thread(_row, org, body.path)
            return _review(org, row, p, body)
        except OrgError as e:
            raise HTTPException(400, str(e))
        except OSError:
            raise HTTPException(409, STALE)

    return router
