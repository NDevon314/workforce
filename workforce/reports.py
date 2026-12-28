"""Finished owner requests, independent of the bounded bell, and submitted research documents."""
import asyncio
from contextlib import closing
import json
import re
import sqlite3

from fastapi import APIRouter, Depends, HTTPException

from . import document_catalog as docs, plans
from .secrets import redact


def reports_router(companies, same_site):
    router = APIRouter(prefix="/api/reports")
    path = companies.registry.with_suffix(".reports.sqlite3")

    def connect():
        db = sqlite3.connect(path, timeout=2)
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS reports (
            company TEXT, id TEXT, ts REAL, title TEXT, preview TEXT, body TEXT, files TEXT,
            PRIMARY KEY(company,id))""")
        db.execute("CREATE TABLE IF NOT EXISTS opened(company TEXT, id TEXT, PRIMARY KEY(company,id))")
        return db

    def answer(org, f, *, historic=False):
        d = org.directives.get(f.directive_id)
        if (f.kind != "report" or f.question_id or not d or d.status != "closed" or d.from_id != "human"
                or d.origin_id or not d.closed_ts or (historic and not 0 <= d.closed_ts - f.ts < 2)):
            return None
        return (org.company_id, f.id, f.ts, plans._short(redact(d.text), 100),
                plans._short(f.text.strip().partition("\n")[0], 200), f.text, json.dumps(list(dict.fromkeys(docs._paths(f)))))

    def save(rows):
        if rows:
            with closing(connect()) as db, db:
                db.executemany("INSERT OR IGNORE INTO reports VALUES(?,?,?,?,?,?,?)", rows)

    def attach(org):
        def record(kind, data):
            if kind == "request_done":
                item = next((f for f in reversed(org.feed) if f.id == data["report"]), None)
                if item and (row := answer(org, item)):
                    save([row])
        org.bus.listeners.append(record)

    for org in companies.orgs.values():
        attach(org)
    companies.on_make.append(attach)

    def listing(orgs):
        result = []
        with closing(connect()) as db:
            seen = {(r[0], r[1]) for r in db.execute("SELECT company,id FROM opened")}
            for cid, org in orgs:
                linked = set()
                for row in db.execute("SELECT id,ts,title,preview,files FROM reports WHERE company=?", (cid,)):
                    linked.update(json.loads(row["files"]))
                    result.append(dict(company=cid, id=row["id"], title=row["title"], preview=row["preview"],
                                       ts=row["ts"], unread=(cid, row["id"]) not in seen))
                for art in reversed(list(org.artifacts)):
                    rel = art["path"]
                    if rel in linked or not rel.lower().endswith(".md") or art.get("status") in ("aside", "rejected"):
                        continue
                    linked.add(rel)
                    try:
                        p = docs.safe_path(org, rel)
                        if not p:
                            continue
                        title, preview = docs._intro(p)
                        if not re.search(r"\b(research|reports?|analysis|findings|comparison)\b",
                                         (rel + " " + title).replace("_", " "), re.I):
                            continue
                        key = "file-" + docs.file_version(p) + "-" + rel
                        result.append(dict(company=cid, id=key, path=rel, title=redact(title), preview=redact(preview),
                                           ts=p.stat().st_mtime, unread=(cid, key) not in seen))
                    except OSError:
                        continue
        return sorted(result, key=lambda r: r["ts"], reverse=True)

    indexed = set()

    @router.get("")
    async def index():
        orgs = list(companies.orgs.items())
        # Older versions kept only the feed. Match the last report immediately preceding closure.
        old = []
        for _, org in orgs:
            if id(org) in indexed:
                continue
            latest = {}
            for f in org.feed:
                if row := answer(org, f, historic=True):
                    latest[f.directive_id] = row
            old.extend(latest.values())
        await asyncio.to_thread(save, old)
        indexed.update(id(org) for _, org in orgs)
        rows = await asyncio.to_thread(listing, orgs)
        names = {cid: org.company_name or "Workforce" for cid, org in companies.orgs.items()}
        return {"reports": [r for r in rows if r["company"] in names], "companies": names}

    @router.post("/open", dependencies=[Depends(same_site)])
    def read(company: str, id: str):
        org = companies.orgs.get(company)
        if not org:
            raise HTTPException(404, "Business unavailable")
        with closing(connect()) as db, db:
            row = db.execute("SELECT body, files FROM reports WHERE company=? AND id=?", (company, id)).fetchone()
            if row:
                data = {"text": row["body"], "files": json.loads(row["files"])}
            else:
                rel = next((a["path"] for a in list(org.artifacts) if id.endswith("-" + a["path"])
                            and a["path"].lower().endswith(".md")), "")
                p = docs.safe_path(org, rel)
                if not p or id != "file-" + docs.file_version(p) + "-" + rel:
                    raise HTTPException(404, "Report changed or unavailable. Refresh Reports.")
                if p.stat().st_size > 4 * 1024 * 1024:
                    raise HTTPException(413, "This report is too large for preview. Open it in Files.")
                data = {"text": redact(p.read_text(encoding="utf-8-sig", errors="replace")), "files": [rel]}
            db.execute("INSERT OR IGNORE INTO opened VALUES(?,?)", (company, id))
            return data
    return router
