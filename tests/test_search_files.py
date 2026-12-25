import asyncio
import time
from types import SimpleNamespace

import pytest

from conftest import make_cfg, run

from workforce.org import Org
from workforce.tools import workspace
from workforce.tools.base import ToolError


def test_search_files_takes_a_file_and_says_when_a_path_is_missing(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        rt = org.runtimes[ceo.id]
        rt.pause()
        (org.root / "docs").mkdir(exist_ok=True)
        (org.root / "docs" / "guide.md").write_text("one\nwatering can\n", encoding="utf-8")
        (org.root / "docs" / "other.md").write_text("watering can\n", encoding="utf-8")

        async def search(**args):
            return str(await rt.tools["search_files"].handler(rt, args))
        found = await search(pattern="watering", path="docs/guide.md")
        assert "guide.md:2: watering can" in found and "other.md" not in found
        assert "other.md:1" in await search(pattern="watering", path="docs")
        assert await search(pattern="spade", path="docs/guide.md") == "No matches."
        with pytest.raises(ToolError, match="doesn't exist"):
            await search(pattern="watering", path="docs/missing.md")
        await org.stop()
    run(go())


def _org(tmp_path, files):
    org = Org(make_cfg(tmp_path))
    for name, text in files.items():
        (org.root / name).write_text(text, encoding="utf-8")
    return org


def test_every_text_file_is_searched_and_pictures_are_not(tmp_path):
    async def go():
        org = _org(tmp_path, {**{f"n{i}.txt": "one\nkite ü\n" for i in range(8)}, "a.png": "kite"})
        out = await workspace.search_files(SimpleNamespace(org=org), {"pattern": "kite"})
        assert out.splitlines() == [f"n{i}.txt:2: kite ü" for i in range(8)]
        org = _org(tmp_path, {"many.txt": "kite\n" * 300})
        out = await workspace.search_files(SimpleNamespace(org=org), {"pattern": "kite", "path": "many.txt"})
        assert out.count("kite") == 200 and out.endswith("... (truncated)")
    run(go())


def test_a_search_that_never_ends_is_stopped_and_nobody_waits_for_it(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace, "SEARCH_MAX_S", 3)

    async def go():
        org = _org(tmp_path, {"a.txt": "aaaa\n", "b.txt": "a" * 60 + "!\n"})
        slowest, last = 0.0, time.monotonic()
        job = asyncio.create_task(workspace.search_files(SimpleNamespace(org=org), {"pattern": r"^(a|a?a)+$"}))
        while not job.done():
            await asyncio.sleep(0.01)
            slowest, last = max(slowest, time.monotonic() - last), time.monotonic()
        assert job.result().startswith("a.txt:1: aaaa\n(Stopped after 3 s"), "what it found before that is kept"
        assert slowest < 1, "the others had their turns"
    run(go())
