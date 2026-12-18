"""A pool of GPU machines on your network running Ollama and/or ComfyUI.

Requests go to a machine that has the model and a free slot. When every slot is busy, callers queue.
Machines that stop answering are skipped until they come back."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import httpx


@dataclass
class Host:
    name: str
    url: str
    kind: str                 # ollama | comfyui
    max_concurrent: int = 1
    priority: int = 0         # lower = preferred when equally busy
    inflight: int = 0
    queued: int = 0
    up: bool | None = None    # None = not checked yet
    models: list[str] = field(default_factory=list)
    gpu: str = ""
    vram_free_gb: float | None = None
    error: str = ""
    served: int = 0
    last_check: float = 0.0

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def _model_match(want: str, have: list[str]) -> bool:
    if not want or not have:
        return True  # unknown inventory: allow
    w = want if ":" in want else want + ":latest"
    return any(h == want or h == w for h in have)


class ComputePool:
    def __init__(self, cfg: dict, on_change=None):
        self.cfg = cfg
        self.on_change = on_change or (lambda: None)
        self.hosts: list[Host] = []
        self._cond = asyncio.Condition()
        for kind in ("ollama", "comfyui"):
            sec = cfg.get(kind, {})
            if not sec.get("enabled", True):
                continue
            hosts = sec.get("hosts") or [{"name": "local", "url": sec.get("url")}]
            for i, h in enumerate(hosts):
                self.hosts.append(Host(name=h.get("name") or f"{kind}-{i}", url=str(h["url"]).rstrip("/"), kind=kind,
                                       max_concurrent=int(h.get("max_concurrent", 1)), priority=int(h.get("priority", i))))

    def status(self) -> list[dict]:
        return [h.to_dict() for h in self.hosts]

    # ------------------------------------------------------------------ health
    async def refresh(self) -> None:
        async with httpx.AsyncClient(timeout=httpx.Timeout(4, connect=2)) as c:
            await asyncio.gather(*(self._check(c, h) for h in self.hosts), return_exceptions=True)
        self.on_change()

    async def _check(self, c: httpx.AsyncClient, h: Host) -> None:
        h.last_check = time.time()
        try:
            if h.kind == "ollama":
                r = await c.get(f"{h.url}/api/tags")
                r.raise_for_status()
                h.models = sorted(m.get("name", "") for m in r.json().get("models", []))
            else:
                r = await c.get(f"{h.url}/system_stats")
                r.raise_for_status()
                devs = r.json().get("devices", [])
                if devs:
                    h.gpu = devs[0].get("name", "")
                    free = devs[0].get("vram_free")
                    h.vram_free_gb = round(free / 1e9, 1) if free else None
            h.up, h.error = True, ""
        except (httpx.HTTPError, ValueError) as e:
            h.up, h.error = False, f"{type(e).__name__}: {e}"[:200]

    async def run_forever(self, every_s: float = 20.0) -> None:
        while True:
            try:
                await self.refresh()
            except Exception:
                pass
            await asyncio.sleep(every_s)

    def mark_down(self, h: Host, err: str) -> None:
        h.up, h.error = False, err[:200]
        self.on_change()

    # ------------------------------------------------------------------ routing
    def candidates(self, kind: str, model: str | None = None, pin: str | None = None) -> list[Host]:
        hs = [h for h in self.hosts if h.kind == kind]
        if pin:
            pinned = [h for h in hs if h.name == pin or h.url == pin.rstrip("/")]
            if pinned:
                return pinned
        ok = [h for h in hs if h.up is not False and _model_match(model or "", h.models)]
        if not ok:
            ok = [h for h in hs if h.up is not False] or hs   # last resort: try anything
        return sorted(ok, key=lambda h: (h.inflight / max(1, h.max_concurrent), h.priority))

    @asynccontextmanager
    async def use(self, kind: str, model: str | None = None, pin: str | None = None, on_wait=None, exclude: set | None = None):
        """Reserve a slot on the best host. Calls on_wait(text) every few seconds while queued."""
        cands = [h for h in self.candidates(kind, model, pin) if not exclude or h.name not in exclude]
        if not cands:
            raise RuntimeError(f"No {kind} machines configured")
        for h in cands:
            h.queued += 1
        self.on_change()
        chosen: Host | None = None
        try:
            async with self._cond:
                while True:
                    free = [h for h in cands if h.inflight < h.max_concurrent]
                    if free:
                        chosen = free[0]
                        chosen.inflight += 1
                        break
                    if on_wait:
                        on_wait(f"Waiting for a free GPU ({', '.join(h.name for h in cands)} busy)")
                    try:
                        await asyncio.wait_for(self._cond.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        pass
        finally:
            for h in cands:
                h.queued -= 1
        self.on_change()
        try:
            yield chosen
            chosen.served += 1
        finally:
            async with self._cond:
                chosen.inflight -= 1
                self._cond.notify_all()
            self.on_change()
