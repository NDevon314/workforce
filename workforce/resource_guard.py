"""Small, read-only Windows counters. Never change the page file or power settings."""
import ctypes as ct
import os
import shutil
import sys


def sample():
    result = {}
    try:
        disk = shutil.disk_usage(os.getcwd())
        result.update(disk_free=round(disk.free / 1e9, 1), disk_total=round(disk.total / 1e9, 1))
    except OSError:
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
                      commit_free=round(status.commit_free / 1e9, 1))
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
        free = stats.get("ram_free")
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
