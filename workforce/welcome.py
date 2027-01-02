"""The first screen a new owner sees: connect one AI, then say what the business is. Shown until they start or skip it,
and never to someone who already has work here."""
from __future__ import annotations

import asyncio
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import installer
from .companies import CompanyError
from .providers import claude_login, codex_login


class StartIn(BaseModel):
    name: str
    brief: str


ASK_AGAIN_S = 5.0      # someone is signing in right now: the usual minute between looks is too long
_asked = [0.0]


def _ais(cfg: dict, hosts: list[dict]) -> list[dict]:
    """Each way to give staff an AI: ready | sign_in | start (Ollama isn't running) | model (a download is needed) |
    install. The keys are the ones the Settings page's install and sign-in calls take."""
    def state(ready: bool, key: str, then: str) -> str:
        return "ready" if ready else then if installer.installed_path(cfg, key) else "install"
    if time.monotonic() - _asked[0] > ASK_AGAIN_S:
        _asked[0] = time.monotonic()
        for login in (claude_login, codex_login):
            if not login.login_status(cfg).get("loggedIn"):
                login.login_status(cfg, fresh=True)
    up = [h for h in hosts if h["kind"] == "ollama" and h.get("up")]
    return [
        {"key": "claude_code", "state": state(bool(claude_login.route(cfg)), "claude_code", "sign_in")},
        {"key": "codex", "state": state(bool(codex_login.login_status(cfg).get("loggedIn")), "codex", "sign_in")},
        {"key": "ollama", "state": "ready" if any(h.get("models") for h in up) else "model" if up else
         state(False, "ollama", "start")},
    ]


def welcome_router(companies, same_site) -> APIRouter:
    r = APIRouter()

    async def look() -> list[dict]:
        if not any(h["kind"] == "ollama" and h.get("models") for h in companies.compute.status()):
            await companies.compute.refresh()       # it may have just been started, or a model downloaded
        return await asyncio.to_thread(_ais, companies.cfg, companies.compute.status())

    @r.get("/api/welcome")
    async def welcome():
        cid = companies.untouched()
        if not cid:
            return {"show": False, "ais": [], "ready": False}
        if companies.cfg.get("mock_mode"):          # the demo's staff need no AI
            return {"show": True, "ais": [], "ready": True}
        ais = await look()
        if ais[0]["state"] == "ready":              # signed in since the start: Claude's staff can run now
            for o in companies.active_orgs():
                if getattr(o, "claude_key_missing", False):
                    o._check_claude_access()
        return {"show": True, "ais": ais, "ready": any(a["state"] == "ready" for a in ais)}

    @r.post("/api/welcome/start", dependencies=[Depends(same_site)])
    async def start(body: StartIn):
        """Name the business that is already there and give it its first request."""
        cid = companies.untouched()
        if not cid:
            raise HTTPException(409, "Your business has already started.")
        if not body.brief.strip():
            raise HTTPException(400, "Say in a sentence what your team should do.")
        if not companies.cfg.get("mock_mode") and not any(a["state"] == "ready" for a in await look()):
            raise HTTPException(400, "Connect one AI first: your staff need it to think with.")
        if companies.untouched() != cid:        # looking took a moment: another tab may have started or skipped
            raise HTTPException(409, "Your business has already started.")
        try:
            out = companies.rename(cid, body.name)
        except CompanyError as e:
            raise HTTPException(400, str(e))
        org = companies.orgs[cid]
        org.kickoff_next = True
        org.directive(body.brief.strip(), typed=True)
        return out

    @r.post("/api/welcome/skip", dependencies=[Depends(same_site)])
    async def skip():
        companies.skip_welcome()
        return {"ok": True}

    return r
