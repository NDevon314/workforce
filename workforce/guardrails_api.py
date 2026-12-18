"""HTTP API for output guardrails: list the rules, add or change one, switch the defaults, edit the allow-list, and
try some text against the rules. See guardrails.py."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import guardrails
from .org import OrgError


class RuleIn(BaseModel):
    name: str
    words: list[str] | str = []
    patterns: list[str] | str = []
    pattern: str = ""
    globs: list[str] | str = []
    severity: str = "warn"
    why: str = ""


class RulePatch(BaseModel):
    name: str
    severity: str | None = None
    enabled: bool | None = None
    words: list[str] | str | None = None
    patterns: list[str] | str | None = None
    globs: list[str] | str | None = None
    why: str | None = None


class DefaultsIn(BaseModel):
    defaults: bool


class WordIn(BaseModel):
    word: str


class CheckIn(BaseModel):
    text: str
    path: str = "site/index.html"


def guardrails_router(cur_org, same_site) -> APIRouter:
    r = APIRouter()

    def guard(fn):
        try:
            return fn()
        except OrgError as e:
            raise HTTPException(404 if str(e).startswith("No guardrail rule ") else 400, str(e))

    @r.get("/api/guardrails")
    async def show():
        return guardrails.view(cur_org())

    @r.patch("/api/guardrails", dependencies=[Depends(same_site)])
    async def defaults(body: DefaultsIn):
        return guard(lambda: guardrails.set_defaults(cur_org(), body.defaults, by="human"))

    @r.post("/api/guardrails/rules", dependencies=[Depends(same_site)])
    async def add(body: RuleIn):
        pats = body.patterns or ([body.pattern] if body.pattern else [])
        await asyncio.to_thread(guard, lambda: guardrails.probe_rule(body.words, pats))   # slow: off the event loop
        return guard(lambda: guardrails.add_rule(cur_org(), by="human", probe=False, name=body.name, words=body.words,
                                                 patterns=pats, globs=body.globs, severity=body.severity, why=body.why))

    @r.patch("/api/guardrails/rules", dependencies=[Depends(same_site)])
    async def change(body: RulePatch):
        if body.patterns is not None:
            await asyncio.to_thread(guard, lambda: guardrails.probe_rule(body.words or [], body.patterns))
        return guard(lambda: guardrails.update_rule(cur_org(), body.name, by="human", severity=body.severity,
                                                    enabled=body.enabled, words=body.words, patterns=body.patterns,
                                                    globs=body.globs, why=body.why, probe=False))

    @r.delete("/api/guardrails/rules", dependencies=[Depends(same_site)])
    async def delete(name: str):
        guard(lambda: guardrails.delete_rule(cur_org(), name, by="human"))
        return {"ok": True}

    @r.post("/api/guardrails/allow", dependencies=[Depends(same_site)])
    async def allow(body: WordIn):
        return {"allow": guard(lambda: guardrails.allow(cur_org(), body.word, by="human"))}

    @r.delete("/api/guardrails/allow", dependencies=[Depends(same_site)])
    async def unallow(word: str):
        return {"allow": guard(lambda: guardrails.unallow(cur_org(), word, by="human"))}

    @r.post("/api/guardrails/check", dependencies=[Depends(same_site)])
    async def check(body: CheckIn):
        org = cur_org()
        return {"findings": guardrails.scan_text(org, body.path, body.text[:guardrails.MAX_TEXT])}

    return r
