"""A pool of GPU machines on your network running Ollama and/or ComfyUI.

Requests go to a machine that has the model and a free slot. When every slot is busy, callers queue.
Machines that stop answering are skipped until they come back.

An Ollama and a ComfyUI on the same machine share one graphics card, and both try to fill it. So they take turns:
each card has one lease, held either by local-model work (Ollama requests, OpenClaw/Hermes runs) or by image jobs,
never both. Before an image job, Workforce waits for running model requests to finish, holds new ones back and
unloads Ollama's models; before model work resumes, it asks ComfyUI to free its memory."""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import urlparse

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
    checkpoints: list[str] = field(default_factory=list)   # ComfyUI image models installed there
    unets: list[str] = field(default_factory=list)         # ComfyUI diffusion models (Krea 2, Flux 2, ...)
    found_at: str = ""        # set when Workforce found it on a different local port than configured
    gpu_group: str = ""       # hosts with the same group share one graphics card (default: same machine)

    def to_dict(self) -> dict:
        return dict(self.__dict__)


@dataclass
class GpuLease:
    """Who is using one shared graphics card: local models (llm) or image jobs, never both at once."""
    key: str
    llm: int = 0              # model requests and local agent runs using the card now
    images: int = 0           # image jobs using the card now
    llm_waiting: int = 0
    image_waiting: int = 0
    long: int = 0             # of `llm`: whole agent runs (OpenClaw, Hermes), which hold the card for minutes
    holders: list[str] = field(default_factory=list)
    last: str = ""            # what last had memory on the card: llm | image
    switching: str = ""       # set while clearing the card for the other side
    batch: int = 0            # image jobs since images took the card
    batch_started: float = 0.0
    tickets: int = 0          # model requests let in ahead of waiting images, when images have had their turn

    @property
    def mode(self) -> str:
        return "image" if self.images else "llm" if self.llm else ""

    def view(self) -> dict:
        who = ", ".join(self.holders)
        if self.switching:
            text = self.switching
        elif self.images:
            text = f"image job: {who}"
        elif self.llm:
            text = f"local models: {who}"
        else:
            text = "free"
        waiting = [f"{self.image_waiting} image job{'s' * (self.image_waiting != 1)}" if self.image_waiting else "",
                   f"{self.llm_waiting} model request{'s' * (self.llm_waiting != 1)}" if self.llm_waiting else ""]
        waiting = [w for w in waiting if w]
        if waiting:
            text += f" ({' and '.join(waiting)} waiting)"
        return {"group": self.key, "mode": self.mode, "holders": list(self.holders), "llm_waiting": self.llm_waiting,
                "image_waiting": self.image_waiting, "switching": self.switching, "text": text}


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
        self.notes: list[str] = []     # what auto-detection changed (shown on Setup)
        self._refreshing = asyncio.Lock()
        self._cond = asyncio.Condition()
        for kind in ("ollama", "comfyui"):
            sec = cfg.get(kind, {})
            if not sec.get("enabled", True):
                continue
            hosts = sec.get("hosts") or [{"name": "local", "url": sec.get("url")}]
            for i, h in enumerate(hosts):
                self.hosts.append(Host(name=h.get("name") or f"{kind}-{i}", url=str(h["url"]).rstrip("/"), kind=kind,
                                       max_concurrent=int(h.get("max_concurrent", 1)), priority=int(h.get("priority", i)),
                                       gpu_group=str(h.get("gpu_group") or "")))
        self.leases: dict[str, GpuLease] = {}

    def status(self) -> list[dict]:
        out = []
        for h in self.hosts:
            d = h.to_dict()
            key = self.group_of(h)
            d["gpu_group"] = key
            d["gpu_lease"] = self._lease(key).view() if self.shared(key) else None
            out.append(d)
        return out

    # ------------------------------------------------------------------ shared graphics cards
    def _gpu_cfg(self) -> dict:
        g = self.cfg.get("gpu") or {}
        return {"share": g.get("share", "auto"), "max_image_batch": int(g.get("max_image_batch", 3)),
                "image_batch_s": float(g.get("image_batch_s", 300)), "unload_ollama": g.get("unload_ollama", True),
                "free_comfyui": g.get("free_comfyui", True)}

    def group_of(self, h: Host) -> str:
        """Which graphics card a host runs on: its `gpu_group` from config, else its machine (this computer = local)."""
        if h.gpu_group:
            return h.gpu_group
        from .discover import is_local_url
        if is_local_url(h.url):
            return "local"
        try:
            return (urlparse(h.url).hostname or h.url).lower()
        except ValueError:
            return h.url

    def shared(self, key: str) -> bool:
        """A card is shared when an Ollama and a ComfyUI both run on it."""
        if self._gpu_cfg()["share"] in (False, "off", "no"):
            return False
        kinds = {h.kind for h in self.hosts if self.group_of(h) == key}
        return {"ollama", "comfyui"} <= kinds

    def _lease(self, key: str) -> GpuLease:
        if key not in self.leases:
            self.leases[key] = GpuLease(key)
        return self.leases[key]

    def _shared_lease(self, h: Host) -> GpuLease | None:
        key = self.group_of(h)
        return self._lease(key) if self.shared(key) else None

    def _batch_spent(self, g: GpuLease) -> bool:
        gc = self._gpu_cfg()
        return g.batch >= gc["max_image_batch"] or (g.batch > 0 and time.monotonic() - g.batch_started > gc["image_batch_s"])

    def _admits(self, g: GpuLease | None, side: str, long: bool = False) -> bool:
        if g is None:
            return True
        if g.switching:
            return False
        if side == "image":
            if g.llm:
                return False
            # Images have had their turn and model work is waiting: let it go first.
            return not (g.llm_waiting and self._batch_spent(g))
        if g.images:
            return False
        if g.image_waiting:
            # An image job is waiting: new model work queues behind it, so the card can empty. Not when a whole agent
            # run holds the card anyway (it can't empty until that ends), and not for requests let in on a ticket.
            if g.tickets > 0 or (g.long and not long):
                return True
            return self._batch_spent(g)    # images just had a full turn: model work goes first
        return True

    def _take(self, g: GpuLease, side: str, label: str, long: bool = False) -> str:
        """Record that `label` now uses the card. Returns the clearing work to do first: unload | free | ''."""
        g.holders.append(label)
        if side == "image":
            if g.last != "image" or g.batch == 0:
                g.batch, g.batch_started = 0, time.monotonic()
            g.batch += 1
            g.images += 1
            g.tickets = 0
            g.last = "image"
            return "unload"
        if g.image_waiting and not (g.long and not long):
            if g.tickets <= 0:       # first one in after an image turn: let in everyone already waiting
                g.tickets = max(g.llm_waiting, 1)
            g.tickets -= 1
        g.llm += 1
        g.long += int(long)
        g.batch = 0
        if g.last == "image":
            g.last = "llm"
            g.switching = "Freeing ComfyUI's memory"
            return "free"
        g.last = "llm"
        return ""

    def _give_back(self, g: GpuLease, side: str, label: str, long: bool = False) -> None:
        if label in g.holders:
            g.holders.remove(label)
        if side == "image":
            g.images -= 1
        else:
            g.llm -= 1
            g.long -= int(long)

    def _wait_text(self, g: GpuLease | None, side: str) -> str:
        if g is None:
            return ""
        if g.switching:
            return f"Waiting for the GPU: {g.switching[0].lower()}{g.switching[1:]}"
        if side == "image":
            if g.llm:
                return f"Waiting for the GPU: local models are finishing ({', '.join(g.holders)})"
            if g.llm_waiting:
                return "Waiting for the GPU: local models get a turn first"
            return ""
        if g.images:
            return "Waiting for the GPU: an image job is running"
        if g.image_waiting:
            return "Waiting for the GPU: an image job is next"
        return ""

    async def _clear(self, g: GpuLease, work: str, on_wait=None) -> None:
        """Make room on the card: unload Ollama's models before images, or free ComfyUI's memory before models.
        Failures here are not fatal: the job runs anyway."""
        try:
            if self.cfg.get("mock_mode"):
                return
            gc = self._gpu_cfg()
            same = [h for h in self.hosts if self.group_of(h) == g.key]
            async with httpx.AsyncClient(timeout=httpx.Timeout(30, connect=3)) as c:
                if work == "unload" and gc["unload_ollama"]:
                    for h in (h for h in same if h.kind == "ollama"):
                        await self._unload_ollama(c, h, on_wait)
                elif work == "free" and gc["free_comfyui"]:
                    for h in (h for h in same if h.kind == "comfyui"):
                        try:
                            await c.post(f"{h.url}/free", json={"unload_models": True, "free_memory": True})
                        except httpx.HTTPError:
                            pass
        except Exception:     # clearing the card is best effort; the job itself reports real failures
            pass
        finally:
            if work == "free":
                async with self._cond:
                    g.switching = ""
                    self._cond.notify_all()
                self.on_change()

    async def _unload_ollama(self, c: httpx.AsyncClient, h: Host, on_wait=None) -> None:
        try:
            r = await c.get(f"{h.url}/api/ps")
            r.raise_for_status()
            loaded = [m.get("name") or m.get("model") for m in r.json().get("models", [])]
            loaded = [m for m in loaded if m]
            if not loaded:
                return
            if on_wait:
                on_wait(f"Unloading local models from the GPU for an image job ({', '.join(loaded)})")
            for m in loaded:
                await c.post(f"{h.url}/api/generate", json={"model": m, "keep_alive": 0})
            for _ in range(20):          # Ollama frees the memory a moment after it answers
                r = await c.get(f"{h.url}/api/ps")
                if r.status_code != 200 or not r.json().get("models"):
                    return
                await asyncio.sleep(0.5)
        except (httpx.HTTPError, ValueError):
            pass

    def _local_llm_leases(self) -> list[GpuLease]:
        """The shared cards that OpenClaw and Hermes use: the ones under this computer's Ollama."""
        from .discover import is_local_url
        keys = {self.group_of(h) for h in self.hosts if h.kind == "ollama" and is_local_url(h.url)}
        return [self._lease(k) for k in sorted(keys) if self.shared(k)]

    @asynccontextmanager
    async def hold_gpu(self, who: str = "", on_wait=None):
        """Hold the model side of this computer's shared card for a whole local agent run (OpenClaw, Hermes), which
        talks to Ollama itself. Image jobs wait for it, and it waits for a running image job."""
        leases = self._local_llm_leases()
        if not leases:
            yield
            return
        label = who or "local agent"
        async with self._cond:
            for g in leases:
                g.llm_waiting += 1
            try:
                while not all(self._admits(g, "llm", long=True) for g in leases):
                    if on_wait:
                        on_wait(next((t for g in leases if (t := self._wait_text(g, "llm"))), "Waiting for the GPU"))
                    self.on_change()
                    try:
                        await asyncio.wait_for(self._cond.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        pass
                work = [(g, self._take(g, "llm", label, long=True)) for g in leases]
            finally:
                for g in leases:
                    g.llm_waiting -= 1
        self.on_change()
        try:
            for g, w in work:
                if w:
                    await self._clear(g, w, on_wait)
            yield
        finally:
            async with self._cond:
                for g in leases:
                    self._give_back(g, "llm", label, long=True)
                self._cond.notify_all()
            self.on_change()

    # ------------------------------------------------------------------ health
    async def refresh(self) -> None:
        async with self._refreshing:    # one check at a time, so a found machine is moved (and reported) once
            await self._refresh()

    async def _refresh(self) -> None:
        async with httpx.AsyncClient(timeout=httpx.Timeout(4, connect=2)) as c:
            await asyncio.gather(*(self._check(c, h) for h in self.hosts), return_exceptions=True)
            # Not where the config says? Look on the other usual local ports (ComfyUI Desktop uses 8000).
            await asyncio.gather(*(self._relocate(c, h) for h in self.hosts if h.up is False), return_exceptions=True)
        if not self.cfg.get("mock_mode"):
            from .discover import adapt
            for note in adapt(self.cfg, self.hosts):
                self.notes = (self.notes + [note])[-20:]
        self.on_change()

    async def _relocate(self, c: httpx.AsyncClient, h: Host) -> None:
        from .discover import candidate_urls, is_local_url
        if self.cfg.get("mock_mode") or not is_local_url(h.url):
            return
        taken = {o.url for o in self.hosts if o is not h}
        for url in candidate_urls(h.kind, [h.url]):
            if url == h.url or url in taken:
                continue
            probe = Host(name=h.name, url=url, kind=h.kind)
            await self._check(c, probe)
            if probe.up:
                old = h.url
                h.url, h.up, h.error, h.models, h.gpu = url, True, "", probe.models, probe.gpu
                h.vram_free_gb, h.checkpoints, h.found_at = probe.vram_free_gb, probe.checkpoints, url
                h.unets = probe.unets
                self.notes = (self.notes + [f"{h.kind}: found it running at {url} (configured {old})"])[-20:]
                return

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
                try:
                    from .discover import parse_checkpoint_list
                    oi = await c.get(f"{h.url}/object_info/CheckpointLoaderSimple")
                    if oi.status_code == 200:
                        h.checkpoints = parse_checkpoint_list(oi.json())
                    un = await c.get(f"{h.url}/object_info/UNETLoader")
                    if un.status_code == 200:
                        h.unets = parse_checkpoint_list(un.json(), "UNETLoader", "unet_name")
                except (httpx.HTTPError, ValueError):
                    pass
            h.up, h.error = True, ""
        except httpx.HTTPStatusError as e:
            h.up = False
            h.error = (comfyui_restart_msg(h, e.response.status_code) if h.kind == "comfyui" and e.response.status_code >= 500
                       else f"{type(e).__name__}: {e}")[:300]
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
    async def use(self, kind: str, model: str | None = None, pin: str | None = None, on_wait=None, exclude: set | None = None,
                  who: str = ""):
        """Reserve a slot on the best host, and its graphics card if an Ollama and a ComfyUI share it.
        Calls on_wait(text) every few seconds while queued."""
        cands = [h for h in self.candidates(kind, model, pin) if not exclude or h.name not in exclude]
        if not cands:
            raise RuntimeError(f"No {kind} machines configured")
        side = "image" if kind == "comfyui" else "llm"
        label = who or ("image job" if side == "image" else "model request")
        leases = {id(g): g for g in (self._shared_lease(h) for h in cands) if g is not None}
        chosen: Host | None = None
        lease: GpuLease | None = None
        work = ""
        async with self._cond:
            for h in cands:
                h.queued += 1
            for g in leases.values():
                if side == "image":
                    g.image_waiting += 1
                else:
                    g.llm_waiting += 1
            try:
                while True:
                    free = [h for h in cands if h.inflight < h.max_concurrent and self._admits(self._shared_lease(h), side)]
                    if free:
                        chosen = free[0]
                        chosen.inflight += 1
                        lease = self._shared_lease(chosen)
                        if lease is not None:
                            work = self._take(lease, side, label)
                        break
                    if on_wait:
                        why = next((t for h in cands if (t := self._wait_text(self._shared_lease(h), side))), "")
                        on_wait(why or f"Waiting for a free GPU ({', '.join(h.name for h in cands)} busy)")
                    self.on_change()
                    try:
                        await asyncio.wait_for(self._cond.wait(), timeout=5)
                    except asyncio.TimeoutError:
                        pass
            finally:
                for h in cands:
                    h.queued -= 1
                for g in leases.values():
                    if side == "image":
                        g.image_waiting -= 1
                    else:
                        g.llm_waiting -= 1
        self.on_change()
        try:
            if lease is not None and work:
                await self._clear(lease, work, on_wait)
            yield chosen
            chosen.served += 1
        finally:
            async with self._cond:
                chosen.inflight -= 1
                if lease is not None:
                    self._give_back(lease, side, label)
                self._cond.notify_all()
            self.on_change()

    # ------------------------------------------------------------------ ComfyUI health, checked before an image job
    async def comfyui_ready(self, pin: str | None = None) -> tuple[list[Host], str]:
        """Ask each ComfyUI machine for its stats, quickly. Returns the ones that answer, and why the others don't,
        so an image job fails in seconds (without clearing the card) when ComfyUI is down or broken."""
        cands = self.candidates("comfyui", pin=pin)
        if self.cfg.get("mock_mode"):
            return cands, ""
        ok, why = [], []
        async with httpx.AsyncClient(timeout=httpx.Timeout(5, connect=2)) as c:
            for h in cands:
                try:
                    r = await c.get(f"{h.url}/system_stats")
                except httpx.HTTPError as e:
                    msg = f"ComfyUI on {h.name} isn't running at {h.url} ({type(e).__name__}). Start ComfyUI, then try again."
                    self.mark_down(h, msg)
                    why.append(msg)
                    continue
                if r.status_code >= 500:
                    msg = comfyui_restart_msg(h, r.status_code)
                    self.mark_down(h, msg)
                    why.append(msg)
                    continue
                ok.append(h)
        return ok, " ".join(why)


def comfyui_restart_msg(h: Host, status: int) -> str:
    return (f"ComfyUI needs a restart: {h.name} ({h.url}) answers with HTTP {status}. This usually means its graphics "
            f"card driver crashed (for example after running out of GPU memory). Close and reopen ComfyUI, then try again.")
