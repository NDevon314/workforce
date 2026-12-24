"""HTTP API for the decision inbox (decisions.py): every open question to the boss, across all businesses.

GET /api/decisions lists them; POST /api/decisions/accept_recommended answers the listed ones with their recommended
option; /answer answers one with any text; /ask_back asks about one, which stays open; /dismiss withdraws a stale one.
None of these depend on X-Company: a question is found by its id in whichever business holds it (`business` narrows the
search)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from . import decisions
from .org import OrgError


class AcceptIn(BaseModel):
    ids: list[str] = Field(default_factory=list)
    business: str = ""
    picks: dict[str, dict[str, str]] = Field(default_factory=dict)  # {question id: {item number: key}}, as on screen
    fill: dict[str, dict[str, str]] = Field(default_factory=dict)   # {question id: {item number: text}}
    notes: dict[str, str] = Field(default_factory=dict)             # {question id: what the boss wrote on the card}


class AnswerIn(BaseModel):
    id: str
    answer: str
    business: str = ""
    note: str = ""          # what the boss wrote next to their choices: it goes with the answer


class AskBackIn(BaseModel):
    id: str
    business: str = ""
    text: str = ""          # "" = "Explain this in plain words"


class DismissIn(BaseModel):
    id: str
    business: str = ""
    reason: str = ""
    note: str = ""          # what was typed on the card and not sent: it's passed on, like a note with an answer


def decisions_router(companies, same_site) -> APIRouter:
    r = APIRouter()

    def orgs():
        return companies.active_orgs()

    def one(qid: str, business: str):
        found = decisions.find(orgs(), qid, business)
        if not found:
            raise HTTPException(404, f"No question {qid}.")
        if len(found) > 1:
            raise HTTPException(400, f"{qid} is in more than one business: give `business`.")
        return found[0]

    @r.get("/api/decisions")
    async def list_decisions():
        return decisions.inbox(orgs(), companies.meta)

    @r.post("/api/decisions/accept_recommended", dependencies=[Depends(same_site)])
    async def accept(body: AcceptIn):
        if not body.ids:
            raise HTTPException(400, "Give the ids of the questions to answer.")
        if len(body.ids) > decisions.MAX_ACCEPT:
            raise HTTPException(400, f"At most {decisions.MAX_ACCEPT} questions at a time.")
        if any(len(v or "") > decisions.FILL_MAX for v in body.notes.values()):
            raise HTTPException(400, f"A note is too long: keep each under {decisions.FILL_MAX} characters.")
        return decisions.accept_recommended(orgs(), body.ids, body.fill, body.business, body.picks,
                                            {k: v for k, v in body.notes.items() if (v or "").strip()})

    @r.get("/api/decisions/history")
    async def history(business: str = "", search: str = "", offset: int = Query(0, ge=0),
                      limit: int = Query(30, ge=1, le=100), qid: str = ""):
        return decisions.history(orgs(), companies.meta, business, search, offset, limit, qid)

    @r.post("/api/decisions/answer", dependencies=[Depends(same_site)])
    async def answer(body: AnswerIn):
        text = (body.answer or "").strip()
        if not text:
            raise HTTPException(400, "Type an answer first.")
        if len(body.note) > decisions.FILL_MAX:
            raise HTTPException(400, f"Your note is too long: keep it under {decisions.FILL_MAX} characters.")
        org, q = one(body.id, body.business)
        try:
            org.answer(q.id, by="human", answer=text, note=body.note)
        except OrgError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "business_id": org.company_id, "receipt": decisions.receipt(org, q)}

    @r.post("/api/decisions/ask_back", dependencies=[Depends(same_site)])
    async def ask_back(body: AskBackIn):
        org, q = one(body.id, body.business)
        try:
            org.ask_back(q.id, body.text)
        except OrgError as e:
            raise HTTPException(400, str(e))
        a = org.explainer(q)
        return {"ok": True, "business_id": org.company_id, "asked": a.name, "paused": a.status == "paused"}

    @r.post("/api/decisions/dismiss", dependencies=[Depends(same_site)])
    async def dismiss(body: DismissIn):
        if len(body.note) > decisions.FILL_MAX:
            raise HTTPException(400, f"Your note is too long: keep it under {decisions.FILL_MAX} characters.")
        org, q = one(body.id, body.business)
        try:
            decisions.dismiss(org, q.id, body.reason, body.note)
        except OrgError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "business_id": org.company_id}

    return r
