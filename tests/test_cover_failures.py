"""Work that failed only because GPT covered for Claude comes back to its leader once Claude is back."""
import time

import pytest
from conftest import run
from test_gpt_backup import LIMIT, _org, world  # noqa: F401  (world is a fixture)

from workforce.models import Question
from workforce import cover_failures, gpt_backup
from workforce.models import Task

SAID = "FAILED: ComfyUI access timed out from the sandbox."


async def _shop(tmp_path):
    org, ceo = await _org(tmp_path)
    for a in list(org.agents.values()):
        org.pause(a.id)
    tier = next(k for k, t in org.cfg["tiers"].items() if t.get("real_provider", t["provider"]) in ("anthropic", "claude_code") and gpt_backup.on_plan(org, k)
                and gpt_backup._stand_in(org, k))
    w = org.hire(kind="worker", tier=tier, title="Painter", specialty="", parent_id=ceo.id, by="human")
    org.pause(w.id)
    return org, ceo, w


def _fail(org, ceo, w, title, result=SAID):
    t = org.assign(by=ceo.id, assignee_id=w.id, title=title, instructions=title)
    w.queue.remove(t.id)
    org.start_task(t, w)
    org.complete(t.id, by=w.id, result=result, ok=False)
    return t


def _told(ceo):
    return [e["text"] for e in ceo.inbox if e["text"].startswith("Claude is back")]


def test_the_leader_hears_once_when_the_limit_is_over(tmp_path, world):  # noqa: F811
    async def go():
        org, ceo, w = await _shop(tmp_path)
        before = _fail(org, ceo, w, "Too hard anyway", "FAILED: no idea")
        gpt_backup.note_limit(org, LIMIT, resets=time.time() + 600)
        t = _fail(org, ceo, w, "Paint the bell")
        own = _fail(org, ceo, w, "Read the list", "FAILED: input CSV contains duplicate rows, validation failed.")
        assert own.under_cover is True
        parked = org.assign(by=ceo.id, assignee_id=w.id, title="Frame it", instructions="Frame")
        org.complete(parked.id, by=w.id, result=f"WAITING FOR: {t.id}", ok=True)
        assert before.under_cover is False and t.status == "failed" and t.under_cover is True
        cover_failures.tick(org, time.time())
        assert not _told(ceo), "Claude isn't back yet"
        world.offset = 100_000
        cover_failures.tick(org, time.time())
        cover_failures.tick(org, time.time())
        text, = _told(ceo)
        assert t.id in text and parked.id in text and before.id not in text and own.id not in text and "timed out" in text
        assert Task(**{k: v for k, v in t.to_dict().items()}).cover_told, "a restart doesn't tell it again"
        await org.stop()
    run(go())


@pytest.mark.parametrize("change,told", [({}, 1), ({"result": "FAILED: no idea"}, 0), ({"under_cover": False}, 0), ({"updated_ts": 1.0}, 0),
                                         ({"status": "done"}, 0)])
def test_failures_from_before_this_was_noted(tmp_path, world, change, told):  # noqa: F811
    async def go():
        org, ceo, w = await _shop(tmp_path)
        t = _fail(org, ceo, w, "Paint the bell")
        t.under_cover = None
        for k, v in change.items():
            setattr(t, k, v)
        org.halted = True
        cover_failures.tick(org, time.time())
        assert not _told(ceo), "a paused business hears nothing"
        org.halted = False
        cover_failures.tick(org, time.time())
        assert len(_told(ceo)) == told
        await org.stop()
    run(go())


def test_a_long_list_comes_in_parts_and_none_is_left_out(tmp_path, world):  # noqa: F811
    async def go():
        org, ceo, w = await _shop(tmp_path)
        gpt_backup.note_limit(org, LIMIT, resets=time.time() + 600)
        all_ = [_fail(org, ceo, w, f"Picture {i}") for i in range(cover_failures.MOST + 3)]
        world.offset = 100_000
        for _ in range(3):
            cover_failures.tick(org, time.time())
        assert len(_told(ceo)) == 1 and sum(t.cover_told for t in all_) == cover_failures.MOST, "the rest after these are read"
        first, = _told(ceo)
        ceo.inbox.clear()
        cover_failures.tick(org, time.time())
        second, = _told(ceo)
        assert all((t.id in first) != (t.id in second) for t in all_)
        ceo.inbox.clear()
        cover_failures.tick(org, time.time())
        assert not _told(ceo)
        await org.stop()
    run(go())


@pytest.mark.parametrize("text", [
    "could not be rendered in the sandbox", "inaccessible from this sandbox",
    "zero speech recognizers in the sandbox", "the sandbox prevented verification of the result",
    "Sandbox DNS restrictions prevented the required live check",
    "an engineer outside the sandbox must run the check", "generate_image is unavailable in this session",
    "Failed to connect to 127.0.0.1 port 8188", "live queue and history remain inaccessible",
])
def test_access_failures_for_cover_and_handback(text):
    assert cover_failures.lacks_access(text)
    assert not cover_failures.lacks_access("FAILED: input CSV contains duplicate rows, validation failed")


def test_whoever_asked_the_boss_about_it_hears_why_too(tmp_path, world):  # noqa: F811
    async def go():
        org, ceo, w = await _shop(tmp_path)
        chief = org.comms_agent()
        old = org.ask(chief.id, "What colour is the sign?", "human")
        old.ts -= 5000
        gpt_backup.note_limit(org, LIMIT, resets=time.time() + 600)
        _fail(org, ceo, w, "Paint the bell")
        q = org.ask(chief.id, "Who supports the picture queue?", "human")
        world.offset = 100_000
        for _ in range(3):
            cover_failures.tick(org, time.time())
        text, = _told(chief)
        assert q.id in text and old.id not in text and "withdraw_question" in text and len(_told(ceo)) == 1
        assert q.status == "open", "whoever asked decides"
        later = org.ask(chief.id, "Which bell do you like?", "human")
        later.ts += cover_failures.ASKED_S + 60
        chief.inbox.clear()
        cover_failures.tick(org, time.time())
        assert not _told(chief), "once per question, and not about a later one"
        await org.stop()
    run(go())


def test_a_question_from_before_an_update_is_explained_too(tmp_path, world):  # noqa: F811
    """The version before told only the leaders."""
    async def go():
        org, ceo, w = await _shop(tmp_path)
        chief = org.comms_agent()
        gpt_backup.note_limit(org, LIMIT, resets=time.time() + 600)
        t = _fail(org, ceo, w, "Paint the bell")
        q = org.ask(chief.id, "Who supports the picture queue?", "human")
        t.cover_told = True
        world.offset = 100_000
        for _ in range(3):
            cover_failures.tick(org, time.time())
        assert len(_told(chief)) == 1 and q.id in _told(chief)[0] and not _told(ceo)
        assert Question(**{**q.to_saved()}).cover_told
        await org.stop()
    run(go())
