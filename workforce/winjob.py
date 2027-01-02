"""Windows job objects: a process and everything it starts, ended together.

taskkill /T follows parents, so it loses the children of a launcher that has already exited. A job object doesn't, and
Windows ends what's in it when the last handle closes, so nothing outlives Workforce either, even if it crashes.

Whatever is held also gives way to the owner's own programs: staff can start a dozen heavy tests and encoders at once, so
they run below normal priority (on Linux and macOS: niced). Workforce, Ollama and ComfyUI aren't held, and keep theirs."""
from __future__ import annotations

import ctypes
import os
import sys

KILL_ON_CLOSE = 0x2000
PRIORITY_CLASS, BELOW_NORMAL = 0x20, 0x4000    # the job's limit: a program in it can't raise itself again
NICE = 5
ACCOUNTING, EXTENDED_LIMITS, MEMORY_USAGE = 1, 9, 28
SET_QUOTA_AND_TERMINATE = 0x0100 | 0x0001


class _Limits(ctypes.Structure):            # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
    _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", ctypes.c_uint32),
                ("min_set", ctypes.c_size_t), ("max_set", ctypes.c_size_t), ("active", ctypes.c_uint32),
                ("affinity", ctypes.c_size_t), ("priority", ctypes.c_uint32), ("scheduling", ctypes.c_uint32),
                ("io", ctypes.c_uint64 * 6), ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                ("peak_process", ctypes.c_size_t), ("peak_job", ctypes.c_size_t)]


class _Accounting(ctypes.Structure):        # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
    _fields_ = [("times", ctypes.c_int64 * 4), ("faults", ctypes.c_uint32), ("total", ctypes.c_uint32),
                ("active", ctypes.c_uint32), ("terminated", ctypes.c_uint32)]


def _kernel():
    k, h = ctypes.WinDLL("kernel32", use_last_error=True), ctypes.c_void_p
    k.CreateJobObjectW.restype = k.OpenProcess.restype = h
    k.CreateJobObjectW.argtypes = [h, ctypes.c_wchar_p]
    k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k.SetInformationJobObject.argtypes = [h, ctypes.c_int, h, ctypes.c_uint32]
    k.QueryInformationJobObject.argtypes = [h, ctypes.c_int, h, ctypes.c_uint32, h]
    k.AssignProcessToJobObject.argtypes = [h, h]
    k.TerminateJobObject.argtypes = [h, ctypes.c_uint32]
    k.CloseHandle.argtypes = [h]
    return k


def _give_way(pid: int) -> None:
    """Linux and macOS: nice the run's process group. Never a reason for the run to fail."""
    try:
        which = os.PRIO_PGRP if os.getpgid(pid) == pid else os.PRIO_PROCESS     # never the group Workforce is in
        os.setpriority(which, pid, max(NICE, os.getpriority(which, pid)))
    except (OSError, AttributeError):
        pass


def hold(pid: int) -> int | None:
    """Put a process that just started in its own job, at low priority. None when there's no job (then kill_tree is all
    there is)."""
    if os.name != "nt":
        _give_way(pid)
        return None
    k = _kernel()
    job, process = k.CreateJobObjectW(None, None), k.OpenProcess(SET_QUOTA_AND_TERMINATE, False, pid)
    def limit(limits: _Limits) -> bool:
        return k.SetInformationJobObject(job, EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits))

    ok = (job and process and (limit(_Limits(flags=KILL_ON_CLOSE | PRIORITY_CLASS, priority=BELOW_NORMAL))
                               or limit(_Limits(flags=KILL_ON_CLOSE)))       # ending together matters most
          and k.AssignProcessToJobObject(job, process))
    if process:
        k.CloseHandle(process)
    if job and not ok:
        k.CloseHandle(job)
    return job if ok else None


def active(job: int | None) -> int:
    """How many processes in the job are still running."""
    a = _Accounting()
    if not job or not _kernel().QueryInformationJobObject(job, ACCOUNTING, ctypes.byref(a), ctypes.sizeof(a), None):
        return 0
    return a.active


def _linux_cpu(group: int, proc: str = "/proc") -> float | None:
    """The same for a run's process group, with the children that have ended (their parent keeps their time)."""
    ticks, found = 0, False
    for name in os.listdir(proc):
        if not name.isdigit():
            continue
        try:
            with open(f"{proc}/{name}/stat", encoding="utf-8", errors="replace") as f:
                fields = f.read().rsplit(")", 1)[1].split()      # after the program's name, which can hold anything
            if int(fields[2]) == group:
                ticks, found = ticks + sum(map(int, fields[11:15])), True
        except (OSError, IndexError, ValueError):
            continue
    return ticks / os.sysconf("SC_CLK_TCK") if found else None


def cpu(job: int | None, pid: int) -> float | None:
    """Seconds of processor time everything in the job (Linux: the process group of `pid`) has used so far. None when
    that isn't known."""
    if sys.platform.startswith("linux"):
        return _linux_cpu(pid)
    a = _Accounting()
    if not job or not _kernel().QueryInformationJobObject(job, ACCOUNTING, ctypes.byref(a), ctypes.sizeof(a), None):
        return None
    return (a.times[0] + a.times[1]) / 1e7      # user and kernel time, in 100 ns


def memory(job: int | None) -> float | None:
    """GB that everything in the job has reserved now. None when that isn't known (always on Linux and macOS)."""
    now = (ctypes.c_uint64 * 2)()          # now, and the most so far
    if not job or not _kernel().QueryInformationJobObject(job, MEMORY_USAGE, ctypes.byref(now), ctypes.sizeof(now), None):
        return None
    return now[0] / 1e9


def end(job: int | None) -> None:
    """End everything in the job. Call it once: the handle is closed."""
    if job:
        k = _kernel()
        k.TerminateJobObject(job, 1)
        k.CloseHandle(job)
