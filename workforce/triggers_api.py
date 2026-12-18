"""HTTP API for event triggers: the public webhook endpoint, webhook on/off for routines, and the watched email inbox.

POST /hooks/{routine_id} is the only route reachable without signing in to the dashboard (auth.is_hook_call); it
checks its own token. Everything else here is a normal dashboard route (sign-in from other devices, same-site guard).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import inbox, routines, webhooks
from .org import OrgError
from .secrets import write_secret


class InboxIn(BaseModel):
    imap: dict | None = None
    smtp: dict | None = None
    imap_password: str | None = None     # written to secrets.env, never stored or echoed
    smtp_password: str | None = None


def _no_store(data: dict, status: int = 200, headers: dict | None = None) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers={"Cache-Control": "no-store", **(headers or {})})


def triggers_router(cur_org, same_site, companies) -> APIRouter:
    r = APIRouter()

    # ------------------------------------------------------------ the public webhook
    @r.post("/hooks/{rid}")
    async def hook(rid: str, request: Request):
        token = request.headers.get(webhooks.HEADER) or request.query_params.get("token") or ""
        org = rt = None
        for o in companies.active_orgs():
            cand = o.routines.get(rid)
            if cand is not None and webhooks.token_ok(cand, token):
                org, rt = o, cand
                break
        if rt is None:
            webhooks.token_ok(None, token)          # same work whether or not the routine exists
            return _no_store({"ok": False, "detail": "Unknown routine, or a missing or wrong token."}, 401)
        if webhooks.rate_limited(f"{org.company_id}:{rid}"):
            return _no_store({"ok": False, "detail": f"Too many calls: at most {webhooks.RATE_LIMIT} a minute."}, 429,
                             {"Retry-After": str(webhooks.RATE_WINDOW_S)})
        try:
            declared = int(request.headers.get("content-length") or 0)
        except ValueError:
            declared = 0
        if declared > webhooks.MAX_BODY:
            return _no_store({"ok": False, "detail": "The body is over 64 KB."}, 413)
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > webhooks.MAX_BODY:
                return _no_store({"ok": False, "detail": "The body is over 64 KB."}, 413)
        out = webhooks.fire(org, rt, webhooks.payload_text(body, request.headers.get("content-type", "")))
        status = out.pop("status")
        return _no_store(out, status)

    # ------------------------------------------------------------ webhook on/off (dashboard)
    @r.post("/api/routines/{rid}/webhook", dependencies=[Depends(same_site)])
    async def enable_hook(rid: str):
        """Turn the webhook on, or regenerate it. The token is in this reply only; it isn't stored anywhere readable."""
        org = cur_org()
        try:
            token = webhooks.enable(org, rid)
        except OrgError as e:
            raise HTTPException(404, str(e))
        return _no_store({"path": f"/hooks/{rid}", "token": token, "header": webhooks.HEADER,
                          "routine": routines.get(org, rid).to_dict()})

    @r.delete("/api/routines/{rid}/webhook", dependencies=[Depends(same_site)])
    async def disable_hook(rid: str):
        try:
            return webhooks.disable(cur_org(), rid).to_dict()
        except OrgError as e:
            raise HTTPException(404, str(e))

    # ------------------------------------------------------------ the watched inbox
    @r.get("/api/inbox")
    async def get_inbox():
        return _no_store(inbox.view(cur_org()))

    @r.post("/api/inbox", dependencies=[Depends(same_site)])
    async def set_inbox(body: InboxIn):
        org = cur_org()
        for pw in (body.imap_password, body.smtp_password):
            if pw and any(c in pw for c in "\r\n\0"):
                raise HTTPException(400, "A password can't contain line breaks.")
        try:
            if body.imap_password:
                write_secret(inbox.imap_secret_name(org), body.imap_password.strip())
            if body.smtp_password:
                write_secret(inbox.smtp_secret_name(org), body.smtp_password.strip())
            return _no_store(inbox.configure(org, imap=body.imap, smtp=body.smtp))
        except inbox.InboxError as e:
            raise HTTPException(400, str(e))

    @r.post("/api/inbox/check", dependencies=[Depends(same_site)])
    async def check_inbox():
        org = cur_org()
        if not inbox.imap_ready(org):
            raise HTTPException(400, "The inbox isn't set up yet (host, user, and the password in secrets.env).")
        data = inbox.load(org)
        data["status"]["backoff_until"] = 0          # the boss asked: check now, even while backing off
        inbox.save(org, data)
        tasks = await inbox.poll(org)
        return _no_store({"tasks": [t.id for t in tasks], **inbox.view(org)})

    return r
