import pytest

from conftest import make_cfg, run

from workforce.org import Org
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
