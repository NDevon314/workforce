"""HTTP API for company-wide search (see search.py): GET /api/search?q=&kinds=&limit=&all_companies=."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException

from . import search


def search_router(cur_org, companies) -> APIRouter:
    r = APIRouter()

    @r.get("/api/search")
    async def do_search(q: str = "", kinds: str = "", limit: int = 50, all_companies: bool = False):
        q = " ".join(q.split())[:200]
        wanted = [k.strip() for k in kinds.split(",") if k.strip()]
        bad = [k for k in wanted if k not in search.KINDS]
        if bad:
            raise HTTPException(400, f"Unknown kind {', '.join(bad)}. Kinds: {', '.join(search.KINDS)}.")
        limit = max(1, min(int(limit or 50), search.MAX_LIMIT))
        orgs = companies.active_orgs() if all_companies else [cur_org()]
        out = {"query": q, "words": search.words_of(q), "kinds": list(search.KINDS), "all_companies": all_companies,
               "hits": []}
        if not out["words"]:
            return out
        hits = []
        for org in orgs:
            # Walk the workspace off the event loop (only when files are searched), then search with what it found.
            files = await asyncio.to_thread(search.workspace_files, org.root) if not wanted or "file" in wanted else {}
            meta = companies.meta.get(org.company_id) or {}
            for h in search.search(org, q, wanted or None, limit, files=files):
                h["company_id"] = org.company_id
                h["company"] = meta.get("name") or org.company_name
                hits.append(h)
        hits.sort(key=lambda h: (h["score"], h["ts"] or 0), reverse=True)
        out["hits"] = hits[:limit]
        return out

    return r
