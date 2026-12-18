"""Lesson version history (lesson_history.py): versions for every change, the 30-version cap, migration of old saves,
revert (also of a merged-away lesson), pinning, the 7-day hold after a revert, the API with word diffs, the feed line,
persistence across a restart, and atomic writes."""
import json
import os
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import lesson_history as lh
from workforce import memory
from workforce.org import Org, OrgError
from test_memory import FakeBrain


async def _org(tmp_path, monkeypatch=None, brain=None):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False)
    for rt in org.runtimes.values():      # nobody acts on their own during these tests
        rt.pause()
    if monkeypatch is not None:
        monkeypatch.setattr(memory, "local_brain", lambda o: brain or FakeBrain())
    return org, org.top_leaders()[0]


def _versions(org, lesson_id):
    return lh.view(org, lesson_id)["versions"]


def _audit(org):
    path = org.meta / "audit.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _seed(org, ceo):
    a = org.record_lesson(ceo.id, "covers", "Outline first, then fill in: it halves rework.")
    b = org.record_lesson("human", "covers", "OUTLINE FIRST, then fill in. Saves a redo.")
    c = org.record_lesson("human", "printing", "Export at 300 dpi for print.")
    return a, b, c


def test_versions_for_create_edit_merge_retire_and_revert(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, monkeypatch)
        a, b, c = _seed(org, ceo)
        v = _versions(org, a["id"])
        assert [(x["v"], x["action"], x["by"]) for x in v] == [(1, "create", ceo.id)]
        assert v[0]["text"] == a["text"] and v[0]["triggers"] == [] and v[0]["diff"] is None

        lh.edit(org, c["id"], text="Export at 300 dpi for print, in CMYK.", why="printer asked")
        org.set_lesson_triggers(c["id"], "print, pdf")
        v = _versions(org, c["id"])
        assert [(x["action"], x["by"]) for x in v] == [("create", "human"), ("edit", "human"), ("edit", "human")]
        assert v[1]["why"] == "printer asked" and v[2]["triggers"] == ["print", "pdf"]
        assert v[2]["triggers_added"] == ["print", "pdf"] and v[2]["why"] == "Trigger words changed."
        lh.edit(org, c["id"], text="Export at 300 dpi for print, in CMYK.")       # no change: no version
        assert len(_versions(org, c["id"])) == 3

        await memory.consolidate(org)
        merged = next(l for l in org.lessons if l.get("sources"))
        mv = _versions(org, merged["id"])
        assert [(x["action"], x["by"]) for x in mv] == [("merge", "consolidation")]
        assert set(mv[0]["merged_from"]) == {a["id"], b["id"]}
        av = lh.view(org, a["id"])
        assert not av["live"] and av["successor"] == merged["id"] and av["successor_live"]
        assert [x["action"] for x in av["versions"]] == ["create", "merged_into"]
        assert av["versions"][-1]["by_name"] == "memory clean-up"

        org.retire_lesson(c["id"], by="human", reason="printer changed")
        cv = _versions(org, c["id"])
        assert cv[-1]["action"] == "retire" and cv[-1]["why"] == "printer changed"
        assert lh.view(org, c["id"])["status"] == "retired"

        out = lh.revert(org, c["id"], 2)                   # a retired lesson comes back too
        assert out["restored"] and out["v"] == 5
        cv = _versions(org, c["id"])
        assert (cv[-1]["action"], cv[-1]["reverted_to"]) == ("revert", 2)
        assert c["id"] not in org.retired_lessons and lh.live(org, c["id"])["text"] == "Export at 300 dpi for print, in CMYK."
        assert "triggers" not in lh.live(org, c["id"]), "v2 had no trigger words"
        acts = [(e["action"], e["entity"]["name"]) for e in _audit(org) if e["action"].startswith("lesson_")]
        assert ("lesson_revert", "[printing] Export at 300 dpi for print, in CMYK.") in acts
        assert any(x[0] == "lesson_edit" for x in acts) and any(x[0] == "lesson_retire" for x in acts)
        await org.stop()
    run(go())


def test_revert_restores_text_and_brings_back_a_merged_away_lesson(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, monkeypatch)
        a, b, c = _seed(org, ceo)
        lh.edit(org, c["id"], text="Export at 600 dpi.", triggers=["print"])
        with pytest.raises(OrgError, match="no version 9"):
            lh.revert(org, c["id"], 9)
        out = lh.revert(org, c["id"], 1)
        assert not out["restored"] and lh.live(org, c["id"])["text"] == "Export at 300 dpi for print."
        assert "triggers" not in lh.live(org, c["id"])
        assert [x["action"] for x in _versions(org, c["id"])] == ["create", "edit", "revert"]
        with pytest.raises(OrgError, match="already says"):
            lh.revert(org, c["id"], 1)
        assert lh.held(org, c["id"])

        await memory.consolidate(org)
        merged = next(l for l in org.lessons if l.get("sources"))
        assert lh.live(org, a["id"]) is None
        out = lh.revert(org, a["id"], 1)                   # bring the merged-away lesson back
        back = lh.live(org, a["id"])
        assert out["restored"] and back["text"] == a["text"] and back["author_id"] == ceo.id
        assert lh.live(org, merged["id"]) is not None, "only that one lesson changes: the merge result stays"
        view = lh.view(org, a["id"])
        assert view["live"] and view["successor"] is None and view["held_until"] > time.time() + 6 * 86400
        assert "Outline first, then fill in: it halves rework." in (org.root / "PLAYBOOK.md").read_text(encoding="utf-8")
        await org.stop()
    run(go())


def test_pinned_and_recently_reverted_lessons_are_never_merged(tmp_path, monkeypatch):
    async def go():
        brain = FakeBrain()
        org, ceo = await _org(tmp_path, monkeypatch, brain)
        a = org.record_lesson(ceo.id, "covers", "Outline first, then fill in: it halves rework.")
        b = org.record_lesson("human", "covers", "OUTLINE FIRST, then fill in. Saves a redo.")
        lh.pin(org, a["id"], True)
        assert lh.live(org, a["id"])["pinned"] and lh.protected(org, a)
        summary = await memory.consolidate(org)
        assert "nothing to change" in summary and brain.calls == [], "a pinned lesson isn't even sent to the model"
        assert {l["id"] for l in org.lessons} == {a["id"], b["id"]}
        assert _audit(org)[-1]["action"] == "lesson_pin"

        lh.pin(org, a["id"], False)
        lh.edit(org, b["id"], text="Outline first, then fill in. Saves a redo!")
        lh.revert(org, b["id"], 1)                         # reverted just now: held for 7 days
        summary = await memory.consolidate(org)
        assert "nothing to change" in summary and {l["id"] for l in org.lessons} == {a["id"], b["id"]}

        org.reverted_lessons[b["id"]] = time.time() - 8 * 86400   # a week later it may be merged again
        await memory.consolidate(org)
        assert len(org.lessons) == 1 and org.lessons[0].get("sources")
        # The boss had reverted b: one feed line names it and links to its history; a was never touched by the boss.
        notes = [f for f in org.feed if f.lesson_id]
        assert [f.lesson_id for f in notes] == [b["id"]]
        assert "a lesson you reverted" in notes[0].text and "history" in notes[0].text
        await org.stop()
    run(go())


def test_an_edit_while_the_model_works_wins(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, monkeypatch)
        a, b, c = _seed(org, ceo)
        real = memory.consolidate_lessons

        async def edit_meanwhile(o, brain, auto):
            out = await real(o, brain, auto)
            lh.edit(o, a["id"], text="Outline first. The boss's own words.")
            return out
        monkeypatch.setattr(memory, "consolidate_lessons", edit_meanwhile)
        await memory.consolidate(org)
        assert [l["id"] for l in org.lessons] == [a["id"], b["id"], c["id"]]
        assert lh.live(org, a["id"])["text"] == "Outline first. The boss's own words."
        await org.stop()
    run(go())


def test_cap_keeps_the_first_and_newest_versions(tmp_path):
    async def go():
        org, _ = await _org(tmp_path)
        l = org.record_lesson("human", "t", "Version 1.")
        for i in range(2, 41):
            lh.edit(org, l["id"], text=f"Version {i}.")
        v = _versions(org, l["id"])
        assert len(v) == lh.MAX_VERSIONS == 30
        assert v[0]["v"] == 1 and v[0]["text"] == "Version 1."
        assert [x["v"] for x in v[1:]] == list(range(12, 41))
        assert lh.view(org, l["id"])["trimmed"]
        assert v[1]["diff"] == [["=", "Version "], ["-", "1."], ["+", "12."]], "the diff is between kept versions"
        await org.stop()
    run(go())


def test_old_saves_get_a_first_version_on_load(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        org.lessons = [{"id": "ls_old1", "ts": 1000.0, "author_id": ceo.id, "topic": "covers", "text": "Matte only.",
                        "triggers": ["cover"]},
                       {"id": "ls_old2", "ts": 2000.0, "author_id": "human", "topic": "tone", "text": "Short replies."}]
        org.save_state()
        await org.stop()
        assert not lh.path(org).exists()

        org2 = Org(make_cfg(tmp_path))
        assert org2.load_state()
        for i, by in (("ls_old1", ceo.id), ("ls_old2", "human")):
            v = _versions(org2, i)
            assert [(x["v"], x["action"], x["by"]) for x in v] == [(1, "create", by)]
        assert _versions(org2, "ls_old1")[0]["triggers"] == ["cover"] and _versions(org2, "ls_old1")[0]["ts"] == 1000.0
        assert set(json.loads(lh.path(org2).read_text(encoding="utf-8"))["lessons"]) == {"ls_old1", "ls_old2"}
    run(go())


def test_history_pins_and_holds_survive_a_restart(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, monkeypatch)
        a, b, c = _seed(org, ceo)
        lh.edit(org, c["id"], text="Export at 600 dpi.")
        lh.revert(org, c["id"], 1)
        lh.pin(org, b["id"], True)
        await memory.consolidate(org)                       # a and b differ in pins: nothing merges
        await org.stop()

        org2 = Org(make_cfg(tmp_path))
        await org2.start(load=True)
        for rt in org2.runtimes.values():
            rt.pause()
        assert [x["action"] for x in _versions(org2, c["id"])] == ["create", "edit", "revert"]
        assert lh.held(org2, c["id"]) and lh.live(org2, b["id"])["pinned"]
        assert lh.view(org2, b["id"])["pinned"]
        await org2.stop()
        state = json.loads((org2.meta / "state.json").read_text(encoding="utf-8"))
        assert "versions" not in json.dumps(state["lessons"]), "the history lives outside state.json"
        assert c["id"] in state["reverted_lessons"]
    run(go())


def test_writes_are_atomic_and_a_broken_file_is_set_aside(tmp_path, monkeypatch):
    async def go():
        org, _ = await _org(tmp_path)
        l = org.record_lesson("human", "t", "First text.")
        good = lh.path(org).read_text(encoding="utf-8")

        def boom(src, dst):
            raise OSError("disk full")
        with monkeypatch.context() as m:
            m.setattr(lh.os, "replace", boom)
            lh.edit(org, l["id"], text="Second text.")      # the write fails half way
        assert lh.path(org).read_text(encoding="utf-8") == good, "the old file is untouched"
        assert not lh.path(org).with_name(lh.FILE + ".tmp").exists()

        lh.edit(org, l["id"], text="Third text.")
        assert len(json.loads(lh.path(org).read_text(encoding="utf-8"))["lessons"][l["id"]]["versions"]) == 3
        assert not list(org.meta.glob("lesson_history.json.tmp"))

        lh.path(org).write_text('{"lessons": {"ls_x": [', encoding="utf-8")     # cut short by a crash
        book = lh.load_file(org.meta)
        assert book == {} and len(list(org.meta.glob("lesson_history.json.bad-*"))) == 1
        for f in org.meta.glob("lesson_history.json.bad-*"):
            f.unlink()
        lh.path(org).write_bytes(b'{"lessons": {"ls_x": "\xff"}}')            # a bad byte (sync conflict, disk)
        assert lh.load_file(org.meta) == {} and len(list(org.meta.glob("lesson_history.json.bad-*"))) == 1
        await org.stop()
    run(go())


def test_a_file_that_cant_be_read_is_never_overwritten(tmp_path, monkeypatch):
    async def go():
        org, _ = await _org(tmp_path)
        x = org.record_lesson("human", "covers", "One.")
        lh.edit(org, x["id"], text="Two.")
        lh.edit(org, x["id"], text="Three.")
        good = lh.path(org).read_text(encoding="utf-8")
        org.lesson_history = None                          # as on the next start
        real = type(lh.path(org)).read_bytes
        calls = []

        def locked(self, *a, **k):
            if self.name == lh.FILE:
                calls.append(1)
                raise PermissionError("locked by another program")
            return real(self, *a, **k)
        with monkeypatch.context() as m:
            m.setattr(type(lh.path(org)), "read_bytes", locked)
            m.setattr(lh.time, "sleep", lambda s: None)
            assert lh.migrate(org) == 1                    # history starts in memory...
            lh.edit(org, x["id"], text="Four.")
        assert len(calls) == lh.READ_TRIES, "it retried before giving up"
        assert lh.path(org).read_text(encoding="utf-8") == good, "...and the real file is left as it was"
        assert org.lesson_history_readonly and lh.view(org, x["id"])["versions"][-1]["text"] == "Four."
        assert sum("Couldn't read the lesson history file" in f.text for f in org.feed) == 1
        org.lesson_history, org.lesson_history_readonly = None, False     # readable again: the full history is back
        assert len(_versions(org, x["id"])) == 3
        await org.stop()
    run(go())


def test_a_lesson_recorded_or_reverted_during_a_clean_up_gets_no_merge_version(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, monkeypatch)
        a, b, c = _seed(org, ceo)
        lh.edit(org, c["id"], text="Export at 600 dpi for print.", triggers=["print"])   # its own batch
        box = {}
        real = memory.consolidate_lessons

        async def meanwhile(o, brain, auto):
            out = await real(o, brain, auto)
            box["new"] = o.record_lesson("human", "misc", "An agent lesson mid-run.")
            o.retire_lesson(c["id"], by="human")
            lh.revert(o, c["id"], 1)                       # retired, then brought back as v1, while the model works
            return out
        monkeypatch.setattr(memory, "consolidate_lessons", meanwhile)
        await memory.consolidate(org)
        assert len(org.lessons) == 3 and next(l for l in org.lessons if l.get("sources"))
        assert [x["action"] for x in _versions(org, box["new"]["id"])] == ["create"]
        assert [x["action"] for x in _versions(org, c["id"])] == ["create", "edit", "retire", "revert"]
        live = lh.live(org, c["id"])
        assert live["text"] == "Export at 300 dpi for print." == _versions(org, c["id"])[-1]["text"], \
            "the playbook keeps the reverted text, not the stale one from before the run"
        await org.stop()
    run(go())


def test_a_reverted_source_survives_retiring_its_merge_and_an_undo(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, monkeypatch)
        a, b, c = _seed(org, ceo)
        await memory.consolidate(org)                      # A + B -> M
        m = next(l for l in org.lessons if l.get("sources"))
        lh.revert(org, a["id"], 1)                         # A back on its own
        org.retire_lesson(m["id"], by="human")
        assert a["id"] not in org.retired_lessons and b["id"] in org.retired_lessons
        memory.undo(org)
        assert lh.live(org, a["id"]) is not None, "the reverted lesson stays in the playbook"
        assert lh.live(org, b["id"]) is None and lh.live(org, m["id"]) is None

        # A week later a clean-up merges A again with a new look-alike; undoing that brings A back.
        org.reverted_lessons[a["id"]] = time.time() - 8 * 86400
        d = org.record_lesson("human", "covers", "Outline first, then fill in, every time.")
        await memory.consolidate(org)
        assert lh.live(org, a["id"]) is None and lh.live(org, d["id"]) is None
        memory.undo(org)
        assert lh.live(org, a["id"]) is not None and lh.live(org, d["id"]) is not None
        assert _versions(org, a["id"])[-1]["action"] == "restore"
        await org.stop()
    run(go())


def test_undo_waits_for_a_running_clean_up(tmp_path, monkeypatch):
    from workforce.server import create_app
    app = create_app(make_cfg(tmp_path))
    with TestClient(app) as c:
        org = app.state.org
        for rt in org.runtimes.values():
            rt.pause()
        st = memory._state(org)

        async def hold():
            await st.lock.acquire()
        run_coro = __import__("asyncio").run
        run_coro(hold())                                    # a clean-up holds the lock
        try:
            with pytest.raises(memory.CleanupBusy):
                memory.undo(org)
            r = c.post("/api/memory/undo")
            assert r.status_code == 409 and "running" in r.json()["detail"]
        finally:
            st.lock.release()
        assert c.post("/api/memory/undo").status_code == 400     # nothing to undo, as before


def test_word_diff():
    assert lh.word_diff("Use gloss covers always.", "Use matte covers always.") == \
        [["=", "Use "], ["-", "gloss"], ["+", "matte"], ["=", " covers always."]]
    assert lh.word_diff("", "New.") == [["+", "New."]]
    assert lh.word_diff("Same.", "Same.") == [["=", "Same."]]


def test_api_history_revert_pin_and_edit(tmp_path):
    from workforce.server import create_app
    evil = {"Origin": "https://evil.example"}
    app = create_app(make_cfg(tmp_path))
    with TestClient(app) as c:
        org = app.state.org
        for rt in org.runtimes.values():
            rt.pause()
        lid = c.post("/api/lessons", json={"topic": "covers", "text": "Use gloss covers."}).json()["id"]
        r = c.post(f"/api/lessons/{lid}/edit", json={"text": "Use matte covers.", "why": "gloss scuffs"})
        assert r.status_code == 200 and r.json()["text"] == "Use matte covers."
        assert c.post(f"/api/lessons/{lid}/edit", json={"text": "x"}, headers=evil).status_code == 403
        h = c.get(f"/api/lessons/{lid}/history").json()
        assert h["live"] and [v["action"] for v in h["versions"]] == ["create", "edit"]
        assert h["versions"][1]["diff"] == [["=", "Use "], ["-", "gloss"], ["+", "matte"], ["=", " covers."]]
        assert h["versions"][1]["by_name"] == "the boss"

        assert c.post(f"/api/lessons/{lid}/pin", json={"pinned": True}).json()["pinned"] is True
        assert c.get(f"/api/lessons/{lid}/history").json()["pinned"]
        assert c.get("/api/playbook").json()["lessons"][0]["pinned"]
        assert c.post(f"/api/lessons/{lid}/pin", json={"pinned": True}, headers=evil).status_code == 403

        r = c.post(f"/api/lessons/{lid}/revert", json={"v": 1})
        assert r.status_code == 200 and r.json()["lesson"]["text"] == "Use gloss covers." and r.json()["v"] == 3
        assert c.post(f"/api/lessons/{lid}/revert", json={"v": 1}, headers=evil).status_code == 403
        assert c.post(f"/api/lessons/{lid}/revert", json={"v": 99}).status_code == 400
        assert c.get("/api/lessons/ls_nope/history").status_code == 404
        assert c.post("/api/lessons/ls_nope/revert", json={"v": 1}).status_code == 404
        h = c.get(f"/api/lessons/{lid}/history").json()
        assert h["versions"][-1]["action"] == "revert" and h["held_until"]
        rows = c.get("/api/audit?action=lesson_revert").json()["entries"]
        assert rows and rows[0]["detail"]["v"] == 1 and rows[0]["entity"]["name"] == "[covers] Use gloss covers."


def test_dashboard_has_history_drawer():
    from workforce.config import ROOT
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    assert "/history`" in js and "/revert`" in js and "/pin`" in js and "data-lhist" in js
    assert "lesson_revert:" in js and "lesson_pin:" in js and "📌" in js
    mob = (ROOT / "static" / "mobile.js").read_text(encoding="utf-8")
    assert "lhist" in mob
