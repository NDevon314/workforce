"""HTTP API for company templates: export a business as a .zip, start a new business from one. See templates.py."""
from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from . import templates as tpl
from .companies import CompanyError, slugify

MAX_UPLOAD = tpl.MAX_UNPACKED + 10 * 1024 ** 2


def templates_router(companies, same_site) -> APIRouter:
    r = APIRouter()

    @r.get("/api/companies/{cid}/export")
    async def export(cid: str, include_files: int = 0):
        try:
            org = companies.get(cid)
        except CompanyError as e:
            raise HTTPException(400, str(e))
        name = companies.meta[cid]["name"]
        fd, tmp = tempfile.mkstemp(suffix=".zip")
        os.close(fd)
        try:
            await asyncio.to_thread(tpl.write_zip, org, Path(tmp), bool(include_files), name)
        except BaseException:
            os.remove(tmp)
            raise
        return FileResponse(tmp, filename=f"{slugify(name)}-template.zip", media_type="application/zip",
                            background=BackgroundTask(lambda: os.path.exists(tmp) and os.remove(tmp)))

    @r.post("/api/companies/import", dependencies=[Depends(same_site)])
    async def import_template(request: Request, name: str = ""):
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_UPLOAD:
                raise HTTPException(413, f"That file is over {MAX_UPLOAD // 1024 ** 2} MB.")
            chunks.append(chunk)
        try:
            data, fields = tpl.read_upload(b"".join(chunks), request.headers.get("content-type", ""))
            company, files = await asyncio.to_thread(tpl.open_zip, data)
            source = str(company.get("name") or "Business")
            wanted = " ".join((fields.get("name") or name or "").split())
            new_name = wanted or companies.free_name(f"{source[:50]} (copy)")
            p = tpl.plan(company, companies.cfg)
            if not p["agents"]:
                raise tpl.TemplateError("The template has no staff in it.")
            out = await companies.create(new_name, prepare=lambda folder: tpl.write_state(folder, p, files))
        except (tpl.TemplateError, CompanyError) as e:
            raise HTTPException(400, str(e))
        tpl.after_start(companies.orgs[out["id"]], source)
        return {**companies.summary(out["id"]), "imported": {"agents": len(p["agents"]), "routines": len(p["routines"]),
                                                             "lessons": len(p["lessons"]), "files": len(files)}}

    return r
