"""A pool of GPU machines on your network running Ollama and/or ComfyUI.

Requests go to a machine that has the model and a free slot. When every slot is busy, callers queue.
Machines that stop answering are skipped until they come back.

An Ollama and a ComfyUI on the same machine share one graphics card, and both try to fill it. So they take turns:
each card has one lease, held either by local-model work (Ollama requests, OpenClaw/Hermes runs) or by image jobs,
never both. Before an image job, Workforce waits for running model requests to finish, holds new ones back and
unloads Ollama's models; before model work resumes, it asks ComfyUI to free its memory.

Two more things keep a shared card calm:
- Image jobs Workforce didn't start (a script posting to ComfyUI directly) are seen in ComfyUI's queue and hold the
  card too: model work waits, and Ollama is unloaded, until that queue is empty. Those jobs are never touched.
- Requests are grouped by model: while one model is loaded, its requests go first, and Workforce switches to another
  model only when the loaded one has no work left, or after the other has waited `gpu.model_switch_after_s`.
- Incompatible models wait for the entire agent run, including gaps between its requests."""
from __future__ import annotations

import asyncio
import csv
import datetime
import errno
import io
import os
import re
import sys
import time
import uuid
from collections import Counter, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx

from . import net
from . import errorlog, resource_guard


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
    vram_total_gb: float | None = None
    model_gb: dict = field(default_factory=dict)    # Ollama: each model's size on disk
    error: str = ""
    served: int = 0
    last_check: float = 0.0
    slow: bool = False        # the last check got no answer in time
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
    turns: list[object] = field(default_factory=list)  # arrival order at an exclusive command
    command: str = ""
    holders: list[str] = field(default_factory=list)
    last: str = ""            # what last had memory on the card: llm | image
    switching: str = ""       # set while clearing the card for the other side
    batch: int = 0            # image jobs since images took the card
    batch_started: float = 0.0
    tickets: int = 0          # model requests let in ahead of waiting images, when images have had their turn
    outside: tuple | None = None   # (running, waiting) image jobs in ComfyUI's queue that Workforce didn't start
    outside_cleared: bool = False  # Ollama was unloaded for them
    loaded: tuple | None = None    # (model, num_ctx) of the model work let in last: what Ollama has loaded
    active_keys: Counter = field(default_factory=Counter)    # models of the requests running now
    long_keys: Counter = field(default_factory=Counter)      # models of the agent runs holding the card
    own_keys: set = field(default_factory=set)               # of those: read from the agent's own settings, not a tier's
    waiting_keys: Counter = field(default_factory=Counter)   # models of the requests waiting
    ps_seen: set = field(default_factory=set)                # models Ollama had loaded at the last look
    loads: deque = field(default_factory=lambda: deque(maxlen=500))   # (time, model) each time Ollama loaded one
    reload_alerted: float = 0.0

    ollama_mem: tuple | None = None   # (dedicated, shared) GB of Ollama's runner on this card, from Windows' counters
    host_backed: bool = False         # most of Ollama's model sits in shared system RAM, not VRAM
    drain_for: tuple | None = None
    spill: bool = False
    host_checked: float = 0.0
    last_use: dict[str, float] = field(default_factory=dict)
    expires: dict[str, str] = field(default_factory=dict)       # when Ollama lets each model go: it moves with every use

    def resident(self, key):
        return bool(key and key[0] in self.ps_seen)

    @property
    def mode(self) -> str:
        return "command" if self.command else "image" if self.images else "outside" if self.outside else "llm" if self.llm else ""

    def reloads(self, within_s: float = 3600) -> list[str]:
        now = time.time()
        return [m for t, m in self.loads if now - t <= within_s]

    def outside_text(self) -> str:
        r, w = self.outside or (0, 0)
        return f"picture job sent straight to ComfyUI, by a staff script or another program ({r} running, {w} waiting)"

    def view(self) -> dict:
        who = ", ".join(self.holders)
        if self.switching:
            text = self.switching
        elif self.outside and not self.images:
            text = self.outside_text() + (f"; still finishing: {who}" if who else "")
        elif self.host_backed and self.ollama_mem and not self.images:
            placement = "mostly in system RAM" if self.ollama_mem[1] > self.ollama_mem[0] else "partly in system RAM"
            text = (f"local models: {who or 'idle'}; Ollama's model is {placement} "
                    f"({self.ollama_mem[0]:.1f} GB VRAM, {self.ollama_mem[1]:.1f} GB shared)")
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
                "image_waiting": self.image_waiting, "switching": self.switching, "text": text,
                "outside": {"running": self.outside[0], "waiting": self.outside[1]} if self.outside else None,
                "loaded_model": _key_text(self.loaded) if self.loaded else "", "reloads_last_hour": len(self.reloads()),
                "ollama_gpu_memory_gb": ({"dedicated": self.ollama_mem[0], "shared": self.ollama_mem[1]}
                                         if self.ollama_mem else None),
                "ollama_in_system_ram": self.host_backed}


RUNNER_EXES = ("llama-server.exe", "ollama_llama_server.exe")   # Ollama's model processes, new and old
_COUNTER = re.compile(r"pid_(\d+)_luid_(\w+?)_phys_\d+\)\\(Dedicated|Shared) Usage$", re.I)


def parse_gpu_counters(text: str, pids: set[int]) -> tuple[float, float] | None:
    """(dedicated, shared) GB for these processes from `typeperf` CSV of Windows' GPU Process Memory counters, on the
    adapter where they use the most."""
    rows = [r for r in csv.reader(io.StringIO(text.strip())) if r]
    rows = [r for r in rows if r[0].startswith("(PDH") or r[0][:1].isdigit()]
    if len(rows) < 2:
        return None
    header, values = rows[0], rows[-1]
    per_adapter: dict[str, list[float]] = {}
    for name, val in zip(header[1:], values[1:]):
        m = _COUNTER.search(name)
        if not m or int(m.group(1)) not in pids:
            continue
        try:
            v = float(val) / 1e9
        except ValueError:
            continue
        slot = per_adapter.setdefault(m.group(2).lower(), [0.0, 0.0])
        slot[0 if m.group(3).lower() == "dedicated" else 1] += v
    if not per_adapter:
        return None
    ded, shared = max(per_adapter.values(), key=lambda x: x[0] + x[1])
    return round(ded, 2), round(shared, 2)


async def _run_quiet(*argv: str, timeout: float = 15) -> str:
    proc = await asyncio.create_subprocess_exec(*argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return ""
    return out.decode(errors="replace")


def parse_card_use(text: str) -> tuple[float | None, float | None]:
    """(GB of graphics memory held in system memory, how busy the busiest engine is in percent) from `typeperf` CSV of
    Windows' GPU counters. None for one that isn't there."""
    rows = [r for r in csv.reader(io.StringIO(text.strip())) if r]
    rows = [r for r in rows if r[0].startswith("(PDH") or r[0][:1].isdigit()]
    if len(rows) < 2:
        return None, None
    shared: dict[str, float] = {}
    own: dict[str, float] = {}
    engines: Counter = Counter()      # (card, engine) -> what all programs use of it
    for name, val in zip(rows[0][1:], rows[-1][1:]):
        try:
            v = float(val)
        except ValueError:
            continue
        if m := re.search(r"GPU Adapter Memory\((.+)\)\\(Shared|Dedicated) Usage$", name):
            (shared if m.group(2) == "Shared" else own)[m.group(1)] = v / 1e9
        elif m := re.search(r"GPU Engine\(pid_\d+_(luid_\w+?_eng_\d+)_", name):
            engines[m.group(1)] += v
    # The card with the most memory of its own in use: graphics built into the processor always use the computer's.
    card = max(shared, key=lambda k: (own.get(k, 0), shared[k]), default=None)
    return (round(shared[card], 2) if card else None), (round(max(engines.values()), 1) if engines else None)


def linux_card_use(drm: str = "/sys/class/drm") -> tuple[float | None, float | None]:
    """The same from the AMD driver's own files, for the card with the most memory of its own in use."""
    cards = []
    for d in Path(drm).glob("card[0-9]*/device"):
        try:
            own, shared, busy = (int((d / n).read_text()) for n in
                                 ("mem_info_vram_used", "mem_info_gtt_used", "gpu_busy_percent"))
        except (OSError, ValueError):
            continue
        cards.append((own, shared, busy))
    if not cards:
        return None, None
    _, shared, busy = max(cards)
    return round(shared / 1e9, 2), float(busy)


async def nvidia_card_use() -> tuple[float | None, float | None]:
    """An NVIDIA card's driver says how busy it is. On Linux it doesn't put a job in system memory: the job fails."""
    try:
        out = await _run_quiet("nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits")
        return None, max(float(x) for x in out.split())
    except (OSError, ValueError):
        return None, None


async def card_use() -> tuple[float | None, float | None]:
    if sys.platform.startswith("linux"):
        found = linux_card_use()
        return found if found[1] is not None else await nvidia_card_use()
    if os.name != "nt":
        return None, None
    return parse_card_use(await _run_quiet("typeperf", r"\GPU Adapter Memory(*)\Shared Usage", r"\GPU Adapter Memory(*)\Dedicated Usage",
                                           r"\GPU Engine(*)\Utilization Percentage", "-sc", "1", timeout=30))


def linux_listener(port: int, proc: str = "/proc") -> int | None:
    sockets, read = set(), False
    for name in ("tcp", "tcp6"):
        try:
            rows = [r.split() for r in Path(proc, "net", name).read_text().splitlines()[1:]]
        except OSError:
            continue
        read = True
        sockets |= {f"socket:[{r[9]}]" for r in rows if len(r) > 9 and r[3] == "0A" and int(r[1].rsplit(":", 1)[1], 16) == port}
    if not sockets:
        return 0 if read else None
    for fd in Path(proc).glob("[0-9]*/fd"):
        try:
            if any(os.readlink(f) in sockets for f in fd.iterdir()):
                return int(fd.parent.name)
        except OSError:          # another account's program, or one that just ended
            continue
    return None


async def listener(port: int) -> int | None:
    """The process listening on this computer's port: 0 when none is, None when that can't be told."""
    if sys.platform.startswith("linux"):
        return await asyncio.to_thread(linux_listener, port)
    if os.name != "nt":
        return None
    out = await _run_quiet("netstat", "-ano")
    rows = [r for line in out.splitlines() if len(r := line.split()) == 5 and r[0] == "TCP"]
    if not rows:
        return None
    return next((int(r[4]) for r in rows if r[1].endswith(f":{port}") and r[2] in ("0.0.0.0:0", "[::]:0")), 0)


@dataclass
class CardUse:
    """One person's turn on the card (a command, or a picture job), as the guard follows it."""
    tell: object = None         # (text, passing) -> None: a note to them; passing: only worth reading now
    command: bool = False
    over: asyncio.Event = field(default_factory=asyncio.Event)      # set when the guard ends a command's turn
    why: str = ""
    spill_since: float = 0.0
    spill_told: bool = False
    comfy: int = 0              # the ComfyUI process seen during the turn
    comfy_gone: bool = False
    idle_since: float = 0.0
    cpu: object = lambda: None  # () -> seconds of processor time the job has used, None when unknown
    cpu_seen: tuple[float, float] | None = None     # (when, seconds) at the last look
    memory: object = lambda: None                   # () -> GB the job has reserved, None when unknown
    in_comfy: float = 0.0       # the most ComfyUI held during the turn

    def all_memory(self, comfy: float) -> float | None:
        own = self.memory()
        if own is None and not comfy:
            return None
        self.in_comfy = max(self.in_comfy, comfy)
        return (own or 0.0) + comfy

    def resting(self, now: float) -> bool:
        """Has the job done next to nothing since the last look? Loading or encoding is work, on an idle card too."""
        used, before = self.cpu(), self.cpu_seen
        self.cpu_seen = None if used is None else (now, used)
        return used is not None and before is not None and 0 <= used - before[1] <= IDLE_CPU * (now - before[0])


async def windows_gpu_memory() -> tuple[float, float] | None:
    """How much of Ollama's runners is in VRAM (dedicated) and in shared system RAM, from Windows' counters."""
    if os.name != "nt":
        return None
    pids: set[int] = set()
    for exe in RUNNER_EXES:
        out = await _run_quiet("tasklist", "/FI", f"IMAGENAME eq {exe}", "/FO", "CSV", "/NH")
        for row in csv.reader(io.StringIO(out)):
            if len(row) > 1 and row[1].isdigit():
                pids.add(int(row[1]))
    if not pids:
        return None
    out = await _run_quiet("typeperf", r"\GPU Process Memory(*)\Dedicated Usage", r"\GPU Process Memory(*)\Shared Usage",
                           "-sc", "1")
    return parse_gpu_counters(out, pids)


def model_key(model: str | None, ctx: int | None = None) -> tuple | None:
    """(model, num_ctx) for grouping requests; None when the model isn't known."""
    m = (model or "").strip()
    if m.startswith("ollama/"):
        m = m[len("ollama/"):]
    if not m:
        return None
    return (m if ":" in m else m + ":latest", int(ctx) if ctx else None)


UNNAMED = ("a local agent's own model", None)     # an agent run whose model isn't known, while it waits


def same_model(a: tuple | None, b: tuple | None) -> bool:
    """Same model and context size (an unknown size matches any): Ollama would not reload between them."""
    if a is None or b is None:
        return True
    return a[0] == b[0] and (a[1] is None or b[1] is None or a[1] == b[1])


def _key_text(k: tuple) -> str:
    return f"{k[0]}" + (f" (ctx {k[1]})" if k[1] else "")


def _model_match(want: str, have: list[str]) -> bool:
    if not want or not have:
        return True  # unknown inventory: allow
    w = want if ":" in want else want + ":latest"
    return any(h == want or h == w for h in have)


def _reload_note() -> str:     # looked up each time, so a test's private home is used
    return os.path.join(os.path.expanduser("~"), ".workforce", "gpu_reload_failed.json")


def _read_reload_note() -> dict:
    try:
        with open(_reload_note(), encoding="utf-8") as f:
            d = __import__("json").load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


MEMORY_NOTE_AFTER_S = 600         # a short squeeze passes by itself: cards and Setup show it, the feed doesn't
MEMORY_NOTE_EVERY_S = 6 * 3600
RUN_GAP_S = 20                    # when memory isn't ample, engineers start this far apart: each takes a while to fill it
AMPLE_GB = 8.0                    # more room than this: no gap between engineers
COMFY_DOWN_S = 120                # ComfyUI closed this long, with work waiting: open it again
RUN_WAIT_TEXT = "Waiting until the computer has enough free memory"
# What work is expected to need, in GB: (until LEARN_RUNS have shown what it really takes, least, the most one run counts
# for). An engineer counts for what it takes on average while it runs: 47 of them took 0.35, and for a while 1-2.5 in one of
# six, which others then don't. A job on the card counts for its highest, with what ComfyUI takes for it: 2-13.
SIZES = {"engineer": (0.5, 0.3, 2.5), "gpu": (6.0, 2.0, 12.0)}
LEARN_RUNS = 10
RECENT_JOBS = 3                   # the last sizes kept of each card job
NEW_GB = 0.8                      # an engineer in their first GROW_S: many that start together also grow together
RESUME_GB = 0.3                   # once engineers had to wait, this much more room before the next starts: no on and off
# Fair turns. Engineers who have waited FAIR_S get in before the next job or picture on the card: until FAIR_STARTS of them
# started, FAIR_HOLD_S at most, and not again for FAIR_EVERY_S. And what engineers give back goes to a card job that has waited
# CLAIM_AFTER_S for memory, before new engineers, for CLAIM_S, and again FAIR_EVERY_S
# later. One that couldn't go even without them gets nothing.
FAIR_S, FAIR_STARTS, FAIR_HOLD_S, FAIR_EVERY_S = 300, 3, 180, 600
CLAIM_AFTER_S, CLAIM_S = 60, 1200
# On one PC Windows made its page file bigger at 91-92% in steps of 1 GB, and never below 91%. So besides the last tenth of what
# it can promise, engineers only keep room for their own commands: each takes BURST_GB more now and then, until LEARN_RUNS have
# shown how much. Not all at the same time: with n of them, the square root of n.
BURST_GB = 0.7
CALM = 0.15                       # this part of Windows' limit free: it has no reason to have made its page file bigger
FAIR_TEXT = "Waiting a few minutes: engineers who have waited longer start first"
GROW_S = 300                      # a program that hasn't taken its memory by now isn't about to
LOAD_S, IMAGE_GB = 120, 6.0       # a model being loaded takes its memory within this time; what ComfyUI takes for one
MEMORY_LOOK_S = 5
ANYWAY_S = 1800                   # a card job whose known size didn't fit by then may go alone with ALONE_GB of room
ALONE_GB = 3.0
PATIENCE_S = 600                  # a command kept waiting this long may go alone, closer to the limit
GIVE_UP_S = 6600                  # ...and after this long it's told there was no room
CARD_TRY_S = 120                  # a job that waits for memory asks for the idle card again this often, to unload what's there
# Engineers wait and something idle holds memory: unloading it costs whoever needs it next a slow load from the drive. So only
# what nobody used for IDLE_UNLOAD_S, at most once in UNLOAD_EVERY_S, and only when an engineer can start because of it.
IDLE_UNLOAD_S, UNLOAD_EVERY_S, WORTH_GB = 300, 1800, 1.5
LINE_S = 30                       # who hasn't asked for this long (paused, stopped) keeps nobody behind them waiting
CARD_LOOK_S = 15                  # how often a turn on the card is looked at
SPILL_GB, SPILL_S = 6.0, 120      # this much graphics memory in system memory, for this long, is a job that doesn't fit
IDLE_PCT, IDLE_S = 5.0, 120       # after ComfyUI stopped: a card this idle for this long is no longer being used
IDLE_CPU = 0.05                   # ...if the job itself doesn't work either: this much of one processor core
DISK_NOTE_EVERY_S = 6 * 3600       # the note that the businesses' drive is nearly full
SPILL_NOTE = ("Your job doesn't fit on the graphics card: about {gb:.0f} GB is in the computer's normal memory, which slows "
              "everyone. Make it smaller (resolution, batch, model precision, offloading settings) before the next run.")
COMFY_NOTE = ("ComfyUI stopped during your turn on the graphics card. If your job ran there, it's gone: end your command now "
              "so the next one can use the card, and find out why before you try again.")
COMFY_OVER = "Workforce ended this turn on the graphics card: ComfyUI stopped during it and the card then sat idle."


@dataclass(eq=False)
class MemoryUse:
    """Work that was let in: what it's expected to need, and what it had taken at the last reading."""
    gb: float
    used: object = None           # () -> GB now, or None when unknown
    owner: object = None          # the engineer whose command it is: that engineer's own figure includes it
    kind: str = ""                # which of SIZES it teaches
    seen: float = 0.0
    peak: float = 0.0
    total: float = 0.0
    looks: int = 0
    started: float = field(default_factory=lambda: time.monotonic())

    def look(self, less: float = 0.0) -> None:
        try:
            now = self.used() if self.used else None
        except Exception as e:  # noqa: BLE001
            errorlog.note("reading a program's memory", e)
            now = None
        if now is None:          # unknown: what it took is in the computer's own reading by now
            self.seen = self.gb if time.monotonic() - self.started >= GROW_S else 0.0
            return
        self.seen = max(0.0, now - less)
        self.peak, self.total, self.looks = max(self.peak, self.seen), self.total + self.seen, self.looks + 1


def _alerted_recently(now: float, within_s: float = 1800, what: str = "alerted_ts") -> bool:
    """The "model is in system RAM" alert was already posted in the last half hour (before a restart)."""
    try:
        return now - float(_read_reload_note().get(what, 0)) < within_s
    except (ValueError, TypeError):
        return False


def _remember_alerted(now: float, what: str = "alerted_ts") -> None:
    d = _read_reload_note()
    d[what] = now
    try:
        os.makedirs(os.path.dirname(_reload_note()), exist_ok=True)
        with open(_reload_note(), "w", encoding="utf-8") as f:
            __import__("json").dump(d, f)
    except OSError:
        pass


def card_gb(size_gb: float, ctx: int | None) -> float:
    """About how much of the card a model takes, from its size on disk and its context (on the high side)."""
    return size_gb * 1.1 + (ctx or 8192) / 1024 * 0.035


def _connection_refused(exc: BaseException) -> bool:
    """HTTPX wraps socket errors. Multiple addresses must all have refused the connection."""
    if isinstance(exc, BaseExceptionGroup):
        return all(_connection_refused(error) for error in exc.exceptions)
    if isinstance(exc, OSError) and (exc.errno in (errno.ECONNREFUSED, 10061) or getattr(exc, "winerror", None) == 10061):
        return True
    return exc.__cause__ is not None and _connection_refused(exc.__cause__)


def _resident_models(response: httpx.Response) -> list[tuple[str, str]]:
    """An empty list is meaningful only if the entire Ollama status response is valid."""
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or not isinstance(data.get("models"), list) or data.get("error"):
        raise ValueError("Missing or invalid Ollama model list")
    rows = []
    for model in data["models"]:
        if not isinstance(model, dict):
            raise ValueError("Invalid Ollama model record")
        name = model.get("name") or model.get("model")
        expires = model.get("expires_at", "")
        if not isinstance(name, str) or not name.strip() or not isinstance(expires, str):
            raise ValueError("Invalid Ollama model name or expiration")
        rows.append((name, expires))
    return rows


def _expired(stamp: str, now: float) -> bool:
    """Is Ollama's `expires_at` in the past? (It writes 7 or 9 decimals, which Python may not read.)"""
    try:
        t = datetime.datetime.fromisoformat(re.sub(r"\.\d+", "", str(stamp)).replace("Z", "+00:00"))
        return t.year > 2000 and t.timestamp() < now - 5
    except (ValueError, OverflowError, OSError):
        return False


class LocalModelUnavailable(RuntimeError):
    """The agent could not start because the local model host was unavailable."""


class ComputePool:
    IMAGE_ROOM_S = 120    # the same before an image job while memory is short; then the job runs anyway
    MAKE_ROOM_S = 600     # longest wait for another model's current answer before declining a second load

    WAKE_S = 180          # after a start, a program that doesn't answer yet is probably still opening

    def opening(self) -> set[str]:
        """The addresses of the ComfyUI on this computer that Workforce is still opening."""
        from .discover import is_local_url
        return {h.url for h in self.hosts if h.kind == "comfyui" and is_local_url(h.url)} if "ComfyUI" in self.waking() else set()

    def waking(self) -> list[str]:
        """ComfyUI or Ollama on this computer, when Workforce opens them itself and has only just started."""
        if not self.autostart or time.time() - self.started > self.WAKE_S:
            return []
        from .discover import is_local_url
        return [name for kind, name in (("comfyui", "ComfyUI"), ("ollama", "Ollama"))
                if (self.cfg.get(kind) or {}).get("autostart", True)
                and (here := [h for h in self.hosts if h.kind == kind and is_local_url(h.url)]) and not any(h.up for h in here)]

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
        self.client_id = "workforce-" + uuid.uuid4().hex[:12]   # ComfyUI jobs Workforce submits carry this
        self.our_prompts: deque = deque(maxlen=500)              # ...and their prompt ids
        self.on_alert = None      # set by the owner: a one-line note for the feed (e.g. too many model reloads)
        self.gpu_memory_probe = windows_gpu_memory   # async () -> (dedicated, shared) GB of Ollama's runners, or None
        self._watcher: asyncio.Task | None = None
        self.started = time.time()
        self.last_busy = time.time()   # when local model or image work last ran or waited (memory.py waits for quiet)
        self.local_runs = 0            # local agent runs (OpenClaw, Hermes) on a card that isn't shared
        self.reserved_until = 0.0      # the boss (or Claude for them) reserved the GPUs for outside work: hold local jobs
        self.reserved_why = ""
        self.autostart = None          # async (kind) -> str: start a local Ollama/ComfyUI that stopped (set by the app)
        self._autostart_ts: dict[str, float] = {}
        self.work_waiting = lambda: False     # () -> open work blocked for want of pictures, in any business (the app)
        self.comfy_down_since = 0.0
        self.ram_pressure = resource_guard.RamPressure()
        self.notice_after = 0.0
        self.memory_since = 0.0
        self.resource_probe = resource_guard.sample
        self.resources = {}
        self.memory_wait = ""
        self.sample_after = 0.0
        self._sampling = asyncio.Lock()
        self.engineers: dict = {}            # the runtimes of the engineer programs going now, in every business: MemoryUse
        self.memory_commands: list = []      # MemoryUse of their big commands
        self.loading: list = []              # (until, GB, which) of models being loaded
        self.parked: dict = {}               # card jobs that wait for memory, out of the card's line: since when they wait
        self.comfy_warm = False              # ComfyUI still holds the model of the last picture
        self.read_at = float("-inf")
        self.comfy_last = time.monotonic()      # when something last used ComfyUI, or may have
        self.comfy_rest: tuple | None = None    # what ComfyUI keeps with no model loaded: (its process, GB, GB of RAM)
        self.unloaded_at = float("-inf")        # when idle models last had to go for engineers
        self.memory_waiters: dict = {}       # who waits for memory, first come first served: when they last asked
        self.short_of_room = False           # an engineer had to wait and none started since
        self.peaks = {kind: deque(maxlen=40) for kind in SIZES}
        for kind, seen in self.peaks.items():
            old = _read_reload_note().get("memory_use_" + kind)
            seen.extend(x for x in (old if isinstance(old, list) else []) if type(x) in (int, float) and 0 < x < 1000)
        self.comfy_freed = 0.0
        self.tops = deque((x for x in _read_reload_note().get("memory_engineer") or [] if type(x) in (int, float) and 0 < x < 1000),
                          maxlen=40)                 # the highest each engineer took
        self.ceiling: float | None = None    # what Windows could promise before it made its page file bigger
        self.ceiling_calm = False            # ...and whether that was seen while little was in use
        self.comfy_read = float("-inf")
        self.comfy_gb = self.comfy_least = None      # what ComfyUI holds, and the least it was seen to hold
        self.card_jobs: dict = {}            # by (who, which job): the last [(GB it took, how much of that in ComfyUI)]
        self.parked_gb: dict = {}            # what the parked card jobs need beyond what's loaded, and since when
        self.waiting_since: dict = {}        # engineers in the line for memory
        self.hold_since: float | None = None     # the card waits for engineers to get in
        self.hold_starts, self.next_hold = 0, float("-inf")
        self.next_run = 0.0
        self.card_users: list[CardUse] = []
        self.card_after = 0.0
        self.card_probe = card_use       # async () -> (shared GB, busy percent), each None when unknown
        self.listener_probe = listener           # async (port) -> process id, 0 for none, None when unknown
        self.card_gb: float | None = None   # this computer's card, from its driver: for when ComfyUI can't say

    # ------------------------------------------------------------------ reserving the GPUs for work outside Workforce
    def reserved(self) -> dict | None:
        left = self.reserved_until - time.time()
        if left <= 0:
            return None
        return {"until": self.reserved_until, "why": self.reserved_why, "left_s": int(left),
                "until_text": time.strftime("%H:%M", time.localtime(self.reserved_until))}

    def reserve(self, minutes: float, why: str = "") -> dict | None:
        """Hold all local model and image work for `minutes` (0 ends a reservation). Running jobs finish; new ones wait,
        showing why, and start again on their own when it ends. Nothing is auto-started while it lasts."""
        minutes = max(0.0, min(float(minutes or 0), 24 * 60))
        self.reserved_until = time.time() + minutes * 60 if minutes else 0.0
        self.reserved_why = ((why or "").strip() or "reserved by the boss")[:200] if minutes else ""
        self.on_change()
        return self.reserved()

    async def clear_for_reservation(self, max_wait_s: float = 900) -> None:
        """Once the running jobs end, unload Ollama's models and free ComfyUI's memory, so the card is really free."""
        end = time.monotonic() + max_wait_s
        while (self.reserved() and time.monotonic() < end
               and (self.local_runs or any(h.inflight for h in self.hosts) or any(g.llm or g.images or g.command for g in self.leases.values()))):
            await asyncio.sleep(3)
        if not self.reserved() or self.cfg.get("mock_mode"):
            return
        async with net.client(timeout=httpx.Timeout(20, connect=3)) as c:
            for h in self.hosts:
                if not h.up:
                    continue
                if h.kind == "ollama":
                    await self._unload_ollama(c, h)
                elif h.kind == "comfyui":
                    self.comfy_warm = False
                    try:
                        await c.post(f"{h.url}/free", json={"unload_models": True, "free_memory": True})
                    except httpx.HTTPError:
                        pass

    async def wait_until_up(self, kind: str, timeout: float, on_wait=None, pin: str | None = None) -> bool:
        """No `kind` machine answers. Start a local one that's installed (at most every 10 min) and wait up to `timeout`
        seconds for it. While the GPUs are reserved nothing is started (whoever reserved them may have stopped it on
        purpose): wait for the reservation to end, then the full timeout."""
        if self.cfg.get("mock_mode"):
            return False
        end = time.monotonic() + timeout
        while True:
            hs = [h for h in self.hosts if h.kind == kind and (not pin or h.name == pin or h.url == pin.rstrip("/"))]
            if any(h.up for h in hs):
                return True
            res = self.reserved()
            if res:
                end = time.monotonic() + timeout
            else:
                await self._start_again(kind)
            if time.monotonic() >= end and not res:
                return False
            if on_wait:
                on_wait(f"Waiting: the GPU is reserved ({res['why']}) until {res['until_text']}" if res
                        else f"Waiting for {'Ollama' if kind == 'ollama' else 'ComfyUI'} to come back (starting it if it's installed)")
            await asyncio.sleep(5)
            await self._shared_refresh()

    async def _start_again(self, kind: str) -> None:
        """Open a local Ollama or ComfyUI that stopped, at most every 10 minutes however many ask."""
        if not self.autostart or time.time() - self._autostart_ts.get(kind, 0) <= 600:
            return
        self._autostart_ts[kind] = time.time()
        try:
            note = await self.autostart(kind)
        except Exception as e:  # noqa: BLE001
            note = f"Starting {kind}: {type(e).__name__}: {e}"
        if note:
            self.notes = (self.notes + [note])[-20:]
            if self.on_alert:
                self.on_alert(note)

    async def revive_comfyui(self) -> None:
        """This computer's ComfyUI has been closed for a while and someone waits for the card or for pictures: open it,
        without waiting for an image job to ask."""
        from .discover import is_local_url
        here = [h for h in self.hosts if h.kind == "comfyui" and is_local_url(h.url)]
        if (self.cfg.get("mock_mode") or not here or not (self.cfg.get("comfyui") or {}).get("autostart", True)
                or any(h.up is not False for h in here)):
            self.comfy_down_since = 0.0
            return
        self.comfy_down_since = self.comfy_down_since or time.monotonic()
        wanted = (any(h.queued for h in here) or any(len(g.turns) > bool(g.command) or g.image_waiting
                                                     for g in self.leases.values()) or self.work_waiting())
        if wanted and not self.reserved() and time.monotonic() - self.comfy_down_since >= COMFY_DOWN_S:
            await self._start_again("comfyui")

    def busy(self) -> bool:
        """Any local model or image work running or waiting, on any machine, from any business."""
        if self.local_runs or any(h.inflight or h.queued for h in self.hosts):
            return True
        return any(g.turns or g.llm or g.images or g.llm_waiting or g.image_waiting or g.outside or g.switching
                   for g in self.leases.values())

    def idle_for(self) -> float:
        """Seconds since the GPUs last had local model or image work (0 while they have some)."""
        if self.busy():
            self.last_busy = time.time()
            return 0.0
        return time.time() - self.last_busy

    def status(self) -> list[dict]:
        out = []
        for h in self.hosts:
            d = h.to_dict()
            key = self.group_of(h)
            d["gpu_group"] = key
            d["gpu_lease"] = self._lease(key).view() if self.shared(key) else None
            from .discover import is_local_url
            if is_local_url(h.url):
                d["resources"] = {**self.resources, "wait": self.memory_wait or self._line_text(), "graphics_total": self.card_gb}
                for lease in self._local_llm_leases():
                    if lease.ollama_mem:
                        d["resources"]["graphics_used"] = lease.ollama_mem[0]
                        break
            d["reserved"] = self.reserved()
            out.append(d)
        return out

    # ------------------------------------------------------------------ shared graphics cards
    def _gpu_cfg(self) -> dict:
        g = self.cfg.get("gpu") or {}
        return {"share": g.get("share", "auto"), "max_image_batch": int(g.get("max_image_batch", 3)),
                "image_batch_s": float(g.get("image_batch_s", 300)), "unload_ollama": g.get("unload_ollama", True),
                "free_comfyui": g.get("free_comfyui", True), "yield_to_outside_jobs": g.get("yield_to_outside_jobs", True),
                "model_switch_after_s": float(g.get("model_switch_after_s", 120)), "watch_s": float(g.get("watch_s", 5)),
                "reload_alert_per_hour": int(g.get("reload_alert_per_hour", 10)),
                "host_check_s": min(float(g.get("host_check_s", 30)), 30), "reload_from_system_ram": g.get("reload_from_system_ram", True)}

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
        from .discover import is_local_url
        return self._lease(key) if self.shared(key) or (h.kind == "ollama" and is_local_url(h.url)) else None

    def _batch_spent(self, g: GpuLease) -> bool:
        gc = self._gpu_cfg()
        return g.batch >= gc["max_image_batch"] or (g.batch > 0 and time.monotonic() - g.batch_started > gc["image_batch_s"])

    def _held(self, g: GpuLease, key: tuple) -> list[tuple]:
        """Models of the agent runs holding the card that count for a request for `key`. One read from the agent's own
        settings counts only when it's known not to fit next to `key`: otherwise it's as if the run named no model."""
        return [k for k, n in g.long_keys.items()
                if n > 0 and (k not in g.own_keys or self._fits(g, k, key) is False
                              or (same_model(k, key) and self._fits(g, k, key)))]

    def _loaded_now(self, g: GpuLease, key: tuple) -> tuple | None:
        """The model Ollama is busy with: an agent run's model while one holds the card, else the last one let in."""
        held = self._held(g, key)
        return held[0] if held else g.loaded

    def _model_capacity(self, g: GpuLease) -> float | None:
        from .discover import is_local_url
        hosts = [h for h in self.hosts if self.group_of(h) == g.key]
        total = max((h.vram_total_gb or 0 for h in hosts), default=0)
        if not total and any(is_local_url(h.url) for h in hosts):
            total = self.card_gb
        if total and any(h.kind == "comfyui" and h.up is not False for h in hosts):
            total -= 2.5  # idle ComfyUI retains this even after /free
        return total

    def _fits(self, g: GpuLease, a: tuple, b: tuple) -> bool | None:
        """Do these two models fit on the card together, with room left for the desktop? None: can't tell, because the
        card's or a model's size isn't known. One model with two context sizes doesn't: Ollama reloads it."""
        total = self._model_capacity(g)
        sizes = {}
        for h in self.hosts:
            if self.group_of(h) == g.key:
                sizes.update(h.model_gb)
        if not total or not all(sizes.get(k[0]) for k in (a, b)):
            return None
        if a[0] == b[0]:
            return same_model(a, b)
        return sum(card_gb(sizes[k[0]], k[1]) for k in (a, b)) + 2 <= total

    def _memory_ok(self, g: GpuLease, side: str, key: tuple | None, since: float) -> bool:
        """While this computer is short of memory: the loaded model keeps working, and nothing else is loaded next to it.
        Something else may still take its place, because the loaded model leaves first (_make_room, _clear): images when
        it's their turn, another model once it has waited. So nobody waits for as long as the loaded model has work."""
        if not self.memory_wait or g not in self._local_llm_leases() or (side == "llm" and g.resident(key)):
            return True
        room = resource_guard.room(self.resources)
        if not g.ps_seen and (self.resources.get("ram_free", 99) < 1.5
                              or room is not None and room < 1.5 and time.monotonic() - since < PATIENCE_S
                              and not (side == "image" and self.comfy_warm)):     # its model is in that memory already
            return False          # nothing of ours to make room with: other programs use the memory
        if side == "image":
            return True           # the models are unloaded for it, unless the owner chose to keep both on the card
        return time.monotonic() - since >= self._gpu_cfg()["model_switch_after_s"]

    def _ask_turn(self, g: GpuLease, key: tuple | None, since: float) -> None:
        """Waited long enough: the loaded model starts nothing new until this one had its turn. Asked while waiting,
        because with steady work for the loaded model a waiting request may never see the card or its slot free."""
        if time.monotonic() - since < self._gpu_cfg()["model_switch_after_s"] or (key and same_model(g.loaded, key)):
            return
        if not (g.drain_for and g.waiting_keys[g.drain_for]):
            g.drain_for = key or UNNAMED

    def _model_ok(self, g: GpuLease, key: tuple | None, since: float) -> bool:
        # A long run can send more requests at any time. Once another model has
        # waited, drain existing holders before starting any more of those runs.
        if g.drain_for and not g.waiting_keys[g.drain_for]:
            g.drain_for = None
        if g.drain_for and not same_model(g.drain_for, key or UNNAMED):
            return False
        if key is None:
            return True
        # Short of memory: this one takes the loaded model's place, so that model's work has to be done first.
        alone = self.memory_wait and not g.resident(key) and g in self._local_llm_leases()
        overdue = time.monotonic() - since >= self._gpu_cfg()["model_switch_after_s"]
        conflict = (g.long > sum(g.long_keys.values())
                    or any(not same_model(k, key) and (alone or not self._fits(g, k, key))
                           for k, n in g.long_keys.items() if n)
                    or any(n and not same_model(k, key) for k, n in g.active_keys.items()))
        if conflict:
            if overdue and not g.drain_for:
                g.drain_for = key
            return False
        if same_model(g.loaded, key) or overdue or (self.memory_wait and g.resident(key)):
            return True
        return not any(n and same_model(k, g.loaded) for k, n in g.waiting_keys.items())

    def _admits(self, g: GpuLease | None, side: str, long: bool = False, key: tuple | None = None,
                since: float = 0.0) -> bool:
        if g is None:
            return True
        if g.switching:
            return False
        if side == "llm" and long and key is None and g.llm:
            return False
        if side == "llm" and g.outside:
            return False          # an image job Workforce didn't start is using the card
        if side == "llm" and not self._model_ok(g, key, since or time.monotonic()):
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

    def _take(self, g: GpuLease, side: str, label: str, long: bool = False, key: tuple | None = None,
              own: bool = False) -> str:
        """Record that `label` now uses the card. Returns the clearing work to do first: unload | free | ''."""
        g.holders.append(label)
        if side == "image":
            if g.last != "image" or g.batch == 0:
                g.batch, g.batch_started = 0, time.monotonic()
            g.batch += 1
            g.images += 1
            g.tickets = 0
            g.last = "image"
            g.loaded = None
            return "unload"
        if key is not None:
            (g.long_keys if long else g.active_keys)[key] += 1
            if long:
                (g.own_keys.add if own else g.own_keys.discard)(key)
            g.loaded = key
            g.last_use[key[0]] = time.monotonic()
        if same_model(g.drain_for, key or UNNAMED):
            g.drain_for = None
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

    def _give_back(self, g: GpuLease, side: str, label: str, long: bool = False, key: tuple | None = None) -> None:
        if label in g.holders:
            g.holders.remove(label)
        if side == "image":
            g.images -= 1
        else:
            g.llm -= 1
            g.long -= int(long)
            if key is not None:
                g.last_use[key[0]] = time.monotonic()
                keys = g.long_keys if long else g.active_keys
                keys[key] -= 1
                if keys[key] <= 0:
                    del keys[key]

    def _wait_text(self, g: GpuLease | None, side: str, key: tuple | None = None) -> str:
        if g is None:
            return ""
        if g.switching:
            return f"Waiting for the GPU: {g.switching[0].lower()}{g.switching[1:]}"
        if side == "llm" and g.outside:
            return f"Waiting for the GPU: {g.outside_text()}"
        cur = self._loaded_now(g, key) if key else None
        if side == "llm" and cur and not same_model(cur, key) and not g.images:
            return (f"Waiting for the GPU: {_key_text(cur)} is loaded; switching to {_key_text(key)} when its work is "
                    "done")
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
            async with net.client(timeout=httpx.Timeout(30, connect=3)) as c:
                if work == "unload" and gc["unload_ollama"]:
                    end = time.monotonic() + self.IMAGE_ROOM_S
                    for h in (h for h in same if h.kind == "ollama"):
                        while not await self._unload_ollama(c, h, on_wait) and self.memory_wait and time.monotonic() < end:
                            await asyncio.sleep(0.25)      # short of memory: the model has to be gone first
                elif work == "free" and gc["free_comfyui"]:
                    self.comfy_warm = False
                    for h in (h for h in same if h.kind == "comfyui"):
                        try:
                            await c.post(f"{h.url}/free", json={"unload_models": True, "free_memory": True})
                        except httpx.HTTPError:
                            pass
        except Exception as e:     # clearing the card is best effort; the job itself reports real failures
            errorlog.note("clearing the graphics card", e)
        finally:
            if work == "free":
                async with self._cond:
                    g.switching = ""
                    self._cond.notify_all()
                self.on_change()

    async def _unload_ollama(self, c: httpx.AsyncClient, h: Host, on_wait=None, *, only=None) -> bool:
        """Ask Ollama to let its models (or `only` these) go. False when one is still there, or that can't be told."""
        try:
            url = f"{h.url}/api/ps"
            models = [(name, expiry) for name, expiry in _resident_models(await c.get(url))
                      if only is None or name in only]
            loaded = [name for name, expiry in models if not _expired(expiry, time.time())]
            if not loaded:
                return not models
            if on_wait:
                on_wait(f"Unloading local models from the GPU for an image job ({', '.join(loaded)})")
            for m in loaded:
                await c.post(f"{h.url}/api/generate", json={"model": m, "keep_alive": 0})
            for _ in range(20):          # Ollama frees the memory a moment after it answers
                there = {name for name, _ in _resident_models(await c.get(url)) if only is None or name in only}
                if not there:
                    return True
                if not there & set(loaded):
                    return False         # the ones asked are gone; another is still answering
                await asyncio.sleep(0.5)
            return False
        except httpx.ConnectError as exc:
            return _connection_refused(exc)
        except (httpx.HTTPError, ValueError):
            return False

    async def _make_room(self, g: GpuLease, h: Host, key: tuple, on_wait=None) -> None:
        """Check residency before a local load, including the first load after startup."""
        from .discover import is_local_url
        if self.cfg.get("mock_mode") or not is_local_url(h.url):
            return
        async with net.client(timeout=httpx.Timeout(10, connect=3)) as c:
            end = time.monotonic() + self.MAKE_ROOM_S
            asked = set()
            while True:
                r = await c.get(f"{h.url}/api/ps")
                r.raise_for_status()
                models = r.json().get("models", [])
                if any((m.get("name") or m.get("model")) == key[0] for m in models):
                    return  # A step on the resident model adds no second load.
                others, busy = set(), set()
                for m in models:
                    name = m.get("name") or m.get("model")
                    old = model_key(name)
                    if not old or old[0] == key[0]:
                        continue
                    # Use actual residency where available. A loaded model may have a much
                    # longer context than its size on disk suggests.
                    total = self._model_capacity(g)
                    target = h.model_gb.get(key[0])
                    actual = (m.get("size") or 0) / 1e9
                    too_large = total and target and actual + card_gb(target, key[1]) + 2 > total
                    if too_large or self.memory_wait or not self._fits(g, old, key):
                        others.add(name)
                        if any(k[0] == old[0] for k in g.long_keys) or _expired(m.get("expires_at", ""), time.time()):
                            busy.add(name)
                if not others:
                    return
                if time.monotonic() >= end:
                    raise TimeoutError("The previous model is still using graphics memory. Please retry later.")
                for name in others - asked - busy:
                    r = await c.post(f"{h.url}/api/generate", json={"model": name, "keep_alive": 0})
                    r.raise_for_status()
                    asked.add(name)
                if on_wait:
                    on_wait("Waiting for the previous model to leave graphics memory")
                await asyncio.sleep(0.25)

    async def model_state(self, model: str) -> str:
        """What this computer's Ollama is doing with a model: 'busy' (answering), 'loaded' (can't tell), 'waiting' (not
        loaded, while another request has the card), 'unloaded', 'down', or '' when there's nothing to ask. Ollama keeps
        a model past its `expires_at` only while it's answering, and never shows that for the first answer after loading."""
        from .discover import is_local_url
        key = model_key(model)
        hosts = [h for h in self.hosts if h.kind == "ollama" and is_local_url(h.url)]
        if not key or not hosts or self.cfg.get("mock_mode"):
            return ""
        state = "down"
        async with net.client(timeout=httpx.Timeout(4, connect=2)) as c:
            for h in hosts:
                try:
                    r = await c.get(f"{h.url}/api/ps")
                    r.raise_for_status()
                    there = [m for m in r.json().get("models", []) if (m.get("name") or m.get("model")) == key[0]]
                except (httpx.HTTPError, ValueError):
                    continue
                if there:
                    return "busy" if _expired(there[0].get("expires_at", ""), time.time()) else "loaded"
                g = self._shared_lease(h)
                state = "waiting" if g and (g.llm > g.long or g.images) else "unloaded"
        return state

    async def _command_gate(self, groups, on_wait):
        """Under _cond, join behind earlier commands before counting as a model or image waiter."""
        gates = [g for g in groups if g.turns]
        if not gates:
            return
        ticket = object()
        for g in gates:
            g.turns.append(ticket)
        try:
            while any(g.turns[0] is not ticket for g in gates):
                if on_wait:
                    on_wait("Waiting for an earlier GPU command")
                try:
                    async with asyncio.timeout(5):
                        await self._cond.wait()
                except TimeoutError:
                    pass
        finally:
            for g in gates:
                g.turns.remove(ticket)
            self._cond.notify_all()

    async def _picture_ids(self, hosts):
        # Keep the caller's previous snapshot unchanged until a complete poll succeeds.
        for attempt in range(4):
            try:
                return await self._poll_pictures(hosts)
            except RuntimeError:
                if attempt == 3:
                    raise
                await asyncio.sleep(1)

    async def _poll_pictures(self, hosts):
        ids = set()
        async with net.client(timeout=4) as c:
            for h in hosts:
                if h.kind != "comfyui":
                    continue
                try:
                    r = await c.get(f"{h.url}/queue")
                    r.raise_for_status()
                    q = r.json()
                    for part in ("queue_running", "queue_pending"):
                        ids.update((h.url, item[1]) for item in q[part])
                except httpx.ConnectError:
                    if h.up:
                        raise RuntimeError("Cannot check the active ComfyUI queue.")
                except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError) as e:
                    raise RuntimeError("Cannot check the ComfyUI queue.") from e
        return ids

    @asynccontextmanager
    async def command_turn(self, who, on_wait, tell=None, owner=None, job=""):
        """One local GPU, FIFO with other turns, for a job there is room for in memory: without it the card goes to others
        and the job waits beside the line. External clients cannot be locked out.
        Only wait for their original jobs, never a continuously replenished queue."""
        from .discover import is_local_url
        local = [h for h in self.hosts if is_local_url(h.url)]
        keys = {self.group_of(h) for h in local}
        if len(keys) > 1:
            raise RuntimeError("Multiple local GPU groups: cannot choose a command GPU safely.")
        g = self._lease(next(iter(keys), "local"))
        ticket, which = object(), (who, job)
        since = time.monotonic()
        use = mem = asked = None
        async with self._cond:
            g.turns.append(ticket)
        try:
            earlier = await self._picture_ids(local)
            while not mem:
                while True:
                    fair = False
                    async with self._cond:
                        if (g.turns[0] is ticket and not (g.llm or g.images or g.switching or g.llm_waiting
                                or g.image_waiting or self.local_runs or self.reserved() or earlier
                                or any(h.inflight or h.queued for h in local) or (fair := self._engineers_turn()))):
                            g.command = who
                            g.holders.append(who)
                            break
                        if fair:
                            on_wait(FAIR_TEXT)
                        has_it = f"{g.command} has the card, " if g.command else f"{len(earlier)} earlier pictures, " if earlier else ""
                        fair or on_wait(f"Waiting for GPU turn ({has_it}{g.turns.index(ticket) - bool(g.command)} others first, "
                                f"{int(time.monotonic() - since) // 60} min so far)")
                        try:
                            async with asyncio.timeout(3):
                                await self._cond.wait()
                        except TimeoutError:
                            pass
                    if earlier:
                        earlier.intersection_update(await self._picture_ids(local))
                self.on_change()
                await self._clear(g, "unload", on_wait)
                if self.reserved():
                    raise RuntimeError("GPU reserved while preparing the command. Try again when it is free.")
                mem = await self._card_memory(time.monotonic() - since, owner, which)
                if mem:
                    self.parked.pop(ticket, None)
                    self.parked_gb.pop(ticket, None)
                else:
                    asked = asked or time.monotonic()
                    self.parked[ticket] = since
                    async with self._cond:
                        g.holders.remove(who)
                        g.command = ""
                        g.turns.remove(ticket)
                        self._cond.notify_all()
                    self.on_change()
                    await self._wait_beside(g, ticket, asked, since, on_wait, which)
                    async with self._cond:
                        g.turns.insert(1 if g.command else 0, ticket)      # its place was before those in line now
            use = CardUse(tell=tell, command=True)
            mem.used = lambda: use.all_memory(self._in_comfy())
            if port := self._comfy_port():
                use.comfy = await self.listener_probe(port) or 0
            self.card_users.append(use)
            self._ensure_watcher()
            yield use
        finally:
            if use in self.card_users:
                self.card_users.remove(use)
            if mem and mem.peak:
                self.card_jobs[which] = [*self.card_jobs.get(which, []), (mem.peak, use.in_comfy if use else 0.0)][-RECENT_JOBS:]
            self._memory_over(ticket, mem)
            self.parked.pop(ticket, None)
            self.parked_gb.pop(ticket, None)
            # No await before releasing: a second cancellation can interrupt a condition wait.
            if g.turns and g.turns[0] is ticket and g.command:
                g.holders.remove(who)
                g.command = ""
                g.last = "image"  # a script may have loaded ComfyUI models
                self.comfy_last = time.monotonic()
                self.last_busy = time.time()
            if ticket in g.turns:
                g.turns.remove(ticket)
            self.on_change()
            async with self._cond:
                self._cond.notify_all()

    def _local_llm_leases(self) -> list[GpuLease]:
        """The shared cards that OpenClaw and Hermes use: the ones under this computer's Ollama."""
        from .discover import is_local_url
        keys = {self.group_of(h) for h in self.hosts if h.kind == "ollama" and is_local_url(h.url)}
        return [self._lease(k) for k in sorted(keys)]

    @asynccontextmanager
    async def hold_gpu(self, who: str = "", on_wait=None, model: str | None = None, ctx: int | None = None,
                       named: bool = False):
        """Hold the model side of this computer's shared card for a whole local agent run (OpenClaw, Hermes), which
        talks to Ollama itself. Image jobs wait for it, and it waits for a running image job. `model` (when known)
        groups it with requests for the same model."""
        leases = self._local_llm_leases()
        while (res := self.reserved()) or (not leases and self.memory_wait):           # the GPU is reserved: a local agent run waits like any other job
            if on_wait:
                on_wait(self.memory_wait or f"Waiting: the GPU is reserved ({res['why']}) until {res['until_text']}")
            await asyncio.sleep(5)
        if not leases:
            async with self._cond:
                await self._command_gate([self._lease("local")], on_wait)
            self.local_runs += 1
            try:
                yield
            finally:
                self.local_runs -= 1
                self.last_busy = time.time()
            return
        self._ensure_watcher()
        label = who or "local agent"
        key, since = model_key(model, ctx), time.monotonic()

        async with self._cond:
            await self._command_gate(leases, on_wait)
            for g in leases:
                g.llm_waiting += 1
                g.waiting_keys[key or UNNAMED] += 1
            try:
                while (res := self.reserved()) or not all(
                        self._memory_ok(g, "llm", key, since) and
                        self._admits(g, "llm", long=True, key=key, since=since) for g in leases):
                    if on_wait and res:
                        on_wait(f"Waiting: the GPU is reserved ({res['why']}) until {res['until_text']}")
                    elif on_wait:
                        on_wait(self.memory_wait or next((t for g in leases if (t := self._wait_text(g, "llm", key))), "Waiting for the GPU"))
                    self.on_change()
                    for g in leases:
                        self._ask_turn(g, key, since)
                    try:
                        # Not wait_for: on Python 3.11 it swallows a Stop that lands just as the wait ends.
                        async with asyncio.timeout(5):
                            await self._cond.wait()
                    except asyncio.TimeoutError:
                        pass
                work = [(g, self._take(g, "llm", label, long=True, key=key, own=not named)) for g in leases]
            finally:
                for g in leases:
                    g.llm_waiting -= 1
                    g.waiting_keys[key or UNNAMED] -= 1
                    if g.waiting_keys[key or UNNAMED] <= 0:
                        del g.waiting_keys[key or UNNAMED]
        self.on_change()
        try:
            for g, w in work:
                if w:
                    await self._clear(g, w, on_wait)
                if key or self.memory_wait:       # its model isn't known: make room for whatever it loads
                    for h in self.hosts:
                        if h.kind == "ollama" and self.group_of(h) == g.key:
                            try:
                                await self._make_room(g, h, key or UNNAMED, on_wait)
                            except (httpx.HTTPError, TimeoutError, ValueError) as exc:
                                msg = "timed out waiting for graphics memory" if isinstance(exc, TimeoutError) else "unreachable"
                                raise LocalModelUnavailable(f"Ollama error: {msg}.") from exc
            yield
        finally:
            async with self._cond:
                for g in leases:
                    self._give_back(g, "llm", label, long=True, key=key)
                self._cond.notify_all()
            self.last_busy = time.time()
            self.on_change()

    # ------------------------------------------------------------------ watching the shared cards
    def _ensure_watcher(self) -> None:
        """Start looking at shared cards every few seconds (outside ComfyUI jobs, Ollama model loads)."""
        if self.cfg.get("mock_mode") or self._gpu_cfg()["watch_s"] <= 0 or (self._watcher and not self._watcher.done()):
            return
        from .discover import is_local_url
        if not (self.card_users or any(is_local_url(h.url) or self.shared(self.group_of(h)) for h in self.hosts)):
            return
        try:
            self._watcher = asyncio.get_running_loop().create_task(self._watch_forever())
        except RuntimeError:
            pass

    async def _watch_forever(self) -> None:
        while True:
            try:
                await self.watch_once()
            except Exception as e:
                errorlog.note("watching the graphics card", e)
            await asyncio.sleep(self._gpu_cfg()["watch_s"])

    def note_our_prompt(self, prompt_id: str) -> None:
        self.our_prompts.append(prompt_id)

    def _outside_jobs(self, queue: dict) -> tuple[int, int]:
        """Running and waiting prompts in ComfyUI's queue that Workforce didn't submit."""
        ours = set(self.our_prompts)

        def outside(item) -> bool:
            if not isinstance(item, list) or len(item) < 2:
                return False
            extra = item[3] if len(item) > 3 and isinstance(item[3], dict) else {}
            return item[1] not in ours and extra.get("client_id") != self.client_id
        return (sum(1 for i in queue.get("queue_running") or [] if outside(i)),
                sum(1 for i in queue.get("queue_pending") or [] if outside(i)))

    async def watch_once(self) -> None:
        """One look at every shared card: image jobs in ComfyUI that Workforce didn't start (they hold the card until
        ComfyUI's queue is empty; never touched), and which models Ollama loads (too many reloads go to the feed)."""
        gc = self._gpu_cfg()
        keys = sorted({self.group_of(h) for h in self.hosts if self._shared_lease(h) is not None})
        async with net.client(timeout=httpx.Timeout(4, connect=2)) as c:
            for key in keys:
                g = self._lease(key)
                same = [h for h in self.hosts if self.group_of(h) == key]
                if gc["yield_to_outside_jobs"]:
                    running = waiting = 0
                    for h in (h for h in same if h.kind == "comfyui"):
                        try:
                            r = await c.get(f"{h.url}/queue")
                            if r.status_code == 200:
                                a, b = self._outside_jobs(r.json())
                                running, waiting = running + a, waiting + b
                        except (httpx.HTTPError, ValueError):
                            pass
                    await self._set_outside(g, (running, waiting) if running + waiting else None)
                    if g.outside and not g.command and g.llm == 0 and not g.outside_cleared:
                        g.outside_cleared = True
                        g.loaded = None
                        if gc["unload_ollama"]:
                            for h in (h for h in same if h.kind == "ollama"):
                                await self._unload_ollama(c, h)
                ollamas = [h for h in same if h.kind == "ollama"]
                for h in ollamas:
                    await self._count_loads(c, g, h)
                await self._check_host_memory(c, g, same)
            if any(u.command for u in self.card_users):
                await self._watch_comfy_memory()
            await self._guard(c)
        self._reload_alert()
        await self.watch_card()

    def _comfy_port(self) -> int | None:
        """The port of this computer's ComfyUI, for watching it (None in the demo, or without one)."""
        from .discover import is_local_url
        if self.cfg.get("mock_mode"):
            return None
        return next((urlparse(h.url).port or 8188 for h in self.hosts if h.kind == "comfyui" and is_local_url(h.url)), None)

    async def watch_card(self) -> None:
        """Look at the turns on the card: a job too big for it, and one that ComfyUI's crash left holding the card."""
        if not self.card_users or time.monotonic() < self.card_after:
            return
        self.card_after = time.monotonic() + CARD_LOOK_S
        shared, busy = await self.card_probe() if self._gpu_cfg()["host_check_s"] > 0 else (None, None)
        port = self._comfy_port()
        pid = await self.listener_probe(port) if port and any(u.command for u in self.card_users) else None
        empty = pid == 0
        if pid and any(u.comfy_gone or u.comfy not in (0, pid) for u in self.card_users):
            from .discover import is_local_url
            try:
                empty = not await self._poll_pictures([h for h in self.hosts if is_local_url(h.url)])
            except RuntimeError:
                pass
        now = time.monotonic()
        for u in list(self.card_users):
            resting = u.resting(now)
            if shared is None or shared <= SPILL_GB:
                u.spill_since = 0.0
            else:
                u.spill_since = u.spill_since or now
                if not u.spill_told and now - u.spill_since >= SPILL_S and u.tell:
                    u.spill_told = True
                    u.tell(SPILL_NOTE.format(gb=shared), False)
            if not u.command or pid is None:
                continue
            if not u.comfy_gone and u.comfy and pid != u.comfy:
                u.comfy_gone = True
                if u.tell:
                    u.tell(COMFY_NOTE, True)
            u.comfy = u.comfy or pid
            if not (u.comfy_gone and busy is not None and busy < IDLE_PCT and empty and resting):
                u.idle_since = 0.0
                continue
            u.idle_since = u.idle_since or now
            if now - u.idle_since >= IDLE_S:
                u.why = COMFY_OVER
                u.over.set()

    async def _guard(self, c):
        from .discover import is_local_url
        local = [h for h in self.hosts if is_local_url(h.url)]
        if not local or self.cfg.get("mock_mode") or self._gpu_cfg()["host_check_s"] <= 0:
            return
        await self.sample_memory()
        leases = self._local_llm_leases()
        problem = self.ram_pressure.reason(any(g.spill or g.host_backed for g in leases))
        if problem and not self.memory_wait:
            self.memory_wait = problem + " Loaded models can keep working. New models and images will wait."
            self.memory_since = time.time()
            self.on_change()
        elif not problem and self.memory_wait:
            self.memory_wait = ""
            async with self._cond:
                self._cond.notify_all()
            self.on_change()
        # Only what Windows can promise is short: that's usual with many engineers, so no unloading for its own sake.
        urgent = problem and (not self.ram_pressure.short or (self.resources.get("ram_free") or 0) < 1.5)
        if urgent or problem and any(g.llm_waiting or g.image_waiting and not self.comfy_warm for g in leases):
            await self._free_idle_comfyui(local)
        if not urgent:
            await self._unload_for_engineers(c, local)
        now = time.time()
        if (self.memory_wait and now - self.memory_since >= MEMORY_NOTE_AFTER_S and now >= self.notice_after
                and not _alerted_recently(now, MEMORY_NOTE_EVERY_S)):
            self.notice_after = now + MEMORY_NOTE_EVERY_S
            _remember_alerted(now)
            self._alert(self.memory_wait + " It goes on by itself; closing big programs makes it quicker.")
        if not urgent or not self._gpu_cfg()["reload_from_system_ram"]:
            return
        for h in local:
            if idle := self._idle_models(h, 60):
                await self._release_models(c, h, idle)

    def _idle_models(self, h: Host, idle_s: float) -> set[str]:
        """The models this Ollama keeps loaded that nobody used for idle_s or waits for."""
        g, now = self._lease(self.group_of(h)), time.monotonic()
        if h.kind != "ollama" or h.inflight or g.llm or g.images or g.command or g.switching or g.outside or self.local_runs:
            return set()
        return {name for name in g.ps_seen if now - g.last_use.get(name, now) >= idle_s
                and not any(k[0] == name for k in g.waiting_keys)}

    async def _release_models(self, c, h: Host, idle: set[str]) -> None:
        g = self._lease(self.group_of(h))
        # Reserve the card across the HTTP calls. A newly queued step must not race an unload.
        g.switching = "Releasing unused models"
        try:
            await self._unload_ollama(c, h, only=idle)
            await self._count_loads(c, g, h)
            if not g.resident(g.loaded):
                g.loaded = None
        finally:
            async with self._cond:
                g.switching = ""
                self._cond.notify_all()
            self.on_change()

    async def sample_memory(self) -> None:
        """Read the computer's free memory, at most every 30 s: RamPressure counts readings, not calls."""
        async with self._sampling:       # who asks during the first reading waits for it, instead of starting blind
            if time.monotonic() < self.sample_after:
                return
            try:
                self.resources = self._without_growth(await asyncio.to_thread(self.resource_probe))
            except Exception as e:  # noqa: BLE001
                errorlog.note("reading the computer's memory", e)
                self.resources = {}
            self.sample_after = time.monotonic() + 30
            self._look_at_work()
            self.read_at = time.monotonic()
            self.ram_pressure.observe(self.resources)
            self.on_change()
            low, now = resource_guard.low_disk(self.resources), time.time()      # also without a graphics card or local models
            if (low and self.on_alert and not self.cfg.get("mock_mode")
                    and not _alerted_recently(now, DISK_NOTE_EVERY_S, "disk_ts")):
                _remember_alerted(now, "disk_ts")
                self._alert(low)

    # ------------------------------------------------------------------ work and the computer's memory
    # What's let in has to fit in the room there is now (resource_guard.spare: the owner's own programs keep theirs), on top
    # of what earlier work was let in for but hasn't taken yet. Nothing that runs is ever ended for room.
    def _without_growth(self, stats: dict) -> dict:
        """What Windows adds to its page file is no room: new work would fill it, and Windows would add more. So its limit
        counts as it is, up and down, but never above the one from when this computer was calm. That one is kept over a
        restart of Workforce, and taken anew when the computer has restarted."""
        total, free, boot = stats.get("commit_total"), stats.get("commit_free"), stats.get("boot")
        if total is None or free is None:
            return stats
        before = (self.ceiling, self.ceiling_calm)
        if self.ceiling is None and boot:
            kept = _read_reload_note().get("commit_ceiling")
            if (isinstance(kept, list) and len(kept) == 3 and all(type(x) in (int, float) for x in kept[:2])
                    and abs(kept[0] - boot) < 600):
                self.ceiling, self.ceiling_calm = before = kept[1], bool(kept[2])
        if not self.ceiling_calm:           # it may have grown already: the smallest, until there was a calm moment
            self.ceiling = min(total, self.ceiling or total)
            self.ceiling_calm = free >= CALM * total
        if boot and before != (self.ceiling, self.ceiling_calm) and not self.cfg.get("mock_mode"):
            _remember_alerted([boot, self.ceiling, self.ceiling_calm], "commit_ceiling")
        counts = min(total, self.ceiling)
        return {**stats, "commit_total": counts, "commit_free": free - (total - counts)}

    async def _read_again(self) -> None:
        """A reading of a few seconds ago at most: something has just ended or been unloaded. RamPressure keeps its own pace."""
        await self.sample_memory()
        async with self._sampling:
            if time.monotonic() - self.read_at < MEMORY_LOOK_S:
                return
            try:
                self.resources = self._without_growth(await asyncio.to_thread(self.resource_probe))
            except Exception as e:  # noqa: BLE001
                errorlog.note("reading the computer's memory", e)
                return
            self._look_at_work()
            self.read_at = time.monotonic()

    def _learn(self, u: MemoryUse) -> None:
        if u.kind and u.peak:
            self.peaks[u.kind].append(round(u.peak if u.kind == "gpu" else u.total / u.looks, 2))
            if not self.cfg.get("mock_mode"):
                _remember_alerted(list(self.peaks[u.kind]), "memory_use_" + u.kind)      # a restart doesn't forget it
            if u.kind == "engineer":
                self.tops.append(round(u.peak, 2))
                if not self.cfg.get("mock_mode"):
                    _remember_alerted(list(self.tops), "memory_engineer")

    def _burst(self, more: int = 0) -> float:
        """Room for what engineers' own commands take now and then, on top of their average."""
        top = SIZES["engineer"][2]
        extra = (sum(min(x, top) for x in self.tops) / len(self.tops) - self._size("engineer") if len(self.tops) >= LEARN_RUNS
                 else BURST_GB)
        return max(0.0, extra) * (len(self.engineers) + more) ** 0.5

    def _size(self, kind: str) -> float:
        """What such work takes on average: many run side by side. One odd run hardly moves it."""
        first, least, top = SIZES[kind]
        seen = self.peaks[kind]
        gb = max(least, sum(min(x, top) for x in seen) / len(seen)) if len(seen) >= LEARN_RUNS else first
        all_of_it = resource_guard.most(self.resources)
        return min(gb, 0.25 * all_of_it) if all_of_it else gb       # a guess never keeps a small computer from working

    def _look_at_work(self) -> None:
        """With each reading, what every program has taken by then: the two have to belong together."""
        for u in self.memory_commands:
            u.look()
        for rt, u in self.engineers.items():
            u.look(sum(c.seen for c in self.memory_commands if c.owner is rt))

    def _coming(self, engineers: bool) -> float:
        """GB that work already let in may still take. A new engineer also leaves room for the commands of those already
        working, all together, and at least for those that only just started. A command is what that room is for."""
        now = time.monotonic()
        burst = self._burst(1 if engineers else 0)
        self.loading = [x for x in self.loading if x[0] > now]
        gb = sum(x[1] for x in self.loading) + sum(max(0.0, u.gb - u.seen) for u in self.memory_commands if now - u.started < GROW_S)
        if engineers:
            those = self.engineers.values()
            gb += max(0.0, sum(u.gb - min(u.seen, 3 * u.gb) for u in those),
                      sum(max(0.0, max(u.gb, NEW_GB) - u.seen) for u in those if now - u.started < GROW_S))
            if self.parked and self.hold_since is None:
                need, asked = self.parked_gb.get(min(self.parked, key=self.parked.get), (0.0, now))
                room, waited = resource_guard.room(self.resources), now - asked - CLAIM_AFTER_S
                could = room is None or room + sum(u.seen for u in those) >= min(need, ALONE_GB)     # once all engineers are done
                if could and waited >= 0 and waited % (CLAIM_S + FAIR_EVERY_S) < CLAIM_S:
                    gb += need
        return gb + burst

    def _first_in_line(self, who) -> bool:
        now = time.monotonic()
        return next((x for x, asked in self.memory_waiters.items() if x is who or now - asked < LINE_S), who) is who

    def _line_text(self) -> str:
        n = len(self.parked) + sum(time.monotonic() - asked < LINE_S for asked in self.memory_waiters.values())
        return f"{n} waiting until there is enough free memory" if n else ""

    def _engineers_turn(self) -> bool:
        """Whether the next job on the card, which could start now, waits a moment for engineers who waited longer."""
        now = time.monotonic()
        waits = [now - self.waiting_since.get(x, now) for x, asked in self.memory_waiters.items()
                 if x in self.waiting_since and now - asked < LINE_S]
        if self.hold_since is None:
            if not waits or max(waits) < FAIR_S or now < self.next_hold:
                return False
            self.hold_since, self.hold_starts = now, 0
        if waits and self.hold_starts < FAIR_STARTS and now - self.hold_since < FAIR_HOLD_S:
            return True
        self.hold_since, self.next_hold = None, now + FAIR_EVERY_S
        return False

    async def _watch_comfy_memory(self) -> None:
        """What ComfyUI holds: a job on the card often works there, where its own figure doesn't show it."""
        from .discover import is_local_url
        host = next((h for h in self.hosts if h.kind == "comfyui" and h.up is not False and is_local_url(h.url)), None)
        if time.monotonic() - self.comfy_read < MEMORY_LOOK_S:       # several jobs wait: one reading serves them all
            return
        self.comfy_read = time.monotonic()
        if not host or self.cfg.get("mock_mode"):
            return
        try:
            async with net.client(timeout=httpx.Timeout(4, connect=2)) as c:
                loaded = sum(d["torch_vram_total"] for d in (await c.get(f"{host.url}/system_stats")).json()["devices"]) / 1e9
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            return
        pid = await self.listener_probe(self._comfy_port()) if self._comfy_port() else None
        own = resource_guard.process_gb(pid) if pid else None
        self.comfy_gb = loaded + (own[0] if own else 0.0)
        self.comfy_least = min(self.comfy_gb, self.comfy_gb if self.comfy_least is None else self.comfy_least)

    def _in_comfy(self) -> float:
        return self.comfy_gb - self.comfy_least if self.comfy_gb is not None else 0.0

    def _card_need(self, which, waited: float = 0.0) -> tuple[float, float, bool]:
        """(GB this job takes, how much of that ComfyUI holds already, whether that's known from earlier runs). After a long
        wait the smallest of its last runs counts, and for a job without a name the usual size if that's less."""
        usual, ran = self._size("gpu"), self.card_jobs.get(which)
        if not ran:
            return usual, 0.0, False
        gb, comfy = min(ran) if waited >= PATIENCE_S else ran[-1]
        if not which[1] and waited >= PATIENCE_S and usual < gb:
            gb = usual
        return gb, min(gb, comfy, self._in_comfy()), True

    def _may_start_command(self, ticket, gb: float, sure: bool, waited: float) -> bool:
        """When no other big command runs, one that waited long may go closer to the limit: staff who wait for each other
        would never free the memory."""
        room, spare = resource_guard.room(self.resources), resource_guard.spare(self.resources)
        alone = not self.memory_commands and waited >= PATIENCE_S
        if room is None:
            return not self.ram_pressure.short or alone
        if alone and room >= (gb + 0.5 if sure else ALONE_GB):
            return True
        return (not sure or self._first_in_line(ticket)) and spare - self._coming(False) >= gb

    def _card_room(self, waited: float, which) -> bool:
        """A job that waited long may go with less room for engineers' bursts when no other big command runs."""
        gb, held, known = self._card_need(which, waited)
        room = resource_guard.room(self.resources)
        if not known or room is None:
            return self._may_start_command(None, gb - held, False, waited)
        need = gb - held
        if not self.memory_commands and waited >= PATIENCE_S:
            # Too big even with every engineer done: waiting longer only keeps the card idle. It goes now and then.
            never = room + sum(u.seen for u in self.engineers.values()) < need
            if (never or waited >= ANYWAY_S) and room >= min(need, ALONE_GB):
                return True
            return room >= need + (self._burst() / 2 if which[1] else 0)
        return resource_guard.spare(self.resources, 0.0) - self._coming(False) >= gb - held      # no cushion for a wrong guess

    async def _card_memory(self, waited: float, owner, which) -> MemoryUse | None:
        """Room for a job that has just got the card, or None at once. What ComfyUI has loaded counts as room: it's asked
        to let go of it."""
        for last in (False, True):
            await self._watch_comfy_memory()
            await self._read_again()
            if self._card_room(waited, which):
                gb, held, _ = self._card_need(which, waited)
                mem = MemoryUse(gb, owner=owner, kind="gpu", seen=held)
                self.memory_commands.append(mem)
                return mem
            again = self.comfy_freed and time.monotonic() - self.comfy_freed < PATIENCE_S       # no loading over and over
            if last or again or not await self._free_comfyui():
                return None
            await asyncio.sleep(MEMORY_LOOK_S)

    async def _wait_beside(self, g: GpuLease, ticket, asked: float, since: float, on_wait, which) -> None:
        """A card job without room waits here, where it's in nobody's way, until it's worth asking for the card again."""
        tried = time.monotonic()
        while True:
            now = time.monotonic()
            await self._watch_comfy_memory()
            gb, held, _ = self._card_need(which, now - since)
            self.parked_gb[ticket] = gb - held, asked
            if now - asked >= GIVE_UP_S:
                raise RuntimeError(self._no_room(now - asked, gb - held))
            on_wait(RUN_WAIT_TEXT)
            await asyncio.sleep(MEMORY_LOOK_S)
            await self._read_again()
            if min(self.parked, key=self.parked.get) is not ticket:       # the one that waits longest goes first
                continue
            now = time.monotonic()
            idle = not (g.turns or g.llm or g.images or g.outside or g.llm_waiting or g.image_waiting)
            if self._card_room(now - since, which) or now - tried >= (CARD_TRY_S if idle else PATIENCE_S):
                return

    @staticmethod
    def _no_room(waited: float, gb: float) -> str:
        return (f"Not started: in {waited / 60:.0f} minutes there was never {gb:.0f} GB of memory free. "
                "Nothing is broken. Make the job smaller, or do other work first and try again later.")

    async def _memory_turn(self, ticket, on_wait, gb: float, owner=None) -> MemoryUse:
        """Wait until there is room for a program that needs gb, and count it from then on. It stops others from passing it
        for PATIENCE_S, then goes to the end of the line. The caller ends it with _memory_over, however it goes."""
        since = time.monotonic()
        turn_over = since + PATIENCE_S
        while True:
            await self.sample_memory()
            most = resource_guard.most(self.resources)
            if most and gb > most - resource_guard.KEEP_RAM_GB:
                raise RuntimeError(f"Not started: {gb:g} GB of memory is more than this computer can ever free (about "
                                   f"{max(0.0, most - resource_guard.KEEP_RAM_GB):.0f} GB). Waiting won't help: make the job smaller, or split it.")
            waited = time.monotonic() - since
            if self._may_start_command(ticket, gb, True, waited):
                self.memory_waiters.pop(ticket, None)
                mem = MemoryUse(gb, owner=owner)
                self.memory_commands.append(mem)
                return mem
            if waited >= GIVE_UP_S:
                raise RuntimeError(self._no_room(waited, gb))
            self.memory_waiters[ticket] = time.monotonic()
            on_wait(RUN_WAIT_TEXT)
            if time.monotonic() >= turn_over:      # nobody waits for ever behind one that doesn't fit: smaller work goes now
                self.memory_waiters.pop(ticket, None)
                turn_over = time.monotonic() + PATIENCE_S
            await asyncio.sleep(MEMORY_LOOK_S)

    def _memory_over(self, ticket, mem: MemoryUse | None) -> None:
        self.memory_waiters.pop(ticket, None)
        if mem in self.memory_commands:
            self.memory_commands.remove(mem)
            self._learn(mem)

    @asynccontextmanager
    async def memory_turn(self, gb: float, on_wait, owner=None):
        """Room in memory for one big command that doesn't need the graphics card."""
        ticket, mem = object(), None
        try:
            mem = await self._memory_turn(ticket, on_wait, gb, owner=owner)
            yield mem
        finally:
            self._memory_over(ticket, mem)

    async def _free_comfyui(self) -> bool:
        """Ask this computer's ComfyUI to let its models go. It does that between two pictures, never during one. False
        when there was nobody to ask."""
        from .discover import is_local_url
        if self.cfg.get("mock_mode") or not self._gpu_cfg()["free_comfyui"]:
            return False
        asked = False
        for h in self.hosts:
            if h.kind == "comfyui" and h.up is not False and is_local_url(h.url):
                self.comfy_freed, self.comfy_warm = time.monotonic(), False
                self.loading = [x for x in self.loading if x[2] != "comfyui"]
                try:
                    async with net.client(timeout=httpx.Timeout(20, connect=3)) as c:
                        asked = (await c.post(f"{h.url}/free", json={"unload_models": True, "free_memory": True})).is_success or asked
                except httpx.HTTPError:
                    pass
        return asked

    async def _free_idle_comfyui(self, local) -> None:
        """Short of memory: an idle ComfyUI keeps its last model, which can be more than all engineers together."""
        if (any(h.inflight for h in local if h.kind == "comfyui")
                or any(g.images or g.command or g.outside or g.switching for g in self.leases.values())
                or time.time() - self.last_busy < 60 or self.comfy_freed and time.monotonic() - self.comfy_freed < PATIENCE_S):
            return
        await self._free_comfyui()

    async def _comfy_holds(self, c, local) -> tuple[float, float] | None:
        """(GB reserved, GB of RAM) that an idle ComfyUI would give back. It keeps some after unloading too, often gigabytes:
        how much is known once it has been asked. None when it's in use, was just used, or has nothing to give."""
        here, now = [h for h in local if h.kind == "comfyui" and h.up is not False], time.monotonic()
        if (not here or not self._gpu_cfg()["free_comfyui"] or any(h.inflight or h.queued and not self.hold_since for h in here)
                or now - self.comfy_last < (0 if self.hold_since else IDLE_UNLOAD_S)
                or any(g.turns and not self.hold_since or g.images or g.image_waiting or g.command or g.outside or g.switching for g in self.leases.values())):
            return None
        loaded = None
        try:
            if await self._poll_pictures(here):
                return None
            devices = (await c.get(f"{here[0].url}/system_stats")).json()["devices"]
            loaded = sum(d["torch_vram_total"] for d in devices) / 1e9        # Windows reserves memory for the card's too
        except (RuntimeError, httpx.HTTPError):
            return None          # it doesn't answer: it may be working
        except (ValueError, KeyError, TypeError):
            pass
        port = self._comfy_port()
        pid = await self.listener_probe(port) if port else None
        own = resource_guard.process_gb(pid) if pid else None
        if loaded is None and own is None:       # no telling: a picture's model, unless it was unloaded and not used since
            return (IMAGE_GB, 0.0) if self.comfy_warm or not self.comfy_freed else None
        reserved, ram = (own[0] if own else 0.0) + (loaded or 0.0), own[1] if own else 0.0
        rest = self.comfy_rest if self.comfy_rest and self.comfy_rest[0] == pid else None
        if self.comfy_freed and not self.comfy_warm and now - self.comfy_freed >= CARD_LOOK_S and (not rest or reserved < rest[1]):
            rest = self.comfy_rest = (pid, reserved, ram)
        _, reserved_then, ram_then = rest or (pid, 1.0 if own else 0.0, 0.5)
        return max(0.0, reserved - reserved_then), max(0.0, ram - ram_then)

    async def _unload_for_engineers(self, c, local) -> None:
        """Engineers wait for room: ask for what idle models hold, when that's what keeps the next one from starting."""
        now, spare = time.monotonic(), resource_guard.spare(self.resources, 0.0)
        if (spare is None or not self.short_of_room or now - self.unloaded_at < UNLOAD_EVERY_S
                or not any(now - asked < LINE_S for asked in self.memory_waiters.values())):
            return
        need = self._coming(True) + self._size("engineer") + RESUME_GB - spare
        if need <= 0:
            return

        def helps(reserved: float, ram: float) -> float:
            then = {k: v + {"ram_free": ram, "commit_free": reserved}.get(k, 0) for k, v in self.resources.items()
                    if k in ("ram_free", "commit_free", "commit_total") and v is not None}
            return resource_guard.spare(then, 0.0) - spare
        found = []
        if held := await self._comfy_holds(c, local):
            found.append((*held, None, set()))
        for h in local if self._gpu_cfg()["reload_from_system_ram"] else []:
            if idle := self._idle_models(h, IDLE_UNLOAD_S):
                found.append((sum(h.model_gb.get(name) or 0 for name in idle), 0.0, h, idle))      # on the card: reserved only
        reserved = ram = 0.0
        chosen = []
        for one in sorted(found, key=lambda x: -helps(x[0], x[1])):
            if helps(reserved + one[0], ram + one[1]) - helps(reserved, ram) < WORTH_GB:
                continue
            reserved, ram = reserved + one[0], ram + one[1]
            chosen.append(one)
            if helps(reserved, ram) >= need:
                break
        else:
            return           # nobody could start: leave it loaded
        self.unloaded_at = now
        for _, _, h, idle in chosen:
            if h is None:
                await self._free_comfyui()
            elif idle := idle & self._idle_models(h, IDLE_UNLOAD_S):
                await self._release_models(c, h, idle)

    def may_start_run(self, rt) -> bool:
        """Whether this engineer's program may start now, first come first served. False while there is no room for it; when
        memory isn't ample, or others waited, one starts every RUN_GAP_S. When none is going, one starts anyway: nothing
        of Workforce's would ever free the memory. A paused one isn't going, and neither is a single one that waits for
        the card or a picture. The caller ends it with run_over, however it goes."""
        if rt in self.engineers:
            return True
        here = [r for r in self.engineers if not (r.paused or r.held)]
        going = len(here) > 1 or any(not r.queued for r in here)
        now, room, spare = time.monotonic(), resource_guard.room(self.resources), resource_guard.spare(self.resources, 0.0)
        gb = self._size("engineer")
        short = spare - self._coming(True) < gb + (RESUME_GB if self.short_of_room else 0) if spare is not None else self.ram_pressure.short
        spaced = bool(self.memory_waiters) or room is not None and room < AMPLE_GB
        if going and (short or not self._first_in_line(rt) or spaced and now < self.next_run):
            self.short_of_room = self.short_of_room or short
            self.memory_waiters[rt] = now
            self.waiting_since.setdefault(rt, now)
            return False
        self.short_of_room = False
        self.hold_starts += 1
        self.waiting_since.pop(rt, None)
        self.next_run = now + RUN_GAP_S
        self.memory_waiters.pop(rt, None)
        self.engineers[rt] = MemoryUse(gb, used=getattr(rt, "memory_used", None), kind="engineer")
        return True

    def run_over(self, rt) -> None:
        self.memory_waiters.pop(rt, None)
        self.waiting_since.pop(rt, None)
        over = self.engineers.pop(rt, None)
        if over:
            self._learn(over)

    async def _check_host_memory(self, c: httpx.AsyncClient, g: GpuLease, same: list[Host]) -> None:
        """Windows can report shared memory even when Ollama reports a full GPU load."""
        from .discover import is_local_url
        interval = self._gpu_cfg()["host_check_s"]
        if not g.ps_seen:
            g.host_checked = 0
            g.host_backed = False
            g.ollama_mem = None
            return
        now = time.time()
        if interval <= 0 or now - g.host_checked < interval or not any(
                h.kind == "ollama" and is_local_url(h.url) for h in same):
            return
        g.host_checked = now
        try:
            g.ollama_mem = await self.gpu_memory_probe()
        except Exception as e:
            errorlog.note("reading graphics memory", e)
            g.ollama_mem = None
        mem = g.ollama_mem
        g.host_backed = bool(mem and (mem[1] > mem[0] or len(g.ps_seen) > 1 and mem[1] >= 1.5))
        self.on_change()

    def _alert(self, text: str) -> None:
        if self.on_alert:
            self.on_alert(text)

    async def _set_outside(self, g: GpuLease, outside: tuple | None) -> None:
        if outside == g.outside:
            return
        async with self._cond:
            was, g.outside = g.outside, outside
            self.comfy_warm, self.comfy_last = True, time.monotonic()
            if was and not outside:          # their queue is empty: model work may go again
                g.outside_cleared = False
                g.last = "image"             # ComfyUI has their model in memory: free it before models load
            self._cond.notify_all()
        self.on_change()

    async def _count_loads(self, c: httpx.AsyncClient, g: GpuLease, h: Host) -> None:
        try:
            r = await c.get(f"{h.url}/api/ps")
            if r.status_code != 200:
                return
            models = r.json().get("models", [])
            # One model mostly off the card, or several that don't all fit on it. Two that do fit are fine.
            off = [((m.get("size") or 0) - m["size_vram"], m["size_vram"]) for m in models if m.get("size_vram") is not None]
            g.spill = any(out > on for out, on in off) or len(models) > 1 and sum(out for out, _ in off) >= 512_000_000
            now = {m.get("name") or m.get("model") for m in models} - {None}
            expires = {m.get("name") or m.get("model"): str(m.get("expires_at") or "") for m in models}
        except (httpx.HTTPError, ValueError):
            return
        if now != g.ps_seen:
            g.host_checked = 0
            g.last_use = {name: g.last_use.get(name, time.monotonic()) for name in now}
        for name in now & g.expires.keys():
            if expires[name] != g.expires[name]:         # someone used it, perhaps outside Workforce
                g.last_use[name] = time.monotonic()
        g.expires = expires
        for m in sorted(now - g.ps_seen):
            g.loads.append((time.time(), m))
        g.ps_seen = now

    def _reload_alert(self) -> None:
        limit = self._gpu_cfg()["reload_alert_per_hour"]
        for g in self.leases.values():
            recent = g.reloads()
            if limit and len(recent) > limit and time.time() - g.reload_alerted > 3600:
                g.reload_alerted = time.time()
                top = [m for m, _ in Counter(recent).most_common(2)]
                text = f"Local models are slow right now: Ollama loaded {' and '.join(top)} {len(recent)} times in the last hour. "
                text += ("Staff use more than one local model, and they take turns on the graphics card. Giving those staff the "
                         "same model on their profiles stops it." if len(top) > 1 else
                         "It's the same model each time: it was asked for with other settings, or taken off the card to make "
                         "room. Nothing is broken, and there's nothing you need to do.")
                if self.on_alert:
                    self.on_alert(text)

    # ------------------------------------------------------------------ health
    async def _shared_refresh(self) -> None:
        """For waiters: one health check at a time, and none if one finished in the last 4 s."""
        if self._refreshing.locked():
            async with self._refreshing:          # someone is checking: use their result
                return
        if time.monotonic() - getattr(self, "_refreshed_at", 0.0) < 4:
            return
        await self.refresh()
        self._refreshed_at = time.monotonic()

    async def refresh(self) -> None:
        async with self._refreshing:    # one check at a time, so a found machine is moved (and reported) once
            await self._refresh()

    async def _refresh(self) -> None:
        async with net.client(timeout=httpx.Timeout(4, connect=2)) as c:
            await asyncio.gather(*(self._check(c, h) for h in self.hosts), return_exceptions=True)
            # Not where the config says? Look on the other usual local ports (ComfyUI Desktop uses 8000).
            await asyncio.gather(*(self._relocate(c, h) for h in self.hosts if h.up is False), return_exceptions=True)
        for h in self.hosts:
            self._note_state(h)
        if not self.cfg.get("mock_mode"):
            await self._ask_card()
            from .discover import adapt
            for note in adapt(self.cfg, self.hosts):
                self.notes = (self.notes + [note])[-20:]
        self.on_change()

    async def _ask_card(self) -> None:
        """ComfyUI says how much memory the card has. When it hasn't (it's closed), ask this computer's driver, once."""
        here = [h for g in self._local_llm_leases() for h in self.hosts if self.group_of(h) == g.key]
        if self.card_gb is not None or not here or any(h.vram_total_gb for h in here):
            return
        from .local_models import card_memory
        gb = (await asyncio.to_thread(card_memory) or 0) / 1e9
        self.card_gb = round(gb, 1) if gb >= 4 else 0.0      # less: built-in graphics, which also use the system's memory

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
                h.unets, h.model_gb = probe.unets, probe.model_gb
                h.vram_total_gb = probe.vram_total_gb or h.vram_total_gb
                self.notes = (self.notes + [f"{h.kind}: found it running at {url} (configured {old})"])[-20:]
                return

    async def _check(self, c: httpx.AsyncClient, h: Host) -> None:
        h.last_check = time.time()
        try:
            if h.kind == "ollama":
                r = await c.get(f"{h.url}/api/tags")
                r.raise_for_status()
                found = r.json().get("models", [])
                h.models = sorted(m.get("name", "") for m in found)
                h.model_gb = {m.get("name", ""): round((m.get("size") or 0) / 1e9, 2) for m in found}
            else:
                r = await c.get(f"{h.url}/system_stats")
                r.raise_for_status()
                devs = r.json().get("devices", [])
                if devs:
                    h.gpu = devs[0].get("name", "")
                    free = devs[0].get("vram_free")
                    h.vram_free_gb = round(free / 1e9, 1) if free else None
                    total = devs[0].get("vram_total")
                    h.vram_total_gb = round(total / 1e9, 1) if total else h.vram_total_gb     # the last known one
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
            h.up, h.error, h.slow = True, "", False
        except httpx.TimeoutException as e:
            # A busy computer answers late, and a model or a picture in the making is no reason to call it offline.
            if not (h.up and not h.slow):
                h.up, h.error = False, f"{type(e).__name__}: no answer in time"
            h.slow = True
        except httpx.HTTPStatusError as e:
            h.up = False
            h.error = (comfyui_restart_msg(h, e.response.status_code) if h.kind == "comfyui" and e.response.status_code >= 500
                       else f"{type(e).__name__}: {e}")[:300]
        except (httpx.HTTPError, ValueError) as e:
            h.up, h.error = False, f"{type(e).__name__}: {e}"[:200]

    async def run_forever(self, every_s: float = 20.0) -> None:
        await asyncio.to_thread(net.certificates)      # the first read takes a while too: not while everyone waits
        while True:
            self._ensure_watcher()
            try:
                await self.sample_memory()       # also with no local model or picture program to watch
                await self.refresh()
                await self.revive_comfyui()
            except Exception as e:
                errorlog.note("checking the computers", e)
            await asyncio.sleep(every_s)

    def _note_state(self, h: Host) -> None:
        """A line in the error log when a computer goes offline or comes back, and only then."""
        noted = self.__dict__.setdefault("_noted_up", {})      # what the error log last said, by computer
        was = noted.get(id(h))
        if h.up is None or h.up == was:
            return
        noted[id(h)] = h.up
        if h.kind == "comfyui":
            self.comfy_warm = False
        if was is None and h.up:
            return
        if h.up:
            text, safe = f"{h.kind} host {h.name} is back online", f"{h.kind} is back online"
        else:
            why = re.match(r"(\w+(?:Error|Timeout|Exception))\b", h.error)
            text = f"{h.kind} host {h.name} went offline: {h.error}"
            safe = f"{h.kind} went offline" + (f" ({why[1]})" if why else "")
        errorlog.warn("compute host", text, safe=safe, key=text)

    def mark_down(self, h: Host, err: str) -> None:
        h.up, h.error = False, err[:200]
        self._note_state(h)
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
                  who: str = "", ctx: int | None = None, tell=None):
        """Reserve a slot on the best host, and its graphics card if an Ollama and a ComfyUI share it.
        Calls on_wait(text) every few seconds while queued."""
        cands = [h for h in self.candidates(kind, model, pin) if not exclude or h.name not in exclude]
        if not cands:
            raise RuntimeError(f"No {kind} machines configured")
        side = "image" if kind == "comfyui" else "llm"
        label = who or ("image job" if side == "image" else "model request")
        key = model_key(model, ctx) if side == "llm" else None
        since = time.monotonic()
        from .discover import is_local_url

        def available(h):
            if is_local_url(h.url) and not self._memory_ok(self._lease(self.group_of(h)), side, key, since):
                return False
            return h.inflight < h.max_concurrent

        leases = {id(g): g for g in (self._shared_lease(h) for h in cands) if g is not None}
        if leases:
            self._ensure_watcher()
        chosen: Host | None = None
        lease: GpuLease | None = None
        work = ""
        async with self._cond:
            groups = {self.group_of(h) for h in cands}
            if all(k in self.leases and self.leases[k].turns for k in groups):
                await self._command_gate([self._lease(k) for k in groups], on_wait)
            elif any(k in self.leases and self.leases[k].turns for k in groups):
                cands = [h for h in cands if not self._lease(self.group_of(h)).turns]
                leases = {id(g): g for g in (self._shared_lease(h) for h in cands) if g is not None}
            for h in cands:
                h.queued += 1
            for g in leases.values():
                if side == "image":
                    g.image_waiting += 1
                else:
                    g.llm_waiting += 1
                    if key:
                        g.waiting_keys[key] += 1
            try:
                while True:
                    res = self.reserved()
                    if key:
                        for g in leases.values():
                            self._ask_turn(g, key, since)
                    free = [] if res else [h for h in cands if available(h)
                                           and self._admits(self._shared_lease(h), side, key=key, since=since)
                                           and not (side == "image" and is_local_url(h.url) and self._engineers_turn())]
                    if not free and not res and kind == "ollama" and model and not pin:
                        # A health check may have found another copy of this model while we waited.
                        # Only borrow a confirmed, immediately usable slot, never a last-resort host.
                        free = [h for h in self.candidates(kind, model)
                                if h not in cands and not self._lease(self.group_of(h)).turns and h.up and h.models and _model_match(model, h.models)
                                and (not exclude or h.name not in exclude) and available(h)
                                and self._admits(self._shared_lease(h), side, key=key, since=since)]
                        if free and self._shared_lease(free[0]) is not None:
                            self._ensure_watcher()
                    if free:
                        chosen = free[0]
                        chosen.inflight += 1
                        lease = self._shared_lease(chosen)
                        if lease is not None and is_local_url(chosen.url):      # engineers leave room for what it loads
                            which = "comfyui" if side == "image" else key and key[0]
                            gb = ((0 if self.comfy_warm else IMAGE_GB) if side == "image"
                                  else 0 if not key or lease.resident(key) else chosen.model_gb.get(which) or 0)
                            if gb and not any(x[2] == which and x[0] > time.monotonic() for x in self.loading):
                                self.loading.append((time.monotonic() + LOAD_S, gb, which))
                        if lease is not None:
                            work = self._take(lease, side, label, key=key)
                        break
                    if on_wait and res:
                        on_wait(f"Waiting: the GPU is reserved ({res['why']}) until {res['until_text']}")
                    elif on_wait:
                        why = next((t for h in cands if (t := self._wait_text(self._shared_lease(h), side, key))), "")
                        on_wait((self.memory_wait if any(is_local_url(h.url) for h in cands) else "") or why or f"Waiting for a free GPU ({', '.join(h.name for h in cands)} busy)")
                    self.on_change()
                    try:
                        # Not wait_for: on Python 3.11 it swallows a Stop that lands just as the wait ends.
                        async with asyncio.timeout(5):
                            await self._cond.wait()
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
                        if key:
                            g.waiting_keys[key] -= 1
                            if g.waiting_keys[key] <= 0:
                                del g.waiting_keys[key]
        self.on_change()
        picture = CardUse(tell=tell) if side == "image" and is_local_url(chosen.url) else None
        try:
            if lease is not None and work:
                await self._clear(lease, work, on_wait)
            if lease is not None and key:
                await self._make_room(lease, chosen, key, on_wait)
            if picture:
                self.card_users.append(picture)
                self._ensure_watcher()
            yield chosen
            chosen.served += 1
        finally:
            if picture in self.card_users:
                self.card_users.remove(picture)
                self.comfy_warm, self.comfy_last = True, time.monotonic()
            async with self._cond:
                chosen.inflight -= 1
                if lease is not None:
                    self._give_back(lease, side, label, key=key)
                self._cond.notify_all()
            self.last_busy = time.time()
            self.on_change()

    # ------------------------------------------------------------------ ComfyUI health, checked before an image job
    async def comfyui_ready(self, pin: str | None = None) -> tuple[list[Host], str]:
        """Ask each ComfyUI machine for its stats, quickly. Returns the ones that answer, and why the others don't,
        so an image job fails in seconds (without clearing the card) when ComfyUI is down or broken."""
        cands = self.candidates("comfyui", pin=pin)
        if self.cfg.get("mock_mode"):
            return cands, ""
        ok, why = [], []
        async with net.client(timeout=httpx.Timeout(5, connect=2)) as c:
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
