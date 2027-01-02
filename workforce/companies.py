"""Several businesses side by side in one Workforce.

Each business is a full company with its own staff, tasks, notebooks, playbook and workspace folder. They share
this computer's GPU machines (one queue, so they don't overload a graphics card), the Claude daily budget,
the installed agents and the configuration. Archiving a business stops its staff and keeps its files. An archived one can
be deleted for good, with its files.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

from . import decisions, errorlog, resource_guard, storage_place
from .compute import ComputePool
from .metrics import Metrics
from .org import NEWER, ClaudeLedger, Org, OrgError, is_newer
from .found_tools import FILE as FOUND_TOOLS, FoundTools
from .shared_playbook import SharedPlaybook

COLORS = ["#4f8cff", "#34d399", "#f59e0b", "#f472b6", "#a78bfa", "#22d3ee", "#f87171", "#a3e635"]
NAME_MAX = 60
FIRST_NAMES = ("My company", "Demo company")     # what the first business is called until the boss names it


class CompanyError(Exception):
    pass


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return (s or "business")[:40]


def _unlock(fn, path, _err) -> None:
    """Deleting a read-only file, like git's, fails on Windows: allow it and try once more. What still won't go stays."""
    try:
        os.chmod(path, 0o700)
        fn(path)
    except OSError:
        pass


def newer(cfg: dict) -> str:
    """Why Workforce mustn't open: the list of businesses, or every open business, was saved by a later version."""
    root = Path(cfg["workspace_root"]).resolve()
    registry = root.parent / ("companies.demo.json" if cfg.get("mock_mode") else "companies.json")
    if is_newer(registry):
        return NEWER
    try:
        listed = json.loads(registry.read_text(encoding="utf-8"))["companies"]
        folders = [root.parent / m["workspace"] for m in listed if not m.get("archived")]
    except (OSError, ValueError, KeyError, TypeError):
        folders = [root]
    return NEWER if folders and all(is_newer(f / ".workforce" / "state.json") for f in folders) else ""


class Companies:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.default_root = Path(cfg["workspace_root"]).resolve()
        self.base = resource_guard.PLACE = self.default_root.parent
        mock = bool(cfg.get("mock_mode"))
        self.registry = self.base / ("companies.demo.json" if mock else "companies.json")
        self.found_tools = FoundTools(self.base / ("found-tools.demo.json" if mock else FOUND_TOOLS),
                                      names=lambda: [m.get("name") for m in list(self.meta.values())])
        self.shared = SharedPlaybook(self.base / ("shared-playbook.demo.json" if mock else "shared-playbook.json"),
                                     on_change=self._shared_changed)
        self.ledger = ClaudeLedger()
        self.compute = ComputePool(cfg, on_change=self._compute_changed)
        self.compute.on_alert = self._compute_alert
        self.compute.work_waiting = lambda: any(o.waits_for_pictures() for o in list(self.orgs.values()))
        self.meta: dict[str, dict] = {}
        self.orgs: dict[str, Org] = {}
        self.metrics: dict[str, Metrics] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._compute_task: asyncio.Task | None = None
        self.on_make: list = []          # called with each business's Org as it starts (e.g. phone notifications)
        self._pausing = asyncio.Lock()   # one pause, unpause, archive or restore at a time
        self.newer: set[str] = set()     # saved by a later Workforce: left closed and untouched
        self._load_registry()
        for cid, m in self.meta.items():
            if not m.get("archived"):
                self._make(cid)

    # ------------------------------------------------------------------ registry
    def _abs(self, ws: str) -> Path:
        p = Path(ws)
        return (p if p.is_absolute() else self.base / p).resolve()

    def _rel(self, p: Path) -> str:
        p = p.resolve()
        try:
            return p.relative_to(self.base).as_posix()
        except ValueError:
            return str(p)

    def _load_registry(self) -> None:
        data = {}
        if self.registry.exists():
            try:
                data = json.loads(self.registry.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {}
        if is_newer(self.registry):
            raise CompanyError(NEWER)
        self.deleting = [str(x) for x in data.get("deleting") or []]       # folders of deleted businesses, still to be removed
        self.no_default = bool(data.get("no_default"))       # the boss deleted the configured workspace's business
        self.last_open = str(data.get("last_open") or "")    # the business the boss looked at last, on any device
        self.view = "advanced" if data.get("view") == "advanced" else "simple"     # how much the dashboard shows
        self.welcomed = bool(data.get("welcomed"))           # the welcome screen was skipped (welcome.py)
        for m in data.get("companies", []):
            if m.get("id") and m.get("workspace"):
                self.meta[m["id"]] = m
        # The configured workspace is always one of the businesses (the first one, for existing users).
        running = any(not m.get("archived") for m in self.meta.values())
        if not (self.no_default and running) and not any(self._abs(m["workspace"]) == self.default_root for m in self.meta.values()):
            cid = self._unique_id(slugify(self.default_root.name))
            name = FIRST_NAMES[1 if self.cfg.get("mock_mode") else 0]
            self.meta = {cid: {"id": cid, "name": name, "workspace": self._rel(self.default_root),
                               "color": COLORS[0], "created": time.time(), "archived": False}, **self.meta}
        self._save_registry()

    def _save_registry(self) -> None:
        self.base.mkdir(parents=True, exist_ok=True)
        tmp = self.registry.with_suffix(".tmp")
        tmp.write_text(json.dumps({"version": 1, "last_open": self.last_open, "view": self.view, "no_default": self.no_default,
                                   "welcomed": self.welcomed,
                                   "deleting": self.deleting, "companies": list(self.meta.values())}, indent=2), encoding="utf-8")
        os.replace(tmp, self.registry)
        marker = self.base / storage_place.MARKER
        if not self.cfg.get("mock_mode") and not marker.is_file():
            try:
                marker.write_text("Workforce keeps your businesses in this folder.\n", encoding="utf-8")
            except OSError:
                pass      # written at a later save

    def _unique_id(self, base: str) -> str:
        cid, n = base, 2
        while cid in self.meta:
            cid, n = f"{base}-{n}", n + 1
        return cid

    def _make(self, cid: str) -> Org:
        m = self.meta[cid]
        org = Org(self.cfg, root=self._abs(m["workspace"]), compute=self.compute, ledger=self.ledger,
                  company_id=cid, company_name=m["name"])
        self.shared.names = self.found_tools.names
        org.shared, org.found_tools = self.shared, self.found_tools
        self.orgs[cid] = org
        self.metrics[cid] = Metrics(org)
        for fn in self.on_make:
            fn(org)
        return org

    # ------------------------------------------------------------------ lifecycle
    async def start(self, load: bool = True) -> None:
        """load=False (the --fresh option) starts only the configured workspace afresh; other businesses keep their state."""
        await asyncio.to_thread(self._finish_deleting)
        for cid in list(self.orgs):
            is_default = self._abs(self.meta[cid]["workspace"]) == self.default_root
            await self._start_one(cid, load or not is_default)
        if not self.cfg.get("mock_mode"):
            self._compute_task = asyncio.get_running_loop().create_task(self.compute.run_forever())

    async def _start_one(self, cid: str, load: bool = True) -> None:
        org = self.orgs[cid]
        try:
            await org.start(load=load, halted=bool(self.meta[cid].get("paused")))
        except OrgError:
            if not org.newer:
                raise
            self.newer.add(cid)             # this one stays closed; the others open
            self.orgs.pop(cid)
            self.metrics.pop(cid)
            print(f"{self.meta[cid]['name']}: {NEWER}")
            return
        self._tasks[cid] = asyncio.get_running_loop().create_task(self.metrics[cid].run_forever())

    async def _stop_one(self, cid: str) -> None:
        t = self._tasks.pop(cid, None)
        if t:
            t.cancel()
        org = self.orgs.pop(cid, None)
        self.metrics.pop(cid, None)
        if org:
            await org.stop()

    async def stop(self) -> None:
        if self._compute_task:
            self._compute_task.cancel()
        ids = list(self.orgs)
        done = await asyncio.gather(*(self._stop_one(cid) for cid in ids), return_exceptions=True)
        for cid, e in zip(ids, done):         # one business that can't save never stops the others from saving
            if isinstance(e, Exception):
                print(f"Stopping {self.meta[cid]['name']}: {type(e).__name__}: {e}")

    def _compute_alert(self, text: str) -> None:
        """About this computer, not one business: said once, not in the feed and bell of every business."""
        orgs = list(self.orgs.values())
        org = next((o for o in orgs if not o.halted), orgs[0] if orgs else None)
        if org:
            org._feed("alert", text, from_id="system")

    def _compute_changed(self) -> None:
        hosts = self.compute.status()
        for org in self.orgs.values():
            org.bus.emit("compute", {"hosts": hosts})

    def _shared_changed(self) -> None:
        for org in self.orgs.values():
            org.bus.emit("shared_playbook", {"list": self.shared.visible()})

    # ------------------------------------------------------------------ queries
    @property
    def default_id(self) -> str:
        return next(iter(self.orgs))

    def get(self, cid: str | None) -> Org:
        if not cid:
            return self.orgs[self.default_id]
        org = self.orgs.get(cid)
        if not org:
            if cid in self.newer:
                raise CompanyError(NEWER)
            if cid in self.meta:
                raise CompanyError(f"'{self.meta[cid]['name']}' is archived. Restore it first.")
            raise CompanyError(f"No business with id '{cid}'.")
        return org

    def opened(self, cid: str) -> None:
        """The boss is looking at this business now: the next time Workforce opens, it opens on it."""
        self.get(cid)
        if cid != self.last_open:
            self.last_open = cid
            self._save_registry()

    def set_view(self, view: str) -> None:
        """Simple or Advanced, kept here because Workforce's own window forgets its storage when it closes."""
        if view not in ("simple", "advanced"):
            raise CompanyError("The view is simple or advanced.")
        if view != self.view:
            self.view = view
            self._save_registry()

    def untouched(self) -> str | None:
        """The one business of a new owner who hasn't asked for anything yet: they get the welcome screen."""
        if self.welcomed or len(self.meta) != 1:
            return None
        cid, m = next(iter(self.meta.items()))
        org = self.orgs.get(cid)
        new = org and not org.directives and not org.tasks and not org.chats and m["name"] in FIRST_NAMES
        return cid if new else None

    def skip_welcome(self) -> None:
        self.welcomed = True
        self._save_registry()

    def summary(self, cid: str) -> dict:
        m = dict(self.meta[cid])
        org = self.orgs.get(cid)
        if org:
            alive = [a for a in org.agents.values() if a.alive]
            shown = decisions.shown_questions(org)
            m.update({
                "staff": len(alive),
                "working": sum(1 for a in alive if a.status in ("thinking", "acting")),
                "stuck": sum(1 for a in alive if a.stuck),
                "questions": len(shown),
                "latest_question_ts": shown[-1].ts if shown else 0,
                "open_tasks": sum(1 for t in org.tasks.values() if t.open),
                "tokens": sum(a.tokens_in + a.tokens_out for a in org.agents.values()),
                "brain_mode": org.brain_mode,
                "ultra": org.ultra,
            })
        m["paused"] = bool(m.get("paused")) and not m.get("archived")
        m["workspace_path"] = str(self._abs(m["workspace"]))
        return m

    def list(self) -> list[dict]:
        return [self.summary(cid) for cid in self.meta]

    def active_orgs(self) -> list[Org]:
        return list(self.orgs.values())

    # ------------------------------------------------------------------ changes
    def _check_name(self, name: str) -> str:
        name = " ".join((name or "").split())
        if not name or len(name) > NAME_MAX:
            raise CompanyError(f"Give the business a name of 1 to {NAME_MAX} characters.")
        if any(m["name"].lower() == name.lower() for m in self.meta.values()):
            raise CompanyError(f"There's already a business called '{name}'.")
        return name

    def free_name(self, name: str) -> str:
        """`name`, or `name 2`, `name 3`… : the first one no business uses yet (cut to fit the name limit)."""
        name = " ".join((name or "").split())[:NAME_MAX] or "Business"
        taken = {m["name"].lower() for m in self.meta.values()}
        cand, n = name, 2
        while cand.lower() in taken:
            sfx = f" {n}"
            cand, n = name[:NAME_MAX - len(sfx)] + sfx, n + 1
        return cand

    async def create(self, name: str, brief: str = "", prepare=None, kickoff: bool = True,
                     paused: bool = False) -> dict:
        """A new business. `prepare(folder)` (optional) fills its empty folder before its staff start, e.g. with a
        template's saved state and files (templates.py). kickoff: the boss's first directive there starts with a few
        questions (kickoff.py); never for a template. paused: it opens paused (a restored backup)."""
        name = self._check_name(name)
        cid = self._unique_id(slugify(name))
        stem = ("demo-" if self.cfg.get("mock_mode") else "") + cid
        folder, n = self.base / stem, 2
        while folder.exists() and any(folder.iterdir()):   # never reuse a folder that already has files
            folder = self.base / f"{stem}-{n}"
            n += 1
        if prepare:
            folder.mkdir(parents=True, exist_ok=True)
            try:
                prepare(folder)
            except Exception:
                shutil.rmtree(folder, ignore_errors=True)   # it was empty or new: nothing of anyone's is lost
                raise
        used = {m.get("color") for m in self.meta.values()}
        color = next((c for c in COLORS if c not in used), COLORS[len(self.meta) % len(COLORS)])
        self.meta[cid] = {"id": cid, "name": name, "workspace": self._rel(folder), "color": color,
                          "created": time.time(), "archived": False, **({"paused": True} if paused else {})}
        self._save_registry()
        org = self._make(cid)
        await self._start_one(cid, load=True)
        org.kickoff_next = kickoff and prepare is None
        org._dirty = True
        if brief.strip():
            org.directive(brief.strip(), typed=True)
        for other in self.active_orgs():
            other.bus.emit("companies", {"list": self.list()})
        return self.summary(cid)

    def rename(self, cid: str, name: str) -> dict:
        if cid not in self.meta:
            raise CompanyError(f"No business with id '{cid}'.")
        if self.meta[cid]["name"].lower() != " ".join(name.split()).lower():
            name = self._check_name(name)
        else:
            name = " ".join(name.split())
        self.meta[cid]["name"] = name
        if cid in self.orgs:
            self.orgs[cid].company_name = name
        self._save_registry()
        for other in self.active_orgs():
            other.bus.emit("companies", {"list": self.list()})
        return self.summary(cid)

    async def set_paused(self, cid: str, paused: bool) -> dict:
        """Pause or unpause one business. Remembered: a paused business is still paused after a restart."""
        async with self._pausing:
            if cid not in self.meta:
                raise CompanyError(f"No business with id '{cid}'.")
            org = self.orgs.get(cid)
            if cid in self.newer:
                raise CompanyError(NEWER)
            if not org:
                raise CompanyError("That business is archived. Restore it first.")
            if org.halted != paused:
                self.meta[cid]["paused"] = paused
                self.meta[cid].pop("paused_by_all", None)     # the boss decided about this one by itself
                self._save_registry()         # first, so a crash partway still comes back the way the boss asked
                if paused:
                    await org.halt()
                else:
                    org.unhalt()
                org.bus.emit("reload", {"paused": paused})   # open pages fetch everything afresh
                for other in self.active_orgs():
                    other.bus.emit("companies", {"list": self.list()})
            return self.summary(cid)

    async def pause_all(self, paused: bool) -> dict:
        """Pause every business that runs, or unpause the ones this paused. A business the boss paused by itself stays as
        it is, both ways. One that fails doesn't keep the others going."""
        async with self._pausing:
            ids = [cid for cid, org in self.orgs.items()
                   if (not org.halted if paused else org.halted and self.meta[cid].get("paused_by_all"))]
            for cid in ids:
                self.meta[cid]["paused"] = paused
                if paused:
                    self.meta[cid]["paused_by_all"] = True
                else:
                    self.meta[cid].pop("paused_by_all", None)
            if ids:
                self._save_registry()         # first, as in set_paused

            async def one(cid):
                if paused:
                    await self.orgs[cid].halt()
                else:
                    self.orgs[cid].unhalt()
            results = await asyncio.gather(*(one(cid) for cid in ids), return_exceptions=True)
            failed = []
            for cid, r in zip(ids, results):
                if isinstance(r, BaseException):
                    errorlog.note("pausing a business" if paused else "unpausing a business", r)
                    failed.append(self.meta[cid]["name"])
                    halted = self.orgs[cid].halted      # what it really is now, so the boss can try again
                    self.meta[cid]["paused"] = halted
                    if halted:
                        self.meta[cid]["paused_by_all"] = True
                    else:
                        self.meta[cid].pop("paused_by_all", None)
                self.orgs[cid].bus.emit("reload", {"paused": self.orgs[cid].halted})
            if failed:
                self._save_registry()
            for other in self.active_orgs():
                other.bus.emit("companies", {"list": self.list()})
            return {"changed": len(ids) - len(failed), "failed": failed, "companies": self.list()}

    def ultra_off_all(self) -> dict:
        """Ultra off in every business, paused ones too, so none brings it back later."""
        on = [org for org in self.active_orgs() if org.ultra]
        for org in on:
            org.set_ultra(False)
        for org in self.active_orgs():
            org.bus.emit("companies", {"list": self.list()})
        return {"changed": len(on), "companies": self.list()}

    async def archive(self, cid: str) -> dict:
        async with self._pausing:
            return await self._archive(cid)

    async def _archive(self, cid: str) -> dict:
        if cid not in self.orgs:
            raise CompanyError("That business isn't running.")
        if len(self.orgs) == 1:
            raise CompanyError("You can't archive your only running business.")
        await self._stop_one(cid)
        self.meta[cid]["archived"] = True
        self.meta[cid].pop("paused_by_all", None)
        self.meta[cid].pop("paused", None)    # Restore starts it working again
        self.meta[cid]["archived_at"] = time.time()
        self._save_registry()
        for other in self.active_orgs():
            other.bus.emit("companies", {"list": self.list()})
        return self.summary(cid)

    def _own_folder(self, cid: str) -> bool:
        """Does this folder belong to this business alone? Only then may deleting the business delete it: a real folder right
        in the businesses' folder (not a link or junction to another place), with no other business in or around it."""
        ws = Path(self.meta[cid]["workspace"])
        folder = self._abs(self.meta[cid]["workspace"])
        paths = [ws if ws.is_absolute() else self.base / ws] + ([Path(self.cfg["workspace_root"])] if folder == self.default_root else [])
        paths = [p.parent.resolve() / p.name for p in paths]     # a link higher up (the files were moved) is fine
        others = [self._abs(x["workspace"]) for c, x in self.meta.items() if c != cid]
        return (folder.is_dir() and folder.parent == self.base
                and all(os.path.normcase(os.path.abspath(p)) == os.path.normcase(folder) for p in paths)
                and not any(o == folder or folder in o.parents or o in folder.parents for o in others))

    def _finish_deleting(self) -> None:
        """Remove the folders of deleted businesses. One that was in the way, or a stop halfway, is tried again at the next start."""
        left = []
        for name in self.deleting:
            gone = self.base / name
            used = [self._abs(m["workspace"]) for m in self.meta.values()]      # an edited or restored list may point here again
            if (re.fullmatch(r"\.deleted-[0-9a-f]{32}", name) and gone.is_dir() and gone.resolve() == gone
                    and not any(u == gone or gone in u.parents or u in gone.parents for u in used)):
                shutil.rmtree(gone, **{"onexc" if sys.version_info >= (3, 12) else "onerror": _unlock})
                left += [name] * gone.exists()
        if left != self.deleting:
            self.deleting = left
            self._save_registry()

    async def delete(self, cid: str, name: str) -> dict:
        """Delete an archived business and its files for good. name: typed by the boss, so a wrong click deletes nothing."""
        async with self._pausing:
            m = self.meta.get(cid)
            if not m:
                raise CompanyError(f"No business with id '{cid}'.")
            if not m.get("archived") or cid in self.orgs:
                raise CompanyError("Archive this business before you delete it.")
            if " ".join((name or "").split()).lower() != " ".join(m["name"].split()).lower():
                raise CompanyError(f"That isn't its name, so nothing was deleted. Type {m['name']} to delete it.")
            folder, own = self._abs(m["workspace"]), self._own_folder(cid)
            gone = f".deleted-{uuid.uuid4().hex}" if own else ""
            before, was = dict(self.meta), (self.no_default, self.last_open, self.deleting)
            del self.meta[cid]
            self.no_default = self.no_default or folder == self.default_root
            self.last_open = "" if self.last_open == cid else self.last_open
            self.deleting = [*self.deleting, gone] if gone else self.deleting

            def undo() -> None:
                self.meta, (self.no_default, self.last_open, self.deleting) = before, was
            # The list first: stopped at any point, the files are still whole or they're ones the boss confirmed.
            try:
                self._save_registry()
            except OSError as e:
                undo()
                raise CompanyError(f"Nothing was deleted: the list of businesses couldn't be saved ({e}).") from e
            if gone:
                try:
                    folder.rename(self.base / gone)      # all or nothing: when a file is open elsewhere, everything stays
                except OSError as e:
                    undo()
                    self._save_registry()
                    raise CompanyError(f"Nothing was deleted: a file in {folder} is open in another program. Close it and try again.") from e
            for other in self.active_orgs():
                other.bus.emit("companies", {"list": self.list()})
            await asyncio.to_thread(self._finish_deleting)
            left = self.base / gone if gone in self.deleting else folder if not own and folder.exists() else None
            return {"ok": True, "name": m["name"], "kept": str(left) if left else ""}

    async def restore(self, cid: str) -> dict:
        async with self._pausing:
            return await self._restore(cid)

    async def _restore(self, cid: str) -> dict:
        m = self.meta.get(cid)
        if not m or not m.get("archived"):
            raise CompanyError("That business isn't archived.")
        m["archived"] = False
        m.pop("archived_at", None)
        self._save_registry()
        self._make(cid)
        await self._start_one(cid, load=True)
        if cid in self.newer:
            raise CompanyError(NEWER)
        for other in self.active_orgs():
            other.bus.emit("companies", {"list": self.list()})
        return self.summary(cid)
