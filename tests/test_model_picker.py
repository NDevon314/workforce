"""Per-person models stay separate from shared configuration and automatic cover."""
import json
from copy import deepcopy

from fastapi.testclient import TestClient

from conftest import make_cfg, run
from workforce import gpt_backup
from workforce.org import Org
from workforce.server import create_app


def test_picker_is_personal_and_audited(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["tiers"]["executive"]["model"] = "claude-fable-5-2"
    with TestClient(create_app(cfg)) as c:
        org = c.app.state.org
        a = org.top_leaders()[0]
        url = "/api/agents/" + a.id
        original = deepcopy(org.cfg["tiers"])
        rt = org.runtimes[a.id]
        old = rt.provider_for(a.tier)
        data = c.get(url + "/models").json()
        assert data["current"] == "Claude Fable 5.2"
        choices = {v["label"]: v["id"] for v in data["choices"]}
        assert {"Claude Opus 5.6", "Claude Haiku 5.5", "Claude Sonnet 5.6", "Claude Fable 5.2"} <= choices.keys()
        assert c.post(url + "/model", json={"choice": "coder:claude-opus-5-5"}).status_code == 400
        choice = choices["Claude Opus 5.6"]
        selected = c.post(url + "/model", json={"choice": choice})
        assert selected.status_code == 200 and selected.json()["model_label"] == "Claude Opus 5.6"
        assert rt.provider_for(a.tier) is not old
        assert rt.provider_for(a.tier).model == "claude-opus-5-6"
        assert org.cfg["tiers"] == original
        assert any(e["action"] == "model" and e["detail"]["after"] == "Claude Opus 5.6"
                   for e in map(json.loads, (org.meta / "audit.jsonl").read_text().splitlines()))
        org.save_state()
        again = Org(org.cfg)
        assert again.load_state()
        assert again.agents[a.id].model_choice == choice
        assert c.post(url + "/model", json={"choice": ""}).json()["model_label"] == "Claude Fable 5.2"


def test_picker_modes_and_coverage(tmp_path, monkeypatch):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False, halted=True)
        try:
            org.claude_via = "login"
            org.cfg["codex"]["backup"] = True
            a = org.top_leaders()[0]
            rt = org.runtimes[a.id]
            choices = {v["label"]: v["id"] for v in org.model_options(a.id)["choices"]}
            local = org.cfg["tiers"]["local_lead"]["model"]
            rt._pinned_tier = a.tier
            org.set_model(a.id, choices[local])
            assert rt.provider.model == local
            org.set_model(a.id, choices["Claude Haiku 5.5"])
            assert rt.provider.model == "claude-haiku-5-5"
            rt._pinned_tier = None
            org.set_tier("system", a.id, "manager")
            assert rt.provider.model == "claude-haiku-5-5"
            org.set_brain_mode("local")
            assert rt.effective_tier() == "local_lead"
            assert rt.provider.model == org.cfg["tiers"]["local_lead"]["model"]
            org.set_brain_mode("auto")
            monkeypatch.setattr("workforce.providers.codex_login.gpt_ready", lambda cfg: True)
            gpt_backup.note_limit(org, "Usage limit", model="haiku")
            assert a.effective_tier == "gpt_lead"
            assert "GPT" in a.model_label
        finally:
            await org.stop()
    run(go())


def test_claude_code_worker_uses_selected_model(tmp_path, monkeypatch):
    import asyncio
    import pytest
    from workforce.models import Task

    class Captured(Exception):
        pass

    async def go():
        cfg = make_cfg(tmp_path)
        cfg.setdefault("detected_agents", {})["claude_code"] = True
        org = Org(cfg)
        await org.start(load=False, halted=True)
        try:
            a = org.hire(kind="worker", tier="coder", title="Developer", specialty="Sample",
                         parent_id=org.top_leaders()[0].id, by="human")
            picks = {v["label"]: v["id"] for v in org.model_options(a.id)["choices"]}
            org.set_model(a.id, picks["Claude Haiku 5.5"])
            rt = org.runtimes[a.id]

            async def capture(*args, **kwargs):
                assert args[args.index("--model") + 1] == "claude-haiku-5-5"
                raise Captured

            monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
            with pytest.raises(Captured):
                await rt._run_claude_code(Task("demo", "Sample", "Test", "human"), "coder")
        finally:
            await org.stop()
    run(go())
