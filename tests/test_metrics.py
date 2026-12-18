"""Business metrics: department rollups, directive progress, health scores."""
from conftest import make_cfg, run, wait_for

from workforce.metrics import Metrics, band
from workforce.org import Org


def test_metrics_after_clean_run(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        m = Metrics(org)
        d = org.directive("Launch a newsletter")
        for _ in range(10):
            m.sample()
        assert await wait_for(lambda: org.directives[d.id].status == "closed")
        m.sample()
        out = m.compute()
        deps = out["departments"]
        assert deps and all(x["headcount"] > 0 for x in deps)
        ceo = next(a for a in org.top_leaders() if a.title == "CEO")
        top = next(x for x in deps if x["id"] == ceo.id)
        assert top["headcount"] == 1 + len(org.subtree(ceo.id)) > 3
        assert deps[0]["id"] == ceo.id, "departments listed in org-chart order"
        assert top["success_pct"] == 100.0 and top["done"] > 0 and top["open"] == 0
        dr = next(x for x in out["directives"] if x["id"] == d.id)
        assert dr["progress_pct"] == 100.0 and dr["done"] == dr["tasks"] > 0
        for a in out["agents"].values():
            assert a["health"] is None or 0 <= a["health"] <= 100
            if a["tasks_done"]:
                assert a["success_pct"] == 100.0
        c = out["company"]
        assert c["success_pct"] == 100.0 and c["stuck"] == 0 and c["staff"] > 3 and c["band"] == "green"
        assert any(t["headcount"] for t in out["tiers"])
        await org.stop()
    run(go())


def test_health_penalizes_stuck_and_failures(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="junior", title="W", specialty="", parent_id=ceo.id, by="human")
        w.tasks_failed, w.tasks_done = 2, 2
        org.flag_stuck(w, "test")
        am = Metrics(org).agent_metrics(w)
        assert am["success_pct"] == 50.0 and am["health"] == 100 - 40 - 30 - 8 and am["health_band"] == "red"
        assert band(80) == "green" and band(60) == "amber" and band(None) == "none"
        await org.stop()
    run(go())
