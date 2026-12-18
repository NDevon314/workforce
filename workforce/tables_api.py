"""HTTP API for records tables: tables, columns and rows (add, edit, delete), CSV export, and CSV import as a preview
the boss checks and then confirms. See tables.py."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

from . import tables
from .org import OrgError


class TableIn(BaseModel):
    name: str
    columns: list | str
    description: str = ""


class TablePatch(BaseModel):
    name: str | None = None
    description: str | None = None


class ColumnIn(BaseModel):
    name: str
    type: str = "text"
    options: list[str] | str | None = None
    private: bool = False


class ColumnPatch(BaseModel):
    name: str | None = None
    type: str | None = None
    options: list[str] | str | None = None
    private: bool | None = None


class RowIn(BaseModel):
    fields: dict


class ImportIn(BaseModel):
    table: str               # an existing table, or the name of a new one
    csv: str
    types: dict[str, str] | None = None   # a new table: {column: type} instead of the guessed types


class ConfirmIn(BaseModel):
    token: str


def _status(msg: str) -> int:
    if msg.startswith(("No table ", "No row ")) or " has no column " in msg:
        return 404
    if msg.startswith("That import preview has expired"):
        return 410
    return 400


def tables_router(cur_org, same_site) -> APIRouter:
    r = APIRouter()

    def guard(fn):
        try:
            return fn()
        except tables.SaveError as e:     # the disk refused the write; the change was undone
            raise HTTPException(503, str(e))
        except OrgError as e:
            raise HTTPException(_status(str(e)), str(e))

    @r.get("/api/tables")
    async def list_tables():
        org = cur_org()
        return {"tables": [tables.summary(t) for t in tables.all_tables(org)], "types": tables.TYPES,
                "in_prompts": tables.prompt_line(org),
                "caps": {"tables": tables.MAX_TABLES, "rows": tables.MAX_ROWS, "cell": tables.MAX_CELL,
                         "columns": tables.MAX_COLUMNS}}

    @r.post("/api/tables", dependencies=[Depends(same_site)])
    async def create(body: TableIn):
        return tables.summary(guard(lambda: tables.create(cur_org(), body.name, body.columns, by="human",
                                                          description=body.description)))

    # CSV import: preview first (nothing changes), then confirm with the preview's token.
    @r.post("/api/tables/import/preview", dependencies=[Depends(same_site)])
    async def import_preview(body: ImportIn):
        return guard(lambda: tables.import_preview(cur_org(), body.table, body.csv, by="human", types=body.types))

    @r.post("/api/tables/import/confirm", dependencies=[Depends(same_site)])
    async def import_confirm(body: ConfirmIn):
        return guard(lambda: tables.import_confirm(cur_org(), body.token, by="human"))

    @r.get("/api/tables/{ref}")
    async def get_table(ref: str):
        t = guard(lambda: tables.get(cur_org(), ref))
        return {**tables.summary(t), "row_list": t["rows"]}

    @r.patch("/api/tables/{ref}", dependencies=[Depends(same_site)])
    async def edit(ref: str, body: TablePatch):
        return tables.summary(guard(lambda: tables.update(cur_org(), ref, by="human", name=body.name,
                                                          description=body.description)))

    @r.delete("/api/tables/{ref}", dependencies=[Depends(same_site)])
    async def delete(ref: str):
        guard(lambda: tables.delete(cur_org(), ref, by="human"))
        return {"ok": True}

    @r.get("/api/tables/{ref}/export.csv")
    async def export(ref: str):
        org = cur_org()
        t = guard(lambda: tables.get(org, ref))
        text = guard(lambda: tables.export_csv(org, ref, by="human"))
        return Response("\ufeff" + text, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{t["slug"]}.csv"'})

    @r.post("/api/tables/{ref}/columns", dependencies=[Depends(same_site)])
    async def add_column(ref: str, body: ColumnIn):
        return guard(lambda: tables.add_column(cur_org(), ref, body.model_dump(), by="human"))

    @r.patch("/api/tables/{ref}/columns/{column}", dependencies=[Depends(same_site)])
    async def edit_column(ref: str, column: str, body: ColumnPatch):
        return guard(lambda: tables.edit_column(cur_org(), ref, column, by="human", name=body.name, type=body.type,
                                                options=body.options, private=body.private))

    @r.delete("/api/tables/{ref}/columns/{column}", dependencies=[Depends(same_site)])
    async def delete_column(ref: str, column: str):
        guard(lambda: tables.delete_column(cur_org(), ref, column, by="human"))
        return {"ok": True}

    @r.post("/api/tables/{ref}/rows", dependencies=[Depends(same_site)])
    async def add_row(ref: str, body: RowIn):
        return guard(lambda: tables.add_row(cur_org(), ref, body.fields, by="human"))

    @r.patch("/api/tables/{ref}/rows/{row_id}", dependencies=[Depends(same_site)])
    async def edit_row(ref: str, row_id: str, body: RowIn):
        return guard(lambda: tables.update_row(cur_org(), ref, row_id, body.fields, by="human"))

    @r.delete("/api/tables/{ref}/rows/{row_id}", dependencies=[Depends(same_site)])
    async def delete_row(ref: str, row_id: str):
        guard(lambda: tables.delete_row(cur_org(), ref, row_id, by="human"))
        return {"ok": True}

    return r
