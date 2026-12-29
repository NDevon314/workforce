"""Parked tasks: work that must wait is neither done nor failed, comes back by itself, and is never forgotten."""
import time

import pytest

from conftest import make_cfg, run

from test_checkins import LOOK, _brief, _call, _finish, choice
from test_checkins import _org as _biz

from workforce import checkins, parked
from workforce.models import Directive
from workforce.org import Org, OrgError


async def _org(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["limits"]["park_remind_s"] = 100
    org = Org(cfg)
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    org.pause(ceo.id)          # tests read its inbox
    workers = []
    for title in ("Painter", "Binder"):
        w = org.hire(kind="worker", tier="local", title=title, specialty="", parent_id=ceo.id, by="human")
        org.pause(w.id)        # tests drive the tasks by hand
        workers.append(w)
    return org, ceo, *workers


def _task(org, ceo, w, title="Paint the kite"):
    t = org.assign(by=ceo.id, assignee_id=w.id, title=title, instructions=title)
    w.queue.remove(t.id)
    org.start_task(t, w)
    return t


def _reminders(ceo):
    return [e for e in ceo.inbox if e["text"].startswith("Reminder")]


@pytest.mark.parametrize("already_done", [True, False])
def test_dependency_completion_in_the_same_clock_tick(tmp_path, monkeypatch, already_done):
    async def go():
        org, ceo, w, other = await _org(tmp_path)
        try:
            first = _task(org, ceo, other, "Cut the paper")
            t = _task(org, ceo, w)
            tick = time.time()
            with monkeypatch.context() as clock:
                clock.setattr(time, "time", lambda: tick)
                if already_done:
                    org.complete(first.id, by=other.id, result="Paper cut.", ok=True)
                org.complete(t.id, by=w.id, result=f"WAITING FOR: {first.id}", ok=False)
                if not already_done:
                    org.complete(first.id, by=other.id, result="Paper cut.", ok=True)
            assert first.updated_ts == t.blocked_ts
            # The information must survive a state round trip as well as the next watchdog tick.
            t = org.tasks[t.id] = type(t)(**t.to_dict())
            assert org.retry_blocked() == ([] if already_done else [t])
            assert t.status == ("blocked" if already_done else "queued")
            assert not org.retry_blocked()
        finally:
            await org.stop()
    run(go())


def test_parked_task_resumes_when_what_it_waits_for_is_done(tmp_path):
    async def go():
        org, ceo, w, other = await _org(tmp_path)
        first = _task(org, ceo, other, "Cut the paper")
        t = _task(org, ceo, w)
        org.complete(t.id, by=w.id, result=f"WAITING FOR: {first.id}\nColours picked.", ok=False)
        assert t.status == "blocked" and t.waiting_for == first.id
        assert (w.tasks_failed, w.tasks_done, w.tasks_blocked) == (0, 0, 0) and w.current_task_id is None
        assert not org.infra_excuse(w, "")
        later = time.time() + 10_000
        assert not org.retry_blocked(later) and not _reminders(ceo), "what it waits for is still being worked on"
        org.complete(first.id, by=other.id, result="Paper cut.", ok=True)
        assert org.retry_blocked() == [t]
        assert t.status == "queued" and not t.waiting_for and "Paper cut." in t.handoff_notes
        await org.stop()
    run(go())


@pytest.mark.parametrize("wait", ["the go-ahead", "tk_000000"])
def test_parked_task_reminds_once_and_the_leader_can_resume_it(tmp_path, wait):
    async def go():
        org, ceo, w, _ = await _org(tmp_path)
        t = _task(org, ceo, w)
        org.complete(t.id, by=w.id, result=f"**WAITING FOR: {wait}**\nNothing yet.", ok=True)
        assert t.status == "blocked" and not any(e["kind"] == "task_done" for e in ceo.inbox)
        if wait == "the go-ahead":
            assert not org.retry_blocked() and not _reminders(ceo), "not straight away"
        for n in (1, 2, 3):
            assert not org.retry_blocked(time.time() + 1000 * n)
        assert len(_reminders(ceo)) == 1 and t.status == "blocked"
        org.reassign(t.id, w.id, by=ceo.id)
        assert t.status == "queued" and not t.waiting_for
        await org.stop()
    run(go())


def test_something_already_done_does_not_resume_it_in_a_loop(tmp_path):
    async def go():
        org, ceo, w, other = await _org(tmp_path)
        first = _task(org, ceo, other, "Cut the paper")
        org.complete(first.id, by=other.id, result="Paper cut.", ok=True)
        t = _task(org, ceo, w)
        first.updated_ts -= 5
        org.complete(t.id, by=w.id, result=f"WAITING FOR: {first.id}", ok=False)
        assert not org.retry_blocked() and t.status == "blocked" and len(_reminders(ceo)) == 1
        await org.stop()
    run(go())


@pytest.mark.parametrize("wait", ["none", "N/A", "nothing.", "no", "-"])
def test_an_empty_waiting_for_does_not_park_finished_work(tmp_path, wait):
    async def go():
        org, ceo, w, _ = await _org(tmp_path)
        t = _task(org, ceo, w)
        org.complete(t.id, by=w.id, result=f"WAITING FOR: {wait}\nKite painted.", ok=True)
        assert t.status == "done" and parked.mark("Kite painted.", wait) == "Kite painted."
        await org.stop()
    run(go())


def test_a_reminded_task_no_longer_counts_as_movement(tmp_path):
    async def go():
        org, ceo, w, _ = await _org(tmp_path)
        d = org.directives["dr_kite"] = Directive("dr_kite", "Make a kite.", ceo.id)
        t = _task(org, ceo, w)
        t.directive_id = d.id
        org.complete(t.id, by=w.id, result="WAITING FOR: a decision", ok=False)
        assert org.directive_moving(d)
        org.retry_blocked(time.time() + 1000)
        assert t.reminded and not org.directive_moving(d)
        await org.stop()
    run(go())


@pytest.mark.parametrize("by", ["human", "comms"])
def test_reminder_goes_to_the_leader_who_can_reassign(tmp_path, by):
    async def go():
        org, ceo, w, _ = await _org(tmp_path)
        by_id = org.comms_agent().id if by == "comms" else by
        t = org.assign(by=by_id, assignee_id=w.id, title="Paint the kite", instructions="Paint", straight=True)
        w.queue.remove(t.id)
        org.start_task(t, w)
        org.complete(t.id, by=w.id, result="WAITING FOR: a decision", ok=False)
        org.retry_blocked(time.time() + 1000)
        assert len(_reminders(ceo)) == 1 and "reassign_task" in _reminders(ceo)[0]["text"]
        org.reassign(t.id, w.id, by=ceo.id)
        assert t.status == "queued"
        await org.stop()
    run(go())


def test_arrived_news_comes_before_old_notes(tmp_path):
    async def go():
        org, ceo, w, other = await _org(tmp_path)
        first = _task(org, ceo, other, "Cut the paper")
        t = _task(org, ceo, w)
        t.handoff_notes = "old " * 2000
        org.complete(t.id, by=w.id, result=f"WAITING FOR: {first.id}", ok=False)
        org.complete(first.id, by=other.id, result="Paper cut.", ok=True)
        org.retry_blocked()
        assert "Paper cut." in t.handoff_notes[:4000]
        await org.stop()
    run(go())


@pytest.mark.parametrize("how", ["reassign", "replace", "fire"])
def test_the_next_person_learns_what_was_parked(tmp_path, how):
    async def go():
        org, ceo, w, other = await _org(tmp_path)
        t = _task(org, ceo, w)
        org.complete(t.id, by=w.id, result="WAITING FOR: a decision\nColours picked.", ok=False)
        if how == "reassign":
            org.reassign(t.id, other.id, by=ceo.id)
        else:
            org.fire(w.id, by="human", reason="moving on", replace=how == "replace")
            if how == "fire":
                org.reassign(t.id, other.id, by=ceo.id)
        assert t.handoff_notes.count("parked, waiting for a decision") == 1 and "Colours picked." in t.handoff_notes[:4000]
        await org.stop()
    run(go())


def test_parked_task_of_a_closed_request_is_cancelled(tmp_path):
    async def go():
        org, ceo, w, other = await _org(tmp_path)
        d = org.directives["dr_kite"] = Directive("dr_kite", "Make a kite.", ceo.id)
        first = _task(org, ceo, other, "Cut the paper")
        t = _task(org, ceo, w)
        t.directive_id = d.id
        org.complete(t.id, by=w.id, result=f"WAITING FOR: {first.id}", ok=False)
        org._close_directive(d)
        org.complete(first.id, by=other.id, result="Paper cut.", ok=True)
        assert not org.retry_blocked() and t.status == "cancelled" and not _reminders(ceo)
        await org.stop()
    run(go())


async def _parked_on_check_in(tmp_path):
    """A worker parked on the question id of a check-in that the boss is still to answer."""
    org, ceo, cos, w = await _biz(tmp_path)
    d, b = await _brief(org, cos)
    r = _finish(org, w, b, by=ceo.id, research_only=True)
    await _call(org, ceo, "check_in", {"choices": [choice()], "news": "Looked.", "based_on": [r.id]})
    q = org.open_questions_from(ceo.id)[0]
    t = org.assign(by=ceo.id, assignee_id=w.id, title="More", instructions="x", directive_id=b.id, research_only=True)
    org.start_task(t, w)
    org.complete(t.id, by=w.id, result=f"WAITING FOR: {q.id}", ok=False)
    return org, ceo, b, q, t


@pytest.mark.parametrize("hold", [True, False])
def test_the_boss_own_words_on_a_check_in_restart_nothing_until_settled(tmp_path, hold):
    async def go():
        org, ceo, b, q, t = await _parked_on_check_in(tmp_path)
        org.answer(q.id, by="human", answer="wait until Monday")
        assert not org.retry_blocked(time.time() + 10_000) and t.status == "blocked" and not t.reminded
        if hold:
            checkins.settle(org, ceo.id, q.id, [], hold=True)
            assert not org.retry_blocked(time.time() + 10_000) and t.status == "blocked"
        else:
            checkins.settle(org, ceo.id, q.id, [{"choice": 1, "decided": "A hanging planter"}])
            assert org.retry_blocked() == [t] and "A hanging planter" in t.handoff_notes
        await org.stop()
    run(go())


def test_a_check_in_replaced_without_a_decision_is_lost(tmp_path):
    async def go():
        org, ceo, b, q, t = await _parked_on_check_in(tmp_path)
        org.answer(q.id, by="human", answer="something else")
        await _call(org, ceo, "check_in", {"choices": [LOOK], "news": "Again.", "stands": [],
                                           "based_on": [next(x.id for x in org.tasks.values() if x.research_only)]})
        assert not org.retry_blocked() and t.status == "blocked" and t.reminded
        await org.stop()
    run(go())


def test_parked_first_research_does_not_jam_a_new_business(tmp_path):
    async def go():
        org, ceo, cos, w = await _biz(tmp_path)
        d, b = await _brief(org, cos)
        ids = []
        for n in range(checkins.FIRST_RESEARCH):
            t = org.assign(by=ceo.id, assignee_id=w.id, title=f"Look {n}", instructions="x", directive_id=b.id,
                           research_only=True)
            org.start_task(t, w)
            org.complete(t.id, by=w.id, result="WAITING FOR: the boss to choose\nRail planters sell most.", ok=True)
            ids.append(t.id)
        with pytest.raises(OrgError, match="Call check_in now"):
            checkins.gate(org, ceo.id, b, True)
        await _call(org, ceo, "check_in", {"choices": [choice()], "news": "Looked.", "based_on": ids})
        await org.stop()
    run(go())


def test_first_research_parked_with_nothing_found_makes_room_for_new_research(tmp_path):
    async def go():
        org, ceo, cos, w = await _biz(tmp_path)
        d, b = await _brief(org, cos)
        look = {"by": ceo.id, "assignee_id": w.id, "instructions": "x", "directive_id": b.id, "research_only": True}
        for n in range(checkins.FIRST_RESEARCH):
            t = org.assign(title=f"Look {n}", **look)
            org.start_task(t, w)
            org.complete(t.id, by=w.id, result="WAITING FOR: the boss to choose", ok=True)
        assert org.assign(title="Look again", **look).open
        await org.stop()
    run(go())


def test_the_leader_hears_what_closing_would_cancel_and_that_it_did(tmp_path):
    async def go():
        org, ceo, w, _ = await _org(tmp_path)
        d = org.directives["dr_kite"] = Directive("dr_kite", "Make a kite.", ceo.id)
        t = _task(org, ceo, w)
        t.directive_id = d.id
        org.complete(t.id, by=w.id, result="WAITING FOR: a decision", ok=False)
        assert t.id in org.stall_note(ceo, d) and "still parked" in org.stall_note(ceo, d)
        org._close_directive(d)
        org.retry_blocked()
        assert t.status == "cancelled" and any(t.id in e["text"] and "not done" in e["text"] for e in ceo.inbox)
        await org.stop()
    run(go())


def test_the_last_editor_named_by_a_finished_task_has_released_them(tmp_path):
    async def go():
        org, ceo, w, other = await _org(tmp_path)
        last = _task(org, ceo, other, "Sew kites/")
        t = _wait_for_files(org, ceo, w, f"the Binder ({last.id}) to release kites/")
        assert not org.retry_blocked()
        last.status = "done"                      # ended before this one was parked, so it's no news that resumes it
        last.updated_ts = t.blocked_ts - 5
        assert org.retry_blocked() == [t]
        await org.stop()
    run(go())


def _wait_for_files(org, ceo, w, wait="the Binder to confirm that `kites/` is released", text="Correct kites/tail.md."):
    t = org.assign(by=ceo.id, assignee_id=w.id, title="Fix the tail", instructions=text)
    w.queue.remove(t.id)
    org.start_task(t, w)
    org.complete(t.id, by=w.id, result=f"WAITING FOR: {wait}\nNothing changed.", ok=False)
    return t


def test_files_nobody_is_using_need_no_release(tmp_path):
    async def go():
        org, ceo, w, other = await _org(tmp_path)
        busy = org.assign(by=ceo.id, assignee_id=other.id, title="Sew", instructions="Write kites/sewing.md")
        t = _wait_for_files(org, ceo, w)
        assert not org.retry_blocked() and t.status == "blocked", "the Binder has work there"
        other.queue.remove(busy.id)
        org.start_task(busy, other)
        assert not org.retry_blocked()
        org.complete(busy.id, by=other.id, result="Sewn.", ok=True)
        assert org.retry_blocked() == [t] and t.status == "queued" and not t.waiting_for
        assert "no other task is using kites/" in t.handoff_notes and not _reminders(ceo)
        w.queue.remove(t.id)
        org.start_task(t, w)
        org.complete(t.id, by=w.id, result="WAITING FOR: the last editor to release kites/\nStill.", ok=False)
        assert not org.retry_blocked() and t.status == "blocked", "told once, never in a loop"
        org.retry_blocked(time.time() + 1000)
        assert len(_reminders(ceo)) == 1
        await org.stop()
    run(go())


def test_two_who_wait_for_the_same_files_go_one_at_a_time(tmp_path):
    async def go():
        org, ceo, w, other = await _org(tmp_path)
        a, b = (_wait_for_files(org, ceo, x, f"the {who} to release {path}", "Correct the tail.")
                for x, who, path in ((w, "Binder", "./kites/"), (other, "Painter", "kites/")))     # named only here
        a.reminded = b.reminded = True                # parked before Workforce could settle this
        assert org.retry_blocked() == [a] and b.status == "blocked"
        org.cancel_task(a.id, by="human", reason="Not needed")
        assert org.retry_blocked() == [b]
        await org.stop()
    run(go())


@pytest.mark.parametrize("wait", ["the boss to release kites/", "the CEO to release kites/ for test runs",
                                  "approval to release kites/", "the new release version of kites/", "the go-ahead", "release of kites/",
                                  "legal sign-off before release of kites/", "the owner's sign-off to release kites/",
                                  "the Binder's review before release of kites/"])
def test_a_permission_is_never_settled_by_workforce(tmp_path, wait):
    async def go():
        org, ceo, w, _ = await _org(tmp_path)
        t = _wait_for_files(org, ceo, w, wait)
        assert not org.retry_blocked() and t.status == "blocked"
        await org.stop()
    run(go())


def test_when_every_job_is_parked_the_leader_is_told_to_decide(tmp_path):
    async def go():
        org, ceo, w, other = await _org(tmp_path)
        org.cfg["limits"]["park_remind_s"] = 7200
        first = _task(org, ceo, other, "Cut the paper")
        t = _task(org, ceo, w)
        org.complete(t.id, by=w.id, result=f"WAITING FOR: {first.id}, then the go-ahead", ok=True)
        told = lambda: [e for e in ceo.inbox if e["text"].startswith("Nobody in the business")]
        def quiet(after=700):
            ceo.inbox[:] = told()
            for e in ceo.inbox:
                e["quiet"] = True
            org.retry_blocked(time.time() + after)
        quiet()
        assert not told(), "someone is still at work"
        org.complete(first.id, by=other.id, result="WAITING FOR: the leader's word", ok=True)
        quiet(60)
        assert not told(), "not straight away"
        quiet()
        assert len(told()) == 1 and all(x.id in told()[0]["text"] for x in (first, t)) and t.reminded and first.reminded
        quiet(9000)
        assert len(told()) == 1 and first.to_dict()["standstill_told"], "once for the same jobs, also after a restart"
        await org.stop()
    run(go())
