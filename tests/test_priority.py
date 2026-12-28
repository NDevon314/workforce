"""Staff programs give way to the owner's own."""
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from workforce import winjob

SAY = ("import ctypes as c; k=c.windll.kernel32; k.GetCurrentProcess.restype=c.c_void_p; "
       "k.GetPriorityClass.argtypes=[c.c_void_p]; print(k.GetPriorityClass(k.GetCurrentProcess()), flush=True)")


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_a_held_program_and_what_it_starts_run_below_normal():
    python = getattr(sys, "_base_executable", sys.executable)     # not the venv's launcher, which starts another first
    code = f"import subprocess, sys; sys.stdin.readline(); exec({SAY!r}); subprocess.run([sys.executable, '-c', {SAY!r}])"
    proc = subprocess.Popen([python, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    job = winjob.hold(proc.pid)
    try:
        out, _ = proc.communicate("go\n", timeout=30)
    finally:
        winjob.end(job)
    assert job and out.split() == [str(winjob.BELOW_NORMAL)] * 2


def test_elsewhere_the_run_s_group_is_niced_and_a_refusal_is_no_failure(monkeypatch):
    asked = []
    fake = SimpleNamespace(name="posix", PRIO_PGRP=1, PRIO_PROCESS=0, getpgid=lambda pid: 7,
                           getpriority=lambda which, pid: 0, setpriority=lambda *a: asked.append(a))
    monkeypatch.setattr(winjob, "os", fake)
    assert winjob.hold(7) is None and winjob.hold(8) is None
    assert asked == [(1, 7, 5), (0, 8, 5)], "a program in another group is niced alone: the group may be Workforce's"

    def refuse(*a):
        raise PermissionError
    fake.setpriority = refuse
    assert winjob.hold(7) is None
