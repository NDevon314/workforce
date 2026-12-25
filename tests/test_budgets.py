"""Budgets that stop spending: 80% warning, pause and ask at 100%, one-tap answers, period resets, old state."""
import asyncio
import json
import time

from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for

from workforce import budgets
from workforce.models import PAUSED
from workforce.org import Org, OrgError
from workforce.server import create_app


async def _team(tmp_path, **cfg_over):
    cfg = make_cfg(tmp_path)
    cfg["limits"].update(cfg_over)
    org = Org(cfg)
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    w = org.hire(kind="worker", tier="junior", title="Writer", specialty="writes", parent_id=ceo.id, by="human")
    return org, ceo, w


def _alerts(org, word):
    return [f for f in org.feed if f.kind == "alert" and word in f.text]


def _budget_question(org):
    return next(q for q in org.questions.values() if q.to_id == "human" and "reached its budget" in q.text)


def test_80_percent_alert_happens_once_and_reaches_the_briefing(tmp_path):
    async def go():
        org, ceo, w = await _team(tmp_path)
        org.set_budget(ceo.id, 1000, period="week")
        org.add_usage(w, 400, 400, paid=True)          # 80%, spent by someone in the team
        assert len(_alerts(org, "BUDGET 80%")) == 1
        org.add_usage(w, 50, 0, paid=True)
        org.add_usage(ceo, 50, 0, paid=True)            # 90%
        assert len(_alerts(org, "BUDGET 80%")) == 1, "warned once per period"
        assert any(ev["kind"] == "alert" and "80%" in ev["text"] for ev in ceo.inbox), "the leader is told"
        from workforce import prompts
        brief = prompts.briefing(org, ceo, [])
        assert "## Budgets" in brief and "900 of 1,000 tokens (weekly budget)" in brief
        assert not any(org.runtimes[a].paused for a in (ceo.id, w.id))
        await org.stop()
    run(go())


def test_100_percent_pauses_the_team_and_asks_the_boss(tmp_path):
    async def go():
        org, ceo, w = await _team(tmp_path)
        cos = org.comms_agent()
        org.set_budget(ceo.id, 1000, period="day")
        org.add_usage(w, 700, 400, paid=True)
        assert org.runtimes[ceo.id].paused and org.runtimes[w.id].paused
        assert ceo.status == PAUSED and w.status == PAUSED
        assert not org.runtimes[cos.id].paused, "outside the team: keeps working"
        assert _alerts(org, "BUDGET REACHED")
        q = _budget_question(org)
        assert q.status == "open" and "A) Raise the budget by 50% and resume" in q.text
        assert "B) Raise it by 100% and resume" in q.text and "C) Keep paused" in q.text
        assert any(f.kind == "question" and f.question_id == q.id for f in org.feed)
        # new work waits instead of failing, and hiring into the team is blocked
        t = org.assign(by="human", assignee_id=w.id, title="Draft", instructions="Write a draft")
        import asyncio
        await asyncio.sleep(0.3)
        assert t.open, "queued work waits for the budget"
        try:
            org.hire(kind="worker", tier="junior", title="X", specialty="", parent_id=ceo.id, by=ceo.id)
            assert False, "hiring should be frozen"
        except OrgError as e:
            assert "budget" in str(e)
        # more spend from a call already in flight doesn't ask twice
        org.add_usage(w, 10, 10, paid=True)
        assert len([x for x in org.questions.values() if "reached its budget" in x.text]) == 1
        # a replacement joining the stopped team waits too, and resumes with it
        org.fire(w.id, by="human", reason="test", replace=True)
        repl = org.agents[org.agents[w.id].replaced_by]
        assert org.runtimes[repl.id].paused and repl.id in ceo.budget_state["paused"]
        org.answer(_budget_question(org).id, by="human", answer="B: Raise it by 100% and resume")
        assert not org.runtimes[repl.id].paused and ceo.token_budget == 2000
        await org.stop()
    run(go())


def test_answer_a_raises_by_half_and_resumes(tmp_path):
    async def go():
        org, ceo, w = await _team(tmp_path)
        org.set_budget(ceo.id, 1000, period="week")
        org.add_usage(w, 600, 400, paid=True)
        q = _budget_question(org)
        org.answer(q.id, by="human", answer="A: Raise the budget by 50% and resume")
        assert ceo.token_budget == 1500 and ceo.budget_period == "week"
        assert not org.runtimes[ceo.id].paused and not org.runtimes[w.id].paused
        assert not ceo.budget_state["tripped"] and q.status == "answered"
        assert not any(ev.get("ref") == q.id for ev in ceo.inbox), "the answer is applied, not sent to an agent"
        # B doubles; C keeps paused
        org.add_usage(w, 500, 0, paid=True)
        q2 = next(x for x in org.questions.values() if x.status == "open" and "reached its budget" in x.text)
        org.answer(q2.id, by="human", answer="B")
        assert ceo.token_budget == 3000 and not org.runtimes[w.id].paused
        org.add_usage(w, 1500, 0, paid=True)
        q3 = next(x for x in org.questions.values() if x.status == "open" and "reached its budget" in x.text)
        org.answer(q3.id, by="human", answer="C: Keep paused")
        assert ceo.token_budget == 3000 and org.runtimes[w.id].paused
        await org.stop()
    run(go())


def test_an_unclear_answer_asks_again_instead_of_leaving_them_paused(tmp_path):
    async def go():
        org, ceo, w = await _team(tmp_path)
        org.set_budget(ceo.id, 1000, period="week")
        org.add_usage(w, 600, 400, paid=True)
        first = _budget_question(org)
        org.answer(first.id, by="human", answer="Yes, raise it and carry on")
        q = next(x for x in org.questions.values() if x.status == "open")
        assert q.id != first.id and "Yes, raise it and carry on" in q.text and "A) Raise the budget by 50%" in q.text
        assert org.runtimes[w.id].paused and ceo.token_budget == 1000, "nothing is guessed"
        org.answer(q.id, by="human", answer="A")
        assert ceo.token_budget == 1500 and not org.runtimes[w.id].paused
        await org.stop()
    run(go())


def test_period_reset_resumes_only_what_the_budget_paused(tmp_path):
    async def go():
        org, ceo, w = await _team(tmp_path)
        w2 = org.hire(kind="worker", tier="junior", title="Editor", specialty="edits", parent_id=ceo.id, by="human")
        org.pause(w2.id)                                   # the boss paused this one
        org.set_budget(ceo.id, 1000, period="day")
        org.add_usage(w, 600, 500, paid=True)
        assert org.runtimes[w.id].paused and org.runtimes[ceo.id].paused
        assert w2.id not in ceo.budget_state["paused"]
        q = _budget_question(org)
        budgets.tick(org, now=time.time() + 86400 + 60)    # tomorrow
        assert ceo.budget_state["tokens"] == 0 and not ceo.budget_state["tripped"]
        assert not org.runtimes[w.id].paused and not org.runtimes[ceo.id].paused
        assert org.runtimes[w2.id].paused, "the boss's pause stays"
        assert org.questions[q.id].status == "cancelled", "the question goes away"
        assert any("budget starts again at zero" in f.text for f in org.feed)
        await org.stop()
    run(go())


def test_company_budget_pauses_everyone(tmp_path):
    async def go():
        org, ceo, w = await _team(tmp_path)
        org.set_budget(None, 500, period="month")
        org.add_usage(w, 300, 300, paid=True)
        assert all(org.runtimes[a.id].paused for a in org.agents.values() if a.alive)
        assert org.settings()["company_budget"]["tripped"]
        org.set_budget(None, 5000)                           # raised by hand in the dashboard: resumes, question goes
        assert not any(org.runtimes[a.id].paused for a in org.agents.values() if a.alive)
        assert all(q.status != "open" for q in org.questions.values() if "reached its budget" in q.text)
        await org.stop()
    run(go())


def test_local_tokens_are_free_by_default(tmp_path):
    async def go():
        org, ceo, w = await _team(tmp_path)
        org.set_budget(ceo.id, 1000)
        org.add_usage(w, 5000, 5000, paid=False)            # a local Ollama brain
        assert ceo.budget_state["tokens"] == 0 and not org.runtimes[w.id].paused
        org.cfg["limits"]["budget_counts_local"] = True
        org.add_usage(w, 600, 600, paid=False)
        assert ceo.budget_state["tokens"] == 1200 and org.runtimes[w.id].paused
        await org.stop()
    run(go())


def test_old_saved_team_budget_loads(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path)
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        ceo.tokens_in, ceo.tokens_out = 1600, 300           # past the old lifetime cap, local tokens included
        await org.stop()
        path = org.meta / "state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("company_budget", None)
        for a in data["agents"]:                            # as saved before periods existed
            for k in ("budget_cost_usd", "budget_period", "budget_state"):
                a.pop(k, None)
            if a["id"] == ceo.id:
                a["token_budget"], a["budget_alerted"] = 1000, True
        path.write_text(json.dumps(data), encoding="utf-8")

        org2 = Org(cfg)
        await org2.start()
        c2 = org2.agents[ceo.id]
        # Old totals mixed local and paid tokens: the paid-only count starts at zero instead of at 1,900.
        assert c2.budget_period == "total" and c2.budget_state["tokens"] == 0 and not c2.budget_state["warned"]
        assert not c2.budget_alerted and org2.company_budget == {}
        org2.add_usage(c2, 100, 50, paid=True)              # the first call after the upgrade doesn't stop the team
        assert not org2.runtimes[c2.id].paused
        org2.add_usage(c2, 600, 300, paid=True)             # 1,050 paid tokens: past the cap, now it stops
        assert org2.runtimes[c2.id].paused and _budget_question(org2)
        await org2.stop()
    run(go())


def test_budget_api(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    with TestClient(create_app(cfg)) as c:
        org = c.app.state.companies.active_orgs()[0]
        ceo = org.top_leaders()[0]
        r = c.post(f"/api/agents/{ceo.id}/budget", json={"tokens": 2000, "period": "week", "cost_usd": 1.5})
        assert r.status_code == 200 and r.json()["budget"]["period"] == "week"
        assert ceo.token_budget == 2000 and ceo.budget_cost_usd == 1.5
        assert c.post(f"/api/agents/{ceo.id}/budget", json={"tokens": 5, "period": "fortnight"}).status_code == 400
        r = c.post("/api/budget", json={"tokens": 9000, "period": "month"})
        assert r.json()["budget"]["tokens"] == 9000
        assert c.get("/api/state").json()["settings"]["company_budget"]["period"] == "month"


FAKE_SLOW_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys, time
mark = os.environ["FAKE_MARK"]
if os.path.exists(mark):            # the second run, after the budget was raised
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done", "total_cost_usd": 0}), flush=True)
    sys.exit(0)
open(mark, "w").write("1")
print(json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": 400, "output_tokens": 200}, "content": []}}), flush=True)
time.sleep(4)
open(mark + ".late", "w").write("still running")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "late", "total_cost_usd": 0}), flush=True)
'''


def test_budget_stop_kills_a_claude_code_run_and_requeues_its_task(tmp_path, monkeypatch):
    from conftest import fake_program
    mark = tmp_path / "mark"
    monkeypatch.setenv("FAKE_MARK", str(mark))

    async def go():
        cfg = make_cfg(tmp_path)
        cfg["tiers"]["coder"]["provider"] = "claude_code"
        cfg["claude_code"]["bin"] = fake_program(tmp_path / "claude", FAKE_SLOW_CLAUDE)
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="coder", title="Engineer", specialty="", parent_id=ceo.id, by="human")
        org.set_budget(w.id, 500)
        t0 = time.time()
        t = org.assign(by="human", assignee_id=w.id, title="Build", instructions="Build it.")
        rt = org.runtimes[w.id]
        assert await wait_for(lambda: rt.paused and t.status == "queued", timeout=15), (t.status, rt.paused)
        assert t.open and t.status != "failed" and w.tasks_failed == 0 and w.queue[0] == t.id
        assert await wait_for(lambda: rt._proc is None or rt._proc.returncode is not None, timeout=15), "the subprocess was killed"
        assert "stopped partway" in t.handoff_notes
        assert any("Stopped 1 run(s) in progress" in f.text for f in _alerts(org, "BUDGET REACHED"))
        org.answer(_budget_question(org).id, by="human", answer="B")
        assert await wait_for(lambda: t.status == "done", timeout=15), t.status
        assert t.result == "done"
        await asyncio.sleep(max(0.0, t0 + 5 - time.time()))
        assert not (tmp_path / "mark.late").exists(), "the first run didn't keep going"
        await org.stop()
    run(go())


def test_firing_a_budget_owner_without_a_replacement_releases_their_team(tmp_path):
    async def go():
        org, ceo, w = await _team(tmp_path)
        lead = org.hire(kind="leader", tier="manager", title="Lead", specialty="", parent_id=ceo.id, by="human")
        w.parent_id = lead.id
        org.set_budget(lead.id, 1000)
        org.add_usage(w, 700, 400, paid=True)
        assert org.runtimes[w.id].paused and org.runtimes[lead.id].paused
        q = _budget_question(org)
        org.fire(lead.id, by="human", reason="restructure", replace=False)
        assert w.parent_id == ceo.id and not org.runtimes[w.id].paused, "nobody stays paused by a budget that's gone"
        assert org.questions[q.id].status == "cancelled", "its question to the boss is withdrawn"
        assert not lead.budget_state and not lead.token_budget
        assert any("budget ended with them" in f.text for f in org.feed)
        await org.stop()
    run(go())


def test_only_a_plain_choice_changes_a_budget():
    for said, key in {"A": "A", "b.": "B", "C: Keep paused": "C", "50%": "A", "Raise it by 100%": "B", "double it": "B",
                      "Yes, raise it by 50 percent": "A", "keep them paused": "C", "B: Raise it by 100% and resume": "B"}.items():
        assert budgets.parse_choice(said) == key, said
    for said in ("Don't raise it by 100%", "No, 50% is too much", "A bit more thought first, nothing yet", "raise to 2,500,000",
                 "Yes, raise it and carry on", "A or B?", ""):
        assert budgets.parse_choice(said) is None, said
