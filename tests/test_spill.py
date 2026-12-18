"""Auto mode: local work runs on Claude when the local models are backed up and the Claude plan has room."""
import time

from conftest import make_cfg, run

from workforce.compute import Host
from workforce.org import Org


async def _setup(tmp_path, queued=3, pct=12.0, via="login"):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    w = org.hire(kind="worker", tier="local", title="Writer", specialty="", parent_id=ceo.id, by="human")
    org.compute.hosts = [Host(name="main", url="http://localhost:11434", kind="ollama", up=True, queued=queued)]
    org.claude_via = via
    org.ledger.plan = {"seen_at": time.time(), "status": "allowed",
                       "windows": {"five_hour": {"pct": pct, "resets_at": time.time() + 3600, "status": "allowed"}}}
    return org, org.runtimes[w.id]


def test_local_work_spills_to_claude_when_the_queue_is_long(tmp_path):
    async def go():
        org, rt = await _setup(tmp_path)
        assert rt.spill_tier("local") == "junior"
        assert org.spilled == 1
        await org.stop()
    run(go())


def test_no_spill_when_queue_short_plan_busy_api_key_or_not_auto(tmp_path):
    async def go():
        org, rt = await _setup(tmp_path, queued=1)
        assert rt.spill_tier("local") == "local"                     # queue short
        org.compute.hosts[0].queued = 5
        org.ledger.plan["windows"]["five_hour"]["pct"] = 75.0
        assert rt.spill_tier("local") == "local"                     # plan already busy
        org.ledger.plan["windows"]["five_hour"]["pct"] = 10.0
        org.claude_via = "api"
        assert rt.spill_tier("local") == "local"                     # API key costs money: off unless asked
        org.cfg["limits"]["spill_with_api_key"] = True
        assert rt.spill_tier("local") == "junior"
        org.brain_mode = "local"
        assert rt.spill_tier("local") == "local"                     # the boss chose local
        org.brain_mode = "auto"
        org.cfg["limits"]["spill_to_claude_queue"] = 0
        assert rt.spill_tier("local") == "local"                     # switched off
        assert rt.spill_tier("junior") == "junior"                   # paid tiers never change
        await org.stop()
    run(go())
