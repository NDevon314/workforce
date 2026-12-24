"""File management for the company workspace: upload, download (folders as zip), new folder, rename, move,
edit text files, and delete to a restorable "Recently deleted" bin.

Everything stays inside the workspace; the .workforce system folder can't be touched from here.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from starlette.background import BackgroundTask

from . import history, roadmaps
from .auth import is_local
from .models import OrgError
from .tools import ToolError
from .tools.base import safe_path

MAX_UPLOAD = 4 * 1024 ** 3          # 4 GB per file
MAX_EDIT = 5 * 1024 ** 2            # text files up to 5 MB can be edited in place
TRASH_DAYS = 30
BAD_NAME_CHARS = set('/\\:*?"<>|') | {chr(i) for i in range(32)}


class PathIn(BaseModel):
    path: str


class RenameIn(BaseModel):
    path: str
    new_name: str


class MoveIn(BaseModel):
    path: str
    dest_dir: str


class MkdirIn(BaseModel):
    dir: str = "."
    name: str


class WriteIn(BaseModel):
    path: str
    text: str
    create: bool = False
    expected_mtime: float | None = None      # the file's time (from /api/files) when editing began: newer = 409


class TrashIn(BaseModel):
    id: str


def check_name(name: str) -> str:
    name = (name or "").strip()
    if not name or name in (".", "..") or any(c in BAD_NAME_CHARS for c in name) or len(name) > 200:
        raise HTTPException(400, "That name isn't allowed. Avoid / \\ : * ? \" < > | and keep it under 200 characters.")
    if name.startswith(".workforce"):
        raise HTTPException(400, "Names starting with .workforce are reserved.")
    return name


def free_name(folder: Path, name: str) -> Path:
    """name, or 'name (1).ext', 'name (2).ext'... whichever doesn't exist yet."""
    target = folder / name
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 1
    while target.exists():
        target = folder / f"{stem} ({n}){suffix}"
        n += 1
    return target


def files_router(get_org, same_site) -> APIRouter:
    r = APIRouter()
    guard = [Depends(same_site)]

    def root() -> Path:
        return get_org().root.resolve()

    def resolve(rel: str, must_exist: bool = True) -> Path:
        try:
            p = safe_path(root(), rel)
        except ToolError as e:
            raise HTTPException(400, str(e))
        if must_exist and not p.exists():
            raise HTTPException(404, f"'{rel}' doesn't exist.")
        return p

    def rel(p: Path) -> str:
        return p.relative_to(root()).as_posix() or "."

    def trash_dir() -> Path:
        d = root() / ".workforce" / "trash"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @r.get("/api/file/download")
    async def download(path: str):
        p = resolve(path)
        if p.is_dir():
            raise HTTPException(400, "That's a folder. Use the zip download.")
        return FileResponse(p, filename=p.name)

    @r.get("/api/files/zip")
    async def zip_folder(path: str = "."):
        p = resolve(path)
        if not p.is_dir():
            raise HTTPException(400, "That's a file, not a folder.")
        fd, tmp = tempfile.mkstemp(suffix=".zip")
        os.close(fd)

        def build():
            ours = history._ours(root())     # our history isn't part of their files
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as z:
                for f in p.rglob("*"):
                    parts = f.relative_to(root()).parts
                    if ".workforce" in parts or ours and parts[0] == ".git" or not f.is_file():
                        continue
                    z.write(f, f.relative_to(p).as_posix())
        await asyncio.to_thread(build)
        name = (p.name if p != root() else "workspace") + ".zip"
        return FileResponse(tmp, filename=name, media_type="application/zip",
                            background=BackgroundTask(lambda: os.path.exists(tmp) and os.remove(tmp)))

    @r.post("/api/files/upload", dependencies=guard)
    async def upload(request: Request, dir: str = ".", name: str = ""):
        folder = resolve(dir)
        if not folder.is_dir():
            raise HTTPException(400, "Uploads go into a folder.")
        target = free_name(folder, check_name(name))
        part = target.with_name(f".upload-{uuid.uuid4().hex}")
        size = 0
        try:
            with open(part, "wb") as fh:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise HTTPException(413, "That file is over 4 GB.")
                    fh.write(chunk)
            os.replace(part, target)
        finally:
            if part.exists():
                part.unlink()
        roadmaps.boss_wrote(get_org(), rel(target))
        return {"ok": True, "path": rel(target), "name": target.name, "size": size}

    @r.post("/api/files/mkdir", dependencies=guard)
    async def mkdir(body: MkdirIn):
        folder = resolve(body.dir)
        target = folder / check_name(body.name)
        if target.exists():
            raise HTTPException(409, f"'{target.name}' already exists here.")
        target.mkdir()
        return {"ok": True, "path": rel(target)}

    @r.post("/api/files/rename", dependencies=guard)
    async def rename(body: RenameIn):
        p = resolve(body.path)
        if p == root():
            raise HTTPException(400, "The workspace itself can't be renamed.")
        target = p.parent / check_name(body.new_name)
        if target.exists():
            raise HTTPException(409, f"'{target.name}' already exists here.")
        p.rename(target)
        return {"ok": True, "path": rel(target)}

    @r.post("/api/files/move", dependencies=guard)
    async def move(body: MoveIn):
        p = resolve(body.path)
        dest = resolve(body.dest_dir)
        if p == root():
            raise HTTPException(400, "The workspace itself can't be moved.")
        if not dest.is_dir():
            raise HTTPException(400, "Move things into a folder.")
        if p.is_dir() and (dest == p or p in dest.parents):
            raise HTTPException(400, "A folder can't be moved inside itself.")
        target = dest / p.name
        if target.exists():
            raise HTTPException(409, f"'{p.name}' already exists in that folder.")
        shutil.move(str(p), str(target))
        return {"ok": True, "path": rel(target)}

    @r.post("/api/files/write", dependencies=guard)
    async def write(body: WriteIn):
        p = resolve(body.path, must_exist=not body.create)
        if body.create:
            check_name(p.name)
            if p.exists():
                raise HTTPException(409, f"'{p.name}' already exists here.")
            if not p.parent.is_dir():
                raise HTTPException(400, "That folder doesn't exist.")
        elif p.is_dir():
            raise HTTPException(400, "That's a folder.")
        elif body.expected_mtime is not None and abs(p.stat().st_mtime - body.expected_mtime) > 0.001:
            raise HTTPException(409, f"'{p.name}' changed while you were editing it. Nothing was saved.")
        data = body.text.encode("utf-8")
        if len(data) > MAX_EDIT:
            raise HTTPException(413, "Too large to edit here (over 5 MB).")
        tmp = p.with_name(f".edit-{uuid.uuid4().hex}")
        tmp.write_bytes(data)
        os.replace(tmp, p)
        roadmaps.boss_wrote(get_org(), rel(p))
        return {"ok": True, "path": rel(p), "size": len(data), "mtime": p.stat().st_mtime}

    @r.post("/api/files/ask_approval", dependencies=guard)
    async def ask_approval(body: PathIn):
        """Send the boss the approval card for a roadmap the business already has (roadmaps.review). Works while the
        business is paused."""
        p = resolve(body.path)
        try:
            q = roadmaps.review(get_org(), rel(p))
        except OrgError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "question_id": q.id, "path": rel(p)}

    @r.post("/api/files/delete", dependencies=guard)
    async def delete(body: PathIn):
        p = resolve(body.path)
        if p == root():
            raise HTTPException(400, "The workspace itself can't be deleted.")
        item_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        slot = trash_dir() / item_id
        slot.mkdir()
        meta = {"id": item_id, "name": p.name, "path": rel(p), "dir": p.is_dir(), "deleted": time.time(),
                "size": p.stat().st_size if p.is_file() else None}
        shutil.move(str(p), str(slot / p.name))
        (slot / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        return {"ok": True, "id": item_id}

    def trash_items() -> list[dict]:
        out = []
        for slot in trash_dir().iterdir():
            try:
                meta = json.loads((slot / "meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if time.time() - meta.get("deleted", 0) > TRASH_DAYS * 86400:
                shutil.rmtree(slot, ignore_errors=True)
                continue
            out.append(meta)
        return sorted(out, key=lambda m: m["deleted"], reverse=True)

    @r.get("/api/files/trash")
    async def trash():
        return {"items": trash_items(), "keep_days": TRASH_DAYS}

    @r.post("/api/files/restore", dependencies=guard)
    async def restore(body: TrashIn):
        slot = trash_dir() / body.id
        if not body.id or "/" in body.id or "\\" in body.id or not (slot / "meta.json").exists():
            raise HTTPException(404, "Not in Recently deleted.")
        meta = json.loads((slot / "meta.json").read_text(encoding="utf-8"))
        original = resolve(meta["path"], must_exist=False)
        folder = original.parent
        folder.mkdir(parents=True, exist_ok=True)
        target = free_name(folder, original.name)
        shutil.move(str(slot / meta["name"]), str(target))
        shutil.rmtree(slot, ignore_errors=True)
        return {"ok": True, "path": rel(target)}

    @r.post("/api/files/empty_trash", dependencies=guard)
    async def empty_trash():
        n = 0
        for slot in trash_dir().iterdir():
            shutil.rmtree(slot, ignore_errors=True)
            n += 1
        return {"ok": True, "removed": n}

    @r.get("/api/files/abspath")
    async def abspath(path: str = "."):
        """The full path of a workspace file or folder on the computer running Workforce, for "Copy path"."""
        p = resolve(path)
        return {"path": str(p), "dir": p.is_dir()}

    @r.post("/api/files/reveal", dependencies=guard)
    async def reveal(body: PathIn, request: Request):
        """Show a file or folder in File Explorer (Finder, or your file manager) on the computer running Workforce.
        Only a folder is ever opened; anything else is selected in its folder, never started."""
        if not is_local(request.scope):   # also a phone coming in through a proxy (tailscale serve)
            raise HTTPException(400, "This opens a window on the computer running Workforce, so it only works from that computer.")
        p = resolve(body.path)
        try:
            if os.name == "nt":
                # Explorer parses its own command line: `/select,"C:\path with spaces\f.png"` works, but Python's list
                # quoting wraps the whole `"/select,C:\..."` and Explorer then opens Documents instead.
                subprocess.Popen(f'explorer /select,"{p}"' if not p.is_dir() else f'explorer "{p}"')
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", str(p)] if not p.is_dir() else ["open", str(p)])
            else:
                subprocess.Popen(["xdg-open", str(p if p.is_dir() else p.parent)])
        except OSError as e:
            raise HTTPException(500, f"Couldn't open the file manager: {e}")
        return {"ok": True}

    return r
