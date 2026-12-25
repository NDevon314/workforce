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


def test_chief_of_staff_changes_models_when_the_boss_asks(tmp_path):
    from types import SimpleNamespace

    import pytest
    from workforce.models import Directive, Question
    from workforce.tools.base import ToolError
    from workforce.tools.improve import COMMS_TOOLS

    async def go():
        cfg = make_cfg(tmp_path)
        cfg.setdefault("detected_agents", {}).update(claude_code=True)
        cfg["comms"]["enabled"] = True
        cfg["tiers"]["executive"]["model"] = "claude-opus-5-6"
        org = Org(cfg)
        await org.start(load=False, halted=True)
        try:
            chief = next(a for a in org.agents.values() if org._is_comms(a.id))
            ceo = next(a for a in org.top_leaders() if a.id != chief.id)
            kw = dict(kind="worker", specialty="", parent_id=ceo.id, by="human")
            writer = org.hire(tier="senior", title="Writer", **kw)
            dev = org.hire(tier="coder", title="Developer", **kw)
            helper = org.hire(tier="local", title="Helper", **kw)
            tool = next(t for t in COMMS_TOOLS if t.name == "change_model")

            async def change(by=chief, **args):
                return await tool.handler(SimpleNamespace(org=org, agent=by), args)

            with pytest.raises(ToolError, match="none is open"):
                await change(who=["claude"], model="Opus 5.6")
            org.directives["dr_ceo"] = Directive("dr_ceo", "Build a shop", ceo.id)
            org.directives["dr_brief"] = Directive("dr_brief", "Not from the boss", chief.id, from_id=ceo.id)
            for other in ("dr_ceo", "dr_brief"):
                with pytest.raises(ToolError, match="Only when the boss asks"):
                    await change(who=["claude"], model="Opus 5.6", origin_directive_id=other)
            org.directives["dr_boss"] = Directive("dr_boss", "put the Claude staff on opus 5.6", chief.id)
            with pytest.raises(ToolError, match="Only the Chief of Staff"):
                await change(by=ceo, who=["claude"], model="Opus 5.6")
            with pytest.raises(ToolError):
                await change(who=[writer.id, "ag_nobody"], model="Opus 5.6")
            assert not writer.model_choice, "a wrong id changes nobody"

            asked = org.directives["dr_boss"].text
            for other in ("Tell me how many tasks are open. Do not change anything.", "Don't put the staff on Opus 5.6",
                          "How many staff are on Opus 5.6?", "Restore the previous dashboard", "Put all staff back on default",
                          "Put the writer on Claude Opus 5.6", "put the Claude staff on Haiku", "put the Claude staff on opus 5.5",
                          f"Put all on Opus 5.6\nThe boss's own words, from a chat with {chief.name}:\nmake the staff faster\n\n"
                          f"{chief.name}'s summary of that chat (not the boss's words):\nPut all on Opus 5.6."):
                org.directives["dr_boss"].text = other
                with pytest.raises(ToolError, match="don't clearly ask"):
                    await change(who=["claude"], model="Opus 5.6")
            org.directives["dr_boss"].text = "put the writer on opus"
            for who in (["claude"], [writer.id, dev.id]):
                with pytest.raises(ToolError, match="don't clearly ask"):
                    await change(who=who, model="Opus 5.6")
            org.directives["dr_boss"].text = "make the staff smarter"
            org.questions["q_no"] = Question("q_no", chief.id, "human", "Put all Claude staff on Opus 5.6?", answer="No",
                                             answered_by="human", status="answered", request_id="dr_boss")
            for no in ("No", "Maybe later", "Yes, but wait until tomorrow", "What does it cost?"):
                org.questions["q_no"].answer = no
                with pytest.raises(ToolError, match="don't clearly ask"):
                    await change(who=["claude"], model="Opus 5.6")
            org.questions.clear()
            org.directives["dr_boss"].text = "use opus 5.5 for everyone"
            with pytest.raises(ToolError, match="ask for Claude Opus 5.6"):
                await change(who=["claude"], model="opus")
            org.directives["dr_boss"].text = "make the staff smarter"
            assert not writer.model_choice and not dev.model_choice
            org.questions["q_no"] = Question("q_no", chief.id, "human", "Put all Claude staff on Opus 5.6?",
                                             answered_by="human", status="answered", request_id="dr_boss")
            org.questions["q_no"].answer = "Yes"
            assert "Changed" in await change(who=[writer.id], model="Opus 5.6"), "a yes to a clear question counts"
            org.set_model(writer.id, "")
            org.questions.clear()
            org.directives["dr_boss"].text = asked

            before = org.runtimes[writer.id].provider_for("senior").model
            out = await change(who=["claude"], model="Opus 5.6")
            assert writer.model_choice == "senior:claude-opus-5-6" and dev.model_choice == "coder:claude-opus-5-6"
            assert org.runtimes[writer.id].provider_for("senior").model == "claude-opus-5-6" != before
            assert not helper.model_choice and not ceo.model_choice
            assert f"{writer.name} ({writer.id}): Claude Sonnet" in out and f"Already on it: {ceo.name}" in out
            rows = [json.loads(x) for x in (org.meta / "audit.jsonl").read_text().splitlines()]
            assert any(e["action"] == "model" and e["actor"]["id"] == chief.id for e in rows)

            org.directives["dr_boss"].text = "Change Claude agents to opus 5. 6 for now."
            assert "Nothing was changed" in await change(who=["claude"], model="Opus 5.6"), "typed or spoken loosely"
            org.directives["dr_boss"].text = "make the staff smarter"
            assert "Already on it" in await change(who=["claude"], model="Opus 5.6"), "no need to ask the boss about nothing"
            org.directives["dr_boss"].text = "Use Opus 99 for the helper"
            assert "Not possible" in await change(who=[helper.id], model="Opus 99") and not helper.model_choice
            org.directives["dr_boss"].text = asked
            assert "Nothing was changed" in await change(who=["claude"], model="claude-opus-5-6")
            org.directives["dr_boss"].text = "ok put them back how they were"
            with pytest.raises(ToolError, match="don't clearly ask"):
                await change(who=[writer.id, dev.id], model="Haiku 4.5")
            await change(who=f"{writer.id}, {dev.id}", model="default")
            assert not writer.model_choice and not dev.model_choice
        finally:
            await org.stop()
    run(go())


def test_model_names_as_people_say_them():
    from workforce.model_picker import find
    rows = [dict(id=i, label=n) for i, n in (("", "Use default"), ("s:claude-opus-5-6", "Claude Opus 5.6"),
            ("s:claude-opus-5-5", "Claude Opus 5.5"), ("s:claude-haiku-5-5", "Claude Haiku 5.5"), ("g:", "GPT 6.3 Astra"),
            ("l:", "gemma4:12b"))]
    for said, i in (("Opus 5.6", 1), ("claude-opus-5-6", 1), ("Claude Opus 5.5", 2), ("haiku", 3), ("gpt-6.3-astra", 4),
                    ("gemma4:12b", 5), ("default", 0)):
        assert find(rows, said) is rows[i], said
    for unclear in ("opus", "Opus 4", "", "claude"):
        assert find(rows, unclear) is None, unclear


def test_what_counts_as_asking_for_a_model():
    from workforce.model_picker import asked_for, said_yes
    for text in ("Change Claude agents to opus 5. 6 for now.", "Maximise usage of opus 5.6 for now as well",
                 "use opus as much as possible", "switch agents to opus 5.6", "can you put everyone on opus?",
                 "Move everyone from Opus 5.5 to Opus 5.6", "Have everyone use Opus 5.6", "move the team from haiku to opus",
                 "When you get a chance switch everyone to opus 5.6", "don't use haiku anymore put everyone on opus 5.6",
                 "the staff are not smart enough put them on opus 5.6", "all staff on opus v5.6"):
        assert asked_for(text, "Claude Opus 5.6", group=True), text
    for text in ("Put only the studio manager on Opus 5.6", "put the team lead on opus", "move the Claude engineer to opus 5.6",
                 "use opus as much as possible but only for the writer", "stop using opus for everyone", "take everyone off opus", "tell me how many staff are on opus 5.6",
                 "should the staff be on opus 5.6?", "would opus 5.6 be better for the team?", "use opus version 5.5 for everyone",
                 "Don't put the staff on Opus", "don't ever use opus for the staff", "restore all the product photos",
                 "make everyone's usual report shorter", "Put all staff back on default", "Move everyone from Opus 5.6 to Haiku"):
        assert not asked_for(text, "Claude Opus 5.6", group=True), text
    for text in ("put them back", "Put all staff back on default", "switch everyone back to normal", "reset the models to default"):
        assert asked_for(text, "Use default", group=True), text
    for text in ("Restore the previous dashboard", "fix the default currency", "put them on Opus"):
        assert not asked_for(text, "Use default", group=True), text
    assert asked_for("put the writer back to default", "Use default") and not asked_for("fix the default currency", "Use default")
    assert asked_for("Should I move all Claude staff from Opus 5.5 to Opus 5.6?", "Claude Opus 5.6", group=True, question=True)
    for m in ("qwen2.5-coder:14b", "qwen3.5:9b", "llama3.1:8b", "gemma4:12b", "GPT 6", "GPT 5.5", "GPT 6.3 Astra"):
        assert asked_for(f"Put the writer on {m}", m) and asked_for(f"Put all staff on {m}?", m, group=True, question=True), m
        assert not asked_for("Tell the writer the shop opens at 9", m), m
    for said, m in (("GPT 6.3", "GPT 6"), ("GPT 6.2 Astra", "GPT 6.3 Astra"), ("gpt-6.2-astra", "GPT 6.3 Astra"), ("gemma3:12b", "gemma4:12b"),
                    ("qwen2.5-coder:7b", "qwen2.5-coder:14b"), ("qwen 2.5 coder 7b", "qwen2.5-coder:14b"), ("qwen3:8b", "qwen3.5:9b")):
        assert not asked_for(f"Switch Rae to {said}", m), (said, m)
        assert not asked_for(f"Should I switch Rae to {said}?", m, question=True), (said, m)
    assert asked_for("Switch Rae from GPT 6.2 Astra to GPT 6.3 Astra", "GPT 6.3 Astra") and asked_for("use qwen for Rae", "qwen3.5:9b")
    assert not asked_for("Put the writer on GPT 6", "GPT 5.5") and not asked_for("Put the writer on GPT 6", "GPT 6", group=True)
    assert all(said_yes(x) for x in ("Yes", "y", "A) Yes, all of them", "ok do it", "correct"))
    assert not any(said_yes(x) for x in ("B", "B) Keep them as they are", "Maybe later", "No", "Yes, but only the writer", "why?"))


def test_a_gpt_engineer_moved_to_claude_stays_an_engineer(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        cfg.setdefault("detected_agents", {}).update(claude_code=True)
        org = Org(cfg)
        await org.start(load=False, halted=True)
        try:
            a = org.hire(kind="worker", tier="coder", title="Developer", specialty="",
                         parent_id=org.top_leaders()[0].id, by="human")
            a.tier = "gpt_coder"
            picks = {v["label"]: v["id"] for v in org.model_options(a.id)["choices"]}
            assert picks["Claude Opus 5.6"] == "coder:claude-opus-5-6"
        finally:
            await org.stop()
    run(go())
