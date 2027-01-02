"""Small, read-only system counters. Never change the page file or power settings."""
import ctypes as ct
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time


def _mac_available_gb():
    """Approximate reclaimable memory, including inactive cache. Page size varies by CPU."""
    text = subprocess.check_output(["/usr/bin/vm_stat"], text=True, timeout=2, stderr=subprocess.DEVNULL)
    header = re.search(r"page size of (\d+) bytes", text)
    pages = dict(re.findall(r"^Pages (free|inactive|speculative):\s*(\d+)\.", text, re.M))
    if not header or not int(header[1]) or not {"free", "inactive"} <= pages.keys():
        raise ValueError("Incomplete vm_stat output")
    return round(sum(map(int, pages.values())) * int(header[1]) / 1e9, 1)


def _mac_pressure() -> int:
    """What macOS itself says: 1 normal, 2 a warning, 4 critical. A small Mac always has little free memory, so the
    amount alone would keep local models waiting for ever."""
    return int(subprocess.check_output(["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"], text=True,
                                       timeout=2, stderr=subprocess.DEVNULL))


def _linux_memory():
    """What programs can still get without swapping (cache that can be given back included), and all there is."""
    with open("/proc/meminfo", encoding="ascii") as f:
        kb = {k: int(v.split()[0]) for k, v in (line.split(":", 1) for line in f if ":" in line)}
    return {"ram_free": round(kb["MemAvailable"] * 1024 / 1e9, 1), "ram_total": round(kb["MemTotal"] * 1024 / 1e9, 1)}


GROWS_AT = 0.1    # Windows makes its page file bigger when less than about this part of what it can promise is left


def room(stats) -> float | None:
    """GB that programs can still get: free memory, or, when that's less, what Windows can still promise before it makes
    its page file bigger. It does that on its own, and each time the next programs would fill the new room too. None
    when it isn't known, and on a Mac, whose own word counts instead."""
    if "pressure" in stats:
        return None
    ram, promise = stats.get("ram_free"), stats.get("commit_free")
    if promise is not None:
        promise -= GROWS_AT * (stats.get("commit_total") or 0)
    return min((x for x in (ram, promise) if x is not None), default=None)


KEEP_RAM_GB, KEEP_PROMISE_GB = 3.0, 1.5     # the owner's: free memory, and what Windows can promise besides that last tenth


def spare(stats, promise=KEEP_PROMISE_GB) -> float | None:
    """GB of room() for new work, with the owner's part left alone. It can be less than nothing. None when unknown."""
    if room(stats) is None:
        return None
    return min(room({k: v for k, v in stats.items() if k in keys}) - keep for keys, keep in (
        (("ram_free",), KEEP_RAM_GB), (("commit_free", "commit_total"), promise)) if stats.get(keys[0]) is not None)


def most(stats) -> float | None:
    """GB there could be with every other program closed. None when it isn't known."""
    ram, promise = stats.get("ram_total"), stats.get("commit_total")
    return min((x for x in (ram, promise and promise * (1 - GROWS_AT)) if x), default=None)


_SCRIPT = re.compile(r"[^\s\"'/\\]+\.(?:py|js|mjs|ts|ps1|sh|bat|cmd|blend)\b", re.I)
_RUNNERS = re.compile(r"(?:python|pythonw|py|node|npx|pwsh|powershell|cmd|bash|sh|cd|uv|start)[\d.]*(?:\.exe)?$", re.I)


def job_label(command: str) -> str:
    """Which job a command is, whatever its other arguments: its script, else its program. "" when that says nothing."""
    if script := _SCRIPT.search(command):
        name = script[0]
    else:
        first = re.match(r"\s*(?:\"([^\"]+)\"|(\S+))", command)
        name = re.split(r"[\\/]", first[1] or first[2])[-1] if first else ""
        name = "" if _RUNNERS.match(name) else name
    return hashlib.sha256(name.lower().encode()).hexdigest()[:12] if name else ""


def process_gb(pid: int) -> tuple[float, float] | None:
    """(GB reserved, GB of RAM) of one program. None when that can't be read, and on a Mac."""
    if sys.platform.startswith("linux"):
        try:
            with open(f"/proc/{pid}/status", encoding="utf-8", errors="replace") as f:
                rss = next(int(line.split()[1]) * 1024 / 1e9 for line in f if line.startswith("VmRSS:"))
            return rss, rss
        except (OSError, ValueError, IndexError, StopIteration):
            return None
    if sys.platform != "win32":
        return None

    class Counters(ct.Structure):
        _fields_ = [("size", ct.c_uint32), ("faults", ct.c_uint32)] + [
            (k, ct.c_size_t) for k in ("peak_ram", "ram", "a", "b", "c", "d", "reserved", "peak_reserved")]
    k32 = ct.WinDLL("kernel32")
    k32.OpenProcess.restype, k32.OpenProcess.argtypes = ct.c_void_p, [ct.c_uint32, ct.c_int, ct.c_uint32]
    k32.K32GetProcessMemoryInfo.argtypes = [ct.c_void_p, ct.c_void_p, ct.c_uint32]
    k32.CloseHandle.argtypes = [ct.c_void_p]
    process = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return None
    try:
        now = Counters(ct.sizeof(Counters))
        ok = k32.K32GetProcessMemoryInfo(process, ct.byref(now), ct.sizeof(now))
        return (now.reserved / 1e9, now.ram / 1e9) if ok else None
    finally:
        k32.CloseHandle(process)


PLACE = ""        # where the businesses are saved (companies.py): often another drive than the program's own
LOW_DISK_GB = 40


def low_disk(stats) -> str:
    """One line for the boss when the businesses' drive is filling up."""
    free = stats.get("disk_free")
    if free is None or free >= LOW_DISK_GB:
        return ""
    drive = os.path.splitdrive(PLACE)[0]
    return (f"Only {free:.0f} GB is free{f' on drive {drive}' if drive else ''}, where your businesses are saved. When it's full, "
            "work fails and files can be lost. Make room, or ask a business to delete what it no longer needs.")


def sample():
    result = {}
    try:
        disk = shutil.disk_usage(PLACE or os.getcwd())
        result.update(disk_free=round(disk.free / 1e9, 1), disk_total=round(disk.total / 1e9, 1))
    except OSError:
        pass
    if sys.platform == "darwin":
        try:
            result["ram_free"] = _mac_available_gb()
        except (OSError, ValueError, subprocess.SubprocessError):
            pass  # missing counters must not trigger a low-memory warning
        try:
            result["pressure"] = _mac_pressure()
        except (OSError, ValueError, subprocess.SubprocessError):
            result["pressure"] = None     # not known: never a reason to wait
    if sys.platform.startswith("linux"):
        try:
            result.update(_linux_memory())
        except (OSError, ValueError, KeyError, IndexError):
            pass
    if sys.platform != "win32":
        return result

    class Status(ct.Structure):
        _fields_ = [("length", ct.c_uint32), ("load", ct.c_uint32)] + [
            (k, ct.c_uint64) for k in ("total", "free", "commit_limit", "commit_free",
                                      "virtual", "virtual_free", "extended")]

    class FileInfo(ct.Structure):
        _fields_ = [("size", ct.c_uint32), ("reserved", ct.c_uint32),
                    ("total", ct.c_size_t), ("used", ct.c_size_t), ("peak", ct.c_size_t)]

    status = Status(ct.sizeof(Status))
    if ct.windll.kernel32.GlobalMemoryStatusEx(ct.byref(status)):
        result.update(ram_free=round(status.free / 1e9, 1), ram_total=round(status.total / 1e9, 1),
                      commit_free=round(status.commit_free / 1e9, 1),
                      commit_total=round(status.commit_limit / 1e9, 1))
    ct.windll.kernel32.GetTickCount64.restype = ct.c_uint64
    result["boot"] = round(time.time() - ct.windll.kernel32.GetTickCount64() / 1000)
    pages = []

    @ct.WINFUNCTYPE(ct.c_int, ct.c_void_p, ct.POINTER(FileInfo), ct.c_wchar_p)
    def record(_, info, name):
        pages.append(info.contents.used)
        return 1

    if ct.windll.psapi.EnumPageFilesW(record, None):
        import mmap
        result["page_used"] = round(sum(pages) * mmap.PAGESIZE / 1e9, 1)
    return result


class RamPressure:
    """Only a new sample advances the two-reading threshold."""

    def __init__(self):
        self.short = False
        self.previous_low = False

    def observe(self, stats):
        if "pressure" in stats:           # a Mac's own word
            low = (stats["pressure"] or 0) >= 4
            self.short, self.previous_low = low and (self.short or self.previous_low), low
            return
        free = room(stats)
        if free is None:
            return
        if free > 3:
            self.short = False
        elif free < 1.5 and self.previous_low:
            self.short = True
        self.previous_low = free < 1.5

    def reason(self, spilled):
        if self.short:
            return "This computer is low on memory."
        if spilled:
            return "Local models are using too much system memory."
        return ""
