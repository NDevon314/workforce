"""A program that outlives the command that started it ends when its worker is stopped, as when Workforce closes."""
import asyncio
import os
import subprocess
import sys
import time

import pytest

from conftest import make_cfg, run
from workforce import winjob
from workforce.org import Org


@pytest.mark.skipif(os.name != "nt", reason="job objects are Windows'")
def test_what_a_run_left_open_ends_with_its_worker(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        w = org.hire(kind="worker", tier="junior", title="Writer", specialty="", parent_id=org.top_leaders()[0].id, by="human")
        rt = org.runtimes[w.id]
        folder = tmp_path / "game"
        folder.mkdir()
        # it waits a moment, as a real run does, so it's held before it starts anything; then its child outlives it
        code = ("import subprocess, sys, time; time.sleep(1); "
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], cwd=sys.argv[1], creationflags=0x08000000)")
        proc = subprocess.Popen([sys.executable, "-c", code, str(folder)], creationflags=0x08000000)
        rt.attach_process(proc)
        await asyncio.to_thread(proc.wait)
        rt.attach_process(None)
        assert rt._held and winjob.active(rt._held[0][1]) >= 1, "still open after the run ended"
        rt.kill_process()                    # as at the end of every task, and when a later run is stopped
        later = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], creationflags=0x08000000)
        rt.attach_process(later)
        rt.kill_process()
        assert later.wait(10) is not None and len(rt._held) == 1, "only the run that was going has ended"
        with pytest.raises(PermissionError):
            os.rename(folder, tmp_path / "moved")
        await org.stop()
        for _ in range(50):
            try:
                os.rename(folder, tmp_path / "moved")
                break
            except PermissionError:
                time.sleep(0.1)
        assert (tmp_path / "moved").is_dir() and not rt._held
    run(go())
