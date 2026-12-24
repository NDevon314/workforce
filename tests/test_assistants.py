"""A worker can be another worker's assistant (Agent.helps): the same leader, drawn under the person they help."""
import json
from types import SimpleNamespace

import pytest

from conftest import make_cfg, run

from workforce import plans, prompts, roadmaps, templates
from workforce.audit_api import read_audit
from workforce.org import Org, OrgError
from workforce.tools import leadership
from workforce.tools.base import ToolError


async def _org(tmp_path):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False)
    for rt in org.runtimes.values():      # nobody acts on their own during these tests
        rt.pause()
    ceo = org.top_leaders()[0]
    return org, ceo, _hire(org, "Engineer", ceo)


def _hire(org, title, parent, kind="worker", by="human", **kw):
    a = org.hire(kind=kind, tier=None, title=title, specialty="", parent_id=parent.id, by=by, **kw)
    org.pause(a.id)
    return a


def test_hiring_under_a_worker_makes_an_assistant(tmp_path):
    async def go():
        org, ceo, eng = await _org(tmp_path)
        kim = _hire(org, "Engineer Assistant", eng, by=ceo.id)
        assert (kim.parent_id, kim.helps) == (ceo.id, eng.id)
        assert kim.to_dict()["helps"] == eng.id
        assert next(a for a in org.snapshot()["agents"] if a["id"] == kim.id)["helps"] == eng.id
        assert org.feed[-1].text.endswith(f"under {eng.name}, as their assistant.")
        assert read_audit(org, agent=kim.id, action="hire")[0]["detail"]["assists"] == eng.id
        line = next(x for x in org.render_subtree(ceo.id).splitlines() if kim.id in x)
        assert f"assists {eng.name} ({eng.id})" in line
        assert f"You are the assistant of {eng.name}" in prompts.worker_system(org, kim)
        assert f"Assisting you: {kim.name}" in prompts.worker_system(org, eng)
        task = SimpleNamespace(id="tk_x", title="T", instructions="Do it", handoff_notes="", stale_check=False,
                               done_checks=[], check_results=[], created_ts=0)
        assert f"You are the assistant of {eng.name}" in prompts.claude_code_prompt(org, kim, task, [])
        with pytest.raises(OrgError, match="is an assistant themselves"):
            _hire(org, "Helper's helper", kim)
        with pytest.raises(OrgError, match="Only a worker can be an assistant"):
            _hire(org, "Lead", eng, kind="leader")
        with pytest.raises(OrgError, match="Temporary research staff"):
            _hire(org, "Research Assistant", eng, role_tag="temp")
        temp = _hire(org, "Research Assistant", ceo, role_tag="temp")
        with pytest.raises(OrgError, match="Temporary research staff"):
            _hire(org, "Another", temp)
        await org.stop()
    run(go())


def test_the_leader_limits_still_apply(tmp_path):
    async def go():
        org, ceo, eng = await _org(tmp_path)
        vp = _hire(org, "Head of Art", ceo, kind="leader")
        other = _hire(org, "Illustrator", vp)
        with pytest.raises(OrgError, match="not in your organization"):
            _hire(org, "Helper", eng, by=vp.id)
        with pytest.raises(OrgError, match="not in your organization"):
            org.move(other.id, eng.id, by=vp.id)
        org.cfg["hiring"]["max_reports"] = len(org.reports(ceo.id))
        with pytest.raises(OrgError, match="direct reports"):
            _hire(org, "Helper", eng, by=ceo.id)
        await org.stop()
    run(go())


def test_moving_in_and_out(tmp_path):
    async def go():
        org, ceo, eng = await _org(tmp_path)
        vp = _hire(org, "Head of Art", ceo, kind="leader")
        kim = _hire(org, "Writer", vp)
        org.move(kim.id, eng.id, by=ceo.id)
        assert (kim.parent_id, kim.helps) == (ceo.id, eng.id)
        assert org.feed[-1].text.endswith(f"moved {kim.name} under {eng.name}, as their assistant.")
        with pytest.raises(OrgError, match="has an assistant"):
            org.move(eng.id, _hire(org, "Tester", ceo).id, by="human")
        with pytest.raises(OrgError, match="own assistant"):
            org.move(eng.id, eng.id, by="human")
        with pytest.raises(OrgError, match="Only a worker can be an assistant"):
            org.move(vp.id, eng.id, by="human")
        # The assisted worker changes leader: the assistant goes too.
        org.move(eng.id, vp.id, by="human")
        assert (eng.parent_id, kim.parent_id, kim.helps) == (vp.id, vp.id, eng.id)
        assert "went with them" in org.feed[-1].text
        # To their own leader: an ordinary report again.
        org.move(kim.id, vp.id, by="human")
        assert (kim.parent_id, kim.helps) == (vp.id, "")
        assert f"no longer assist {eng.name}" in org.feed[-1].text
        await org.stop()
    run(go())


def test_a_new_layer_takes_assistants_along(tmp_path):
    async def go():
        org, ceo, eng = await _org(tmp_path)
        kim = _hire(org, "Writer", eng)
        lead = org.insert_layer([eng.id], title="Engineering Lead", specialty="", tier=None, by="human")
        assert (eng.parent_id, kim.parent_id, kim.helps) == (lead.id, lead.id, eng.id)
        lead2 = org.insert_layer([kim.id], title="Writing Lead", specialty="", tier=None, by="human")
        assert (kim.parent_id, kim.helps, eng.parent_id) == (lead2.id, "", lead.id)
        await org.stop()
    run(go())


def test_firing_replacing_and_promoting(tmp_path):
    async def go():
        org, ceo, eng = await _org(tmp_path)
        kim = _hire(org, "Writer", eng)
        _, kim2 = org.fire(kim.id, by="human", reason="Swap", replace=True)
        assert (kim2.parent_id, kim2.helps) == (ceo.id, eng.id), "an assistant's replacement is an assistant"
        _, eng2 = org.fire(eng.id, by="human", reason="Swap", replace=True)
        assert (kim2.parent_id, kim2.helps) == (ceo.id, eng2.id)
        assert f"now assists {eng2.name}" in org.feed[-1].text
        org.fire(eng2.id, by="human", reason="Done")
        assert (kim2.parent_id, kim2.helps) == (ceo.id, "")
        boss_of = _hire(org, "Designer", ceo)
        org.move(kim2.id, boss_of.id, by="human")
        org.pause(boss_of.id)
        org.promote(boss_of.id, by="human", title="Design Lead")
        assert (kim2.parent_id, kim2.helps) == (boss_of.id, "")
        assert org.feed[-1].text.endswith(f"{kim2.name} now reports to them.")
        await org.stop()
    run(go())


def test_finishing_leaves_the_assisted_worker_a_note(tmp_path):
    async def go():
        org, ceo, eng = await _org(tmp_path)
        kim = _hire(org, "Writer", eng)
        t = org.assign(by=ceo.id, assignee_id=kim.id, title="Draft the readme", instructions="Write it.")
        org.start_task(t, kim)
        tasks, queue = len(org.tasks), list(eng.queue)
        org.complete(t.id, by=kim.id, result="Saved to docs/readme-draft.md", ok=True)
        note = org.runtimes[eng.id].pending_notes[-1]
        assert "Draft the readme" in note and "docs/readme-draft.md" in note and kim.name in note
        assert (len(org.tasks), eng.queue, eng.current_task_id) == (tasks, queue, None)
        assert any(e["kind"] == "task_done" and e["ref"] == t.id for e in ceo.inbox), "the leader hears as before"
        await org.stop()
    run(go())


def test_saved_businesses_load_and_templates_keep_assistants(tmp_path):
    async def go():
        org, ceo, eng = await _org(tmp_path)
        kim = _hire(org, "Writer", eng)
        built = templates.build(org)
        keys = {a["title"]: a for a in built["agents"]}
        assert keys["Writer"]["assists"] == keys["Engineer"]["key"]
        made = {a.title: a for a in templates.plan(built, org.cfg)["agents"]}
        assert made["Writer"].helps == made["Engineer"].id and made["Writer"].parent_id == made["Engineer"].parent_id
        org.save_state()
        again = Org(org.cfg, root=org.root)
        assert again.load_state() and again.agents[kim.id].helps == eng.id
        path = org.meta / "state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        for a in data["agents"]:
            a.pop("helps")
        path.write_text(json.dumps(data), encoding="utf-8")
        old = Org(org.cfg, root=org.root)
        assert old.load_state() and all(a.helps == "" for a in old.agents.values())
        await org.stop()
    run(go())


def test_the_ceos_tools(tmp_path):
    async def go():
        org, ceo, eng = await _org(tmp_path)
        rt = org.runtimes[ceo.id]
        out = await leadership.hire(rt, {"kind": "worker", "title": "Engineer Assistant", "description": "Helps",
                                         "assists": eng.id})
        kim = org.assistants(eng.id)[0]
        assert f"assistant to {eng.name}" in out and kim.parent_id == ceo.id
        lee = _hire(org, "Writer", ceo)
        await leadership.move(rt, {"agent_id": lee.id, "new_manager_id": eng.id})
        assert (lee.parent_id, lee.helps) == (ceo.id, eng.id)
        with pytest.raises(ToolError, match="is a leader"):
            await leadership.hire(rt, {"kind": "worker", "title": "X", "description": "", "assists": ceo.id})
        with pytest.raises(ToolError, match="is an assistant themselves"):
            await leadership.hire(rt, {"kind": "worker", "title": "Y", "description": "", "assists": kim.id})
        assert "hire with assists when the boss asked for it or said yes" in prompts.leader_system(org, ceo)
        await org.stop()
    run(go())


async def _piled(tmp_path, tasks=3):
    org, ceo, eng = await _org(tmp_path)
    org.runtimes[eng.id].resume()
    org.runtimes[eng.id].main.cancel()     # it takes nothing off its own queue
    for i in range(tasks):
        org.assign(by=ceo.id, assignee_id=eng.id, title=f"Part {i + 1}", instructions="Do it.")
    return org, ceo, eng


def _told(ceo):
    return [e["text"] for e in ceo.inbox if e["text"].startswith("Work is piling up")]


def test_work_piling_up_tells_the_leader_once(tmp_path):
    async def go():
        org, ceo, eng = await _piled(tmp_path, tasks=6)
        org.check_waiting_work(1_000_000)
        org.check_waiting_work(1_000_899)
        assert not _told(ceo), "not for a brief pile"
        org.check_waiting_work(1_000_900)
        org.check_waiting_work(1_001_000)
        (text,) = _told(ceo)
        assert eng.id in text and "6 tasks have waited for 15 minutes" in text
        assert '"Part 5" and 1 more' in text and '"Part 6"' not in text
        assert "report_to_boss (needs_reply=true)" in text and "Hire only on a yes" in text
        org.save_state()                       # remembered across a restart
        again = Org(org.cfg, root=org.root)
        assert again.load_state() and again.agents[eng.id].assist_told_ts == 1_000_900
        org.check_waiting_work(1_000_900 + 7 * 86400)
        assert len(_told(ceo)) == 2
        await org.stop()
    run(go())


def test_no_hint_when_an_assistant_would_not_help(tmp_path, monkeypatch):
    async def go():
        org, ceo, eng = await _piled(tmp_path)
        clock = [1_000_000]

        def quiet():
            org.check_waiting_work(clock[0])
            org.check_waiting_work(clock[0] + 1000)
            clock[0] += 5000
            return not _told(ceo)

        first = org.tasks[eng.queue[0]]
        first.waiting_for = "the boss"                                  # parked
        assert quiet()
        first.waiting_for = ""
        monkeypatch.setattr(roadmaps, "holds_start", lambda o, t: True)  # a roadmap waits for the boss
        assert quiet()
        monkeypatch.setattr(roadmaps, "holds_start", lambda o, t: False)
        monkeypatch.setattr(plans, "waiting", lambda o, d: True)         # ...or a plan
        assert quiet()
        monkeypatch.setattr(plans, "waiting", lambda o, d: False)
        org.pause(eng.id)
        assert quiet()
        org.runtimes[eng.id].resume()
        org.halted = True
        assert quiet()
        org.halted = False
        most, org.cfg["hiring"]["max_reports"] = org.cfg["hiring"]["max_reports"], len(org.reports(ceo.id))
        assert quiet()
        org.cfg["hiring"]["max_reports"] = most
        monkeypatch.setattr(org, "_over_budget", lambda i: True)
        assert quiet()
        monkeypatch.setattr(org, "_over_budget", lambda i: None)
        org.cfg["limits"]["assist_hint_tasks"] = 0                       # off
        assert quiet()
        org.cfg["limits"]["assist_hint_tasks"] = 3
        kim = _hire(org, "Writer", eng)
        assert quiet()
        org.fire(kim.id, by="human", reason="Done")
        assert not quiet()
        await org.stop()
    run(go())


def test_each_task_has_to_wait_itself(tmp_path):
    async def go():
        org, ceo, eng = await _piled(tmp_path)
        org.check_waiting_work(1_000_000)
        org.check_waiting_work(1_000_899)
        for i in list(eng.queue):                    # those are done, and as many new ones come in
            org.cancel_task(i, by="human", reason="Not needed.")
        for i in range(3):
            org.assign(by=ceo.id, assignee_id=eng.id, title=f"New {i + 1}", instructions="Do it.")
        org.check_waiting_work(1_000_900)
        assert not _told(ceo), "the new ones only just came"
        org.assign(by=ceo.id, assignee_id=eng.id, title="Latest", instructions="Do it.")
        org.check_waiting_work(1_001_800)
        (text,) = _told(ceo)
        assert "3 tasks have waited" in text and "New 3" in text and "Latest" not in text
        await org.stop()
    run(go())
