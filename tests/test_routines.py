"""Routines: recurring tasks on a schedule (parse, next_run, the due check, tools, API, persistence)."""
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import prompts, routines
from workforce.org import Org, OrgError
from workforce.routines import ScheduleError, next_run, normalize
from workforce.tools import ToolError


def ts(y, mo, d, h=0, mi=0):
    return datetime(y, mo, d, h, mi).timestamp()


# ---------------------------------------------------------------- parsing and next_run (pure)
@pytest.mark.parametrize("text,want", [
    ("daily 09:00", "daily 09:00"), ("Daily 9:00", "daily 09:00"), ("every day at 7", "daily 07:00"),
    ("weekdays 08:30", "weekdays 08:30"), ("every weekday at 8:30", "weekdays 08:30"),
    ("weekly mon 10:00", "weekly mon 10:00"), ("weekly Friday 17:45", "weekly fri 17:45"),
    ("every monday at 9:00", "weekly mon 09:00"), ("every 4 hours", "every 4 hours"), ("every hour", "every 1 hour"),
    ("every 30 minutes", "every 30 minutes"), ("every 15 min", "every 15 minutes"), ("every 90 minutes", "every 90 minutes"),
    ("every 120 minutes", "every 2 hours"),
])
def test_schedules_are_read_and_normalised(text, want):
    assert normalize(text) == want


@pytest.mark.parametrize("bad", ["", "sometimes", "daily", "daily 25:00", "daily 9:61", "weekly funday 9:00",
                                 "every 10 minutes", "every 0 hours", "hourly-ish", "cron * * * * *"])
def test_bad_schedules_are_refused_with_examples(bad):
    with pytest.raises(ScheduleError):
        normalize(bad)
    with pytest.raises(OrgError):         # ScheduleError is an OrgError, so tools and the API report it plainly
        normalize(bad)


def test_next_run_daily_and_weekdays():
    # 2026-12-18 is a Friday
    assert next_run("daily 09:00", ts(2026, 12, 18, 8, 0)) == ts(2026, 12, 18, 9, 0)
    assert next_run("daily 09:00", ts(2026, 12, 18, 9, 0)) == ts(2026, 12, 19, 9, 0), "strictly after"
    assert next_run("daily 09:00", ts(2026, 12, 31, 10, 0)) == ts(2027, 1, 1, 9, 0)
    assert next_run("weekdays 09:00", ts(2026, 12, 18, 8, 0)) == ts(2026, 12, 18, 9, 0)
    assert next_run("weekdays 09:00", ts(2026, 12, 18, 10, 0)) == ts(2026, 12, 21, 9, 0), "Friday after 9 -> Monday"
    assert next_run("weekdays 09:00", ts(2026, 12, 19, 12, 0)) == ts(2026, 12, 21, 9, 0), "Saturday -> Monday"


def test_next_run_weekly_and_every():
    assert next_run("weekly mon 10:00", ts(2026, 12, 18, 12, 0)) == ts(2026, 12, 21, 10, 0)
    assert next_run("weekly fri 10:00", ts(2026, 12, 18, 9, 0)) == ts(2026, 12, 18, 10, 0)
    assert next_run("weekly fri 10:00", ts(2026, 12, 18, 10, 0)) == ts(2026, 12, 25, 10, 0)
    assert next_run("every 4 hours", 1000.0) == 1000.0 + 4 * 3600
    assert next_run("every 15 minutes", 1000.0) == 1000.0 + 900


# ---------------------------------------------------------------- the org
async def _org(tmp_path):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    org.runtimes[ceo.id].pause()        # keep the CEO from taking turns during the test
    return org, ceo


async def _call(org, agent, tool, args):
    rt = org.runtimes[agent.id]
    return await rt.tools[tool].handler(rt, args)


def _worker(org, boss, title="Writer"):
    w = org.hire(kind="worker", tier="junior", title=title, specialty="", parent_id=boss.id, by="human")
    org.runtimes[w.id].stop()           # nobody works on it, so its tasks stay open (but they aren't paused)
    return w


def test_due_routine_gives_out_a_task_and_skips_while_open(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        w = _worker(org, ceo)
        r = routines.create(org, by=ceo.id, title="Daily summary", brief="Summarise yesterday.", assignee_id=w.id,
                            schedule="every 1 hour")
        t0 = r.next_ts
        assert routines.tick(org, t0 - 1) == [], "not due yet"
        [t] = routines.tick(org, t0 + 5)
        assert t.assigned_by == ceo.id and t.assignee_id == w.id and t.title == "Daily summary"
        assert "Summarise yesterday." in t.instructions and r.id in t.instructions
        assert r.last_task_id == t.id and r.runs == 1 and r.next_ts == t0 + 3600, "keeps its cadence"
        assert any("gave" in f.text and t.id in f.text for f in org.feed)
        # due again, but the last run is still open: skipped, said once
        assert routines.tick(org, t0 + 3600 + 5) == []
        assert routines.tick(org, t0 + 7200 + 5) == []
        skipped = [f for f in org.feed if "skipped a run" in f.text]
        assert len(skipped) == 1 and t.id in skipped[0].text and r.skips == 2
        org.complete(t.id, by=w.id, result="done", ok=True)
        [t2] = routines.tick(org, t0 + 3 * 3600 + 5)
        assert t2.id != t.id and r.runs == 2
        await org.stop()
    run(go())


def test_missed_runs_are_skipped_not_caught_up(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        w = _worker(org, ceo)
        r = routines.create(org, by="human", title="Check", brief="Check things.", assignee_id=w.id, schedule="daily 09:00")
        due = r.next_ts
        assert routines.tick(org, due + 3 * 86400) == [], "Workforce was off for days: no burst of old runs"
        assert r.next_ts > due + 3 * 86400 and r.runs == 0
        await org.stop()
    run(go())


def test_paused_and_fired_assignees(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        w = _worker(org, ceo)
        r = routines.create(org, by="human", title="Check", brief="Check things.", assignee_id=w.id, schedule="every 1 hour")
        org.runtimes[w.id].paused = True
        assert routines.tick(org, r.next_ts + 1) == []
        assert any("is paused" in f.text for f in org.feed)
        with pytest.raises(OrgError, match="paused"):
            routines.run_now(org, r.id, by="human")
        org.runtimes[w.id].paused = False
        # fired with a replacement: the routine follows the replacement
        _, repl = org.fire(w.id, by="human", reason="test", replace=True)
        [t] = routines.tick(org, r.next_ts + 1)
        assert t.assignee_id == repl.id and r.assignee_id == repl.id
        org.complete(t.id, by=repl.id, result="ok", ok=True)
        # fired with nobody taking over: the routine turns itself off and says so
        org.fire(repl.id, by="human", reason="test", replace=False)
        assert routines.tick(org, r.next_ts + 1) == []
        assert not r.enabled and any(f.kind == "alert" and "nobody took over" in f.text for f in org.feed)
        await org.stop()
    run(go())


def test_leader_tools(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        lead = org.hire(kind="leader", tier="manager", title="Head of Ops", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[lead.id].pause()
        w = _worker(org, lead)
        out = await _call(org, ceo, "create_routine", {"title": "Weekly report", "brief": "Write the weekly report.",
                                                       "agent_id": w.id, "schedule": "weekly mon 9:00"})
        assert "weekly mon 09:00" in out, "anyone in the subtree, not just direct reports"
        [r] = org.routines.values()
        assert r.created_by == ceo.id
        with pytest.raises(ToolError, match="already has the routine"):
            await _call(org, ceo, "create_routine", {"title": "weekly report", "brief": "again", "agent_id": w.id,
                                                     "schedule": "daily 9:00"})
        with pytest.raises(ToolError, match="Can't read the schedule"):
            await _call(org, ceo, "create_routine", {"title": "X", "brief": "x", "agent_id": w.id, "schedule": "often"})
        with pytest.raises(ToolError, match="not in your organization"):
            await _call(org, lead, "create_routine", {"title": "X", "brief": "x", "agent_id": ceo.id, "schedule": "daily 9:00"})
        assert r.id in await _call(org, ceo, "list_routines", {})
        assert r.id in await _call(org, lead, "list_routines", {}), "the assignee is in their team"
        assert "Your routines" in prompts.briefing(org, ceo, []) and r.id in prompts.briefing(org, ceo, [])
        assert "create_routine" in prompts.leader_system(org, ceo)
        outsider = org.hire(kind="leader", tier="manager", title="Head of Art", specialty="", parent_id=ceo.id, by="human")
        org.runtimes[outsider.id].pause()
        with pytest.raises(ToolError, match="isn't yours"):
            await _call(org, outsider, "cancel_routine", {"routine_id": r.id, "reason": "no"})
        assert "Cancelled" in await _call(org, ceo, "cancel_routine", {"routine_id": r.id, "reason": "done"})
        assert not org.routines
        await org.stop()
    run(go())


def test_routines_survive_a_restart(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        w = _worker(org, ceo)
        r = routines.create(org, by=ceo.id, title="Check", brief="Check.", assignee_id=w.id, schedule="weekdays 08:30")
        await org.stop()
        org2 = Org(make_cfg(tmp_path))
        await org2.start(load=True)
        r2 = org2.routines[r.id]
        assert (r2.title, r2.schedule, r2.created_by, r2.next_ts) == ("Check", "weekdays 08:30", ceo.id, r.next_ts)
        assert org2.snapshot()["routines"][0]["id"] == r.id
        await org2.stop()
    run(go())


def test_the_loop_starts_and_stops_with_the_org(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(routines, "CHECK_S", 0.01)
    monkeypatch.setattr(routines, "tick", lambda org, now=None: calls.append(1) or [])

    async def go():
        import asyncio
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        for _ in range(200):             # a busy computer may need a while
            if calls:
                break
            await asyncio.sleep(0.05)
        assert calls, "the org checks routines in the background"
        await org.stop()
        n = len(calls)
        await asyncio.sleep(0.05)
        assert len(calls) == n, "and stops checking when the org stops"
    run(go())


# ---------------------------------------------------------------- API
def test_api(tmp_path):
    from workforce.server import create_app
    cfg = make_cfg(tmp_path)
    with TestClient(create_app(cfg)) as c:
        org = c.app.state.org
        ceo = org.top_leaders()[0]
        c.portal.call(org.runtimes[ceo.id].pause)
        w = c.portal.call(_worker, org, ceo)      # on the app's event loop, where its runtime lives
        assert c.get("/api/routines").json()["routines"] == []
        r = c.post("/api/routines", json={"title": "Daily", "brief": "Do it.", "assignee_id": w.id, "schedule": "daily 7:05"})
        assert r.status_code == 200, r.text
        rid = r.json()["id"]
        assert r.json()["schedule"] == "daily 07:05" and r.json()["created_by"] == "human"
        bad = c.post("/api/routines", json={"title": "X", "brief": "x", "assignee_id": w.id, "schedule": "whenever"})
        assert bad.status_code == 400 and "Can't read the schedule" in bad.json()["detail"]
        assert c.post("/api/routines", json={"title": "X", "brief": "x", "assignee_id": w.id, "schedule": "daily 9:00"},
                      headers={"Origin": "https://evil.example"}).status_code == 403
        p = c.patch(f"/api/routines/{rid}", json={"enabled": False, "schedule": "every 2 hours"})
        assert p.json()["enabled"] is False and p.json()["schedule"] == "every 2 hours"
        run_ = c.post(f"/api/routines/{rid}/run")
        assert run_.status_code == 200 and run_.json()["assignee_id"] == w.id and run_.json()["assigned_by"] == "human"
        again = c.post(f"/api/routines/{rid}/run")
        assert again.status_code == 400 and "still open" in again.json()["detail"]
        assert c.get("/api/state").json()["routines"][0]["last_task_id"] == run_.json()["id"]
        assert c.delete(f"/api/routines/{rid}").json() == {"ok": True}
        assert c.delete(f"/api/routines/{rid}").status_code == 404
        assert c.get("/api/routines").json()["routines"] == []
