"""A bounded, shared inbox for pop-ups. Record events before any push rate limit."""
from contextlib import closing
import sqlite3
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .secrets import redact


class Popup(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    company: str = ""
    view: str = Field(default="", max_length=50)


class Seen(BaseModel):
    through: int = Field(ge=1, le=2**63 - 1)


class History:
    def __init__(self, companies):
        self.companies = companies
        self.path = companies.registry.with_suffix(".notifications.sqlite3")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS notices (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, company TEXT, kind TEXT,
            target TEXT, text TEXT, seen INTEGER DEFAULT 0, source TEXT UNIQUE)""")
        return db

    def add(self, company, kind, target, text, source=None):
        with closing(self.connect()) as db, db:
            new = db.execute("INSERT OR IGNORE INTO notices(ts,company,kind,target,text,source) VALUES(?,?,?,?,?,?)",
                       (time.time(), company, kind, target, redact(str(text))[:4000], source)).rowcount
            db.execute("DELETE FROM notices WHERE id IN (SELECT id FROM notices ORDER BY id DESC LIMIT -1 OFFSET 300)")
        return new > 0

    def attach(self, org):
        def event(name, data):
            company = org.company_id
            key = data.get("id")
            text = data.get("text", "")
            if name == "question" and data.get("to_id") == "human" and data.get("status") == "open" and not data.get("thread"):
                self.add(company, name, key, text, f"{company}/question/{key}")
            elif name == "feed" and data.get("kind") in ("alert", "report", "briefing", "question"):
                qid = data.get("question_id")
                if qid:
                    self.add(company, "question", qid, text, f"{company}/question/{qid}")
                else:
                    self.add(company, data["kind"], key, text, f"{company}/feed/{key}" if key else None)
            elif name == "chat_unread":
                self.add(company, "message", data.get("agent_id"), f"{data.get('name', 'Staff')}: {text}")
            elif name == "lesson":
                self.add(company, name, key, text)
        org.bus.listeners.append(event)

    def unread(self):
        with closing(self.connect()) as db:
            return sum(r["n"] for r in db.execute(
                "SELECT company, COUNT(*) n FROM notices WHERE seen=0 GROUP BY company")
                if r["company"] in self.companies.orgs)

    def rows(self):
        with closing(self.connect()) as db:
            return [dict(row, business=self.companies.meta.get(row["company"], {}).get("name", "Workforce"))
                    for row in db.execute("SELECT * FROM notices ORDER BY id DESC")
                    if row["company"] in self.companies.orgs]


def notification_router(companies, same_site):
    history = History(companies)
    for org in companies.orgs.values():
        history.attach(org)
    companies.on_make.append(history.attach)
    router = APIRouter(prefix="/api/notifications")

    @router.get("")
    def recent(count: bool = False):
        if count:
            return {"unread": history.unread(), "items": []}
        rows = history.rows()
        return {"unread": sum(not r["seen"] for r in rows), "items": rows}

    @router.post("", dependencies=[Depends(same_site)])
    def popup(body: Popup):
        if body.company not in companies.orgs:
            raise HTTPException(404, "Unknown business")
        history.add(body.company, "page", body.view, body.text)
        return {"ok": True}

    @router.post("/read", dependencies=[Depends(same_site)])
    def read(body: Seen):
        with closing(history.connect()) as db, db:
            db.execute("UPDATE notices SET seen=1 WHERE id<=? AND seen=0", (body.through,))
        return {"ok": True}

    return router
