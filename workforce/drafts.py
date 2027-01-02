"""What the boss has typed but not sent, so a restart, an update or a closed window doesn't lose it.

Kept on the server: the app's own window forgets everything a page stores by itself. It stays on this computer, in
drafts.json next to the businesses, and no model ever gets it. Text that holds a key or password isn't written down."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from . import errorlog
from .secrets import redact

KEEP_S = 30 * 86400
MOST = 300                   # drafts; the oldest go first
MOST_ALL = 4_000_000         # ...and their characters together
LONGEST = 500_000            # one draft (a file being edited)


class Drafts:
    def __init__(self, companies):
        self.companies = companies
        self.path = Path(companies.base) / ("drafts.demo.json" if companies.cfg.get("mock_mode") else "drafts.json")
        self.d: dict[str, dict] = {}
        try:
            rows = json.loads(self.path.read_text(encoding="utf-8"))
            self.d = {k: {"text": x["text"], "at": float(x["at"])} for k, x in rows.items() if isinstance(x["text"], str)}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as e:
            errorlog.note("reading what was typed and not sent", e)

    def _over(self, key: str) -> bool:
        """An answer to a question that isn't open any more: q|business|question|box."""
        kind, biz, qid = (key.split("|") + ["", "", ""])[:3]
        org = self.companies.orgs.get(biz) if kind == "q" else None
        q = org.questions.get(qid) if org else None
        return bool(q and q.status != "open")

    def view(self) -> dict[str, str]:
        now = time.time()
        return {k: x["text"] for k, x in self.d.items() if now - x["at"] < KEEP_S and not self._over(k)}

    def put(self, changes: dict[str, str | None]) -> None:
        now = time.time()
        for key, text in changes.items():
            self.d.pop(key, None)
            if text and len(key) <= 600 and len(text) <= LONGEST and redact(text) == text:
                self.d[key] = {"text": text, "at": now}
        rows, size = {}, 0
        for key, x in sorted(self.d.items(), key=lambda kx: kx[1]["at"], reverse=True):
            size += len(x["text"])
            if len(rows) < MOST and size <= MOST_ALL and now - x["at"] < KEEP_S and not self._over(key):
                rows[key] = x
        self.d = rows
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)


class PutIn(BaseModel):
    set: dict[str, str | None]


def drafts_router(drafts: Drafts, same_site) -> APIRouter:
    r = APIRouter()

    @r.get("/api/drafts")
    async def view():
        return {"drafts": drafts.view()}

    @r.post("/api/drafts", dependencies=[Depends(same_site)])
    async def put(body: PutIn):
        drafts.put(body.set)
        return {"ok": True}
    return r
