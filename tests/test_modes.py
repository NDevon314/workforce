"""Brain modes (auto/local/cloud) and the brain advisor."""
from conftest import make_cfg, run, wait_for

from workforce.config import resolve_cloud
from workforce.org import Org, OrgError
from workforce.recommend import recommend, render


def test_cloud_mode_upgrades_local_tiers_and_back(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="local", title="Drafter", specialty="", parent_id=ceo.id, by="human")
        claw = org.hire(kind="worker", tier="openclaw", title="Claw", specialty="", parent_id=ceo.id, by="human")
        org.set_brain_mode("cloud")
        assert w.effective_tier == "junior" and claw.effective_tier == "coder" and ceo.effective_tier is None
        org.set_brain_mode("local")
        assert w.effective_tier is None and ceo.effective_tier == "local_lead"
        org.set_brain_mode("auto")
        assert w.effective_tier is None and ceo.effective_tier is None
        d = org.directive("quick job")
        org.set_brain_mode("cloud")
        assert await wait_for(lambda: org.directives[d.id].status == "closed")
        await org.stop()
    run(go())


def test_cloud_mode_needs_a_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    async def go():
        org = Org(make_cfg(tmp_path, mock=False))
        await org.start(load=False)
        assert org.brain_mode == "local"
        try:
            org.set_brain_mode("cloud")
            assert False
        except OrgError:
            pass
        assert resolve_cloud(org.cfg, "local") is None
        await org.stop()
    run(go())


def test_advisor_recommends_ready_local_and_cloud(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")

    async def go():
        cfg = make_cfg(tmp_path, mock=False)
        cfg["detected_agents"] = {"openclaw": "/bin/openclaw", "hermes": None, "claude_code": None}
        org = Org(cfg)
        h = org.compute.hosts[0]
        h.up, h.models = True, ["qwen2.5-coder:14b"]
        rec = recommend(org, "build a landing page with a hero image and write the copy")
        cats = {r["category"]: r for r in rec["recommendations"]}
        assert cats["code"]["local"] == "openclaw" and cats["code"]["cloud"] == "senior"   # Claude Code not installed
        assert cats["writing"]["local"] == "local" and "free" in cats["writing"]["advice"]
        assert "images" in cats and "ComfyUI" in cats["images"]["advice"]
        st = {t["tier"]: t for t in rec["tiers"]}
        assert st["local_lead"]["ready"] is False and "ollama pull" in st["local_lead"]["why"]
        assert st["hermes"]["ready"] is False and st["senior"]["ready"] is True
        assert "Not ready" in render(rec)
    run(go())
