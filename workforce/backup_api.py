"""Routes for automatic backups (backup.py): the Settings page's settings, "back up now" and restore."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .backup import BackupError, Backups
from .companies import CompanyError


class SettingsIn(BaseModel):
    on: bool | None = None
    folder: str | None = None


class RestoreIn(BaseModel):
    key: str


def backup_router(get_org, backups: Backups, same_site) -> APIRouter:
    r = APIRouter()

    async def view() -> dict:
        return await asyncio.to_thread(backups.view)

    @r.get("/api/backups")
    async def get_backups():
        return await view()

    @r.post("/api/backups", dependencies=[Depends(same_site)])
    async def put_backups(body: SettingsIn):
        try:
            backups.configure(body.on, body.folder)
        except (BackupError, OSError) as e:
            raise HTTPException(400, str(e))
        now = backups.settings()
        get_org().audit("human", "backup_settings", "company", now)
        if now["on"]:
            backups.request()
        return await view()

    @r.post("/api/backups/now", dependencies=[Depends(same_site)])
    async def back_up_now():
        if not backups.settings()["folder"]:
            raise HTTPException(400, "Choose a folder first.")
        backups.request(manual=True)
        return {**await view(), "running": True}

    @r.post("/api/backups/restore", dependencies=[Depends(same_site)])
    async def restore(body: RestoreIn):
        try:
            return await backups.restore(body.key)
        except (BackupError, CompanyError) as e:
            raise HTTPException(400, str(e))

    return r
