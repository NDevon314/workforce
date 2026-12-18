"""Memory clean-up (memory.py): a free local model merges duplicate lessons and shortens long leader notebooks when the
GPU is idle. Checked answers only, a backup first, and an undo."""
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for

from workforce import memory
from workforce.org import Org
from workforce.providers.base import Reply


def _lessons_in(prompt: str) -> list[dict]:
    body = prompt.split("Lessons (oldest first):\n", 1)[1].split("\n\nAnswer with this JSON", 1)[0]
    return json.loads(body)


class FakeBrain:
    """Stands in for the local model. Lessons: merges the ones that start the same way. Notebooks: a short summary
    that keeps the lines it is told to keep (or not, with keep_boss=False)."""

    def __init__(self, lessons=None, notebook=None, keep_boss=True):
        self.calls = []
        self.lessons, self.notebook, self.keep_boss = lessons, notebook, keep_boss

    async def chat(self, system, messages, tools):
        prompt = messages[-1]["content"]
        self.calls.append((system, prompt))
        if system == memory.LESSONS_SYSTEM:
            if self.lessons is not None:
                return Reply(text=self.lessons(_lessons_in(prompt)) if callable(self.lessons) else self.lessons)
            groups: dict[str, list] = {}
            for l in _lessons_in(prompt):
                groups.setdefault(l["text"].lower()[:20], []).append(l)
            plan = {"lessons": [{"from": [l["id"] for l in g], "topic": g[-1]["topic"], "text": g[-1]["text"]}
                                for g in groups.values()], "dropped": []}
            return Reply(text="```json\n" + json.dumps(plan) + "\n```")
        if self.notebook is not None:
            return Reply(text=self.notebook)
        keep = prompt.split("word for word:\n", 1)[1].splitlines() if "word for word:\n" in prompt else []
        return Reply(text="Summary: launched the shop; two departments; owe the boss a sales report Friday.\n"
                          + ("\n".join(keep) if self.keep_boss else ""))


async def _org(tmp_path, brain=None, monkeypatch=None):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False)
    for rt in org.runtimes.values():      # nobody acts on their own during these tests
        rt.pause()
    if monkeypatch is not None:
        monkeypatch.setattr(memory, "local_brain", lambda o: brain)
    return org, org.top_leaders()[0]


def _seed(org, ceo):
    org.record_lesson(ceo.id, "covers", "Outline first, then fill in: it halves rework.")
    org.record_lesson("human", "covers", "OUTLINE FIRST, then fill in. Saves a redo.")
    org.record_lesson(ceo.id, "covers", "Outline first, then fill in; it really halves rework.")
    org.record_lesson("human", "printing", "Export at 300 dpi for print.")
    org.record_lesson(ceo.id, "boss preferences", "The boss wants short summaries.")
    return [l["id"] for l in org.lessons]


def _long_notebook(cap: int) -> str:
    weeks = [f"Week {i}: hired people, tried things, notes on what went fine and what did not." for i in range(40)]
    weeks.insert(3, "The boss decided: matte covers only, never gloss.")    # in the older part
    old = "\n\n".join(weeks) + "\n\n"
    new = "\n\n".join(f"Now {i}: open thread on the coloring book launch." for i in range(30))
    text = old + new
    assert len(text) > cap * 0.7
    return text[: cap - 10] if len(text) > cap else text


def test_duplicates_are_merged_with_their_authors_kept_and_a_backup_written(tmp_path, monkeypatch):
    async def go():
        brain = FakeBrain()
        org, ceo = await _org(tmp_path, brain, monkeypatch)
        _seed(org, ceo)
        summary = await memory.consolidate(org)
        assert "Playbook: 5 → 3 lessons, merged 2 duplicates" in summary
        merged = next(l for l in org.lessons if l.get("sources"))
        assert {s["author_id"] for s in merged["sources"]} == {ceo.id, "human"}
        assert len(merged["sources"]) == 3
        assert {l["text"] for l in org.lessons} >= {"Export at 300 dpi for print.", "The boss wants short summaries."}
        playbook = (org.root / "PLAYBOOK.md").read_text(encoding="utf-8")
        assert f"{ceo.name} ({ceo.title}), the boss" in playbook, "a merged lesson names everyone who wrote it"
        backups = list((org.meta / "memory_backups").glob("cleanup-*.json"))
        assert len(backups) == 1
        data = json.loads(backups[0].read_text(encoding="utf-8"))
        assert len(data["lessons_before"]) == 5 and len(data["lessons_after_ids"]) == 3
        assert any("Playbook: 5 → 3 lessons" in f.text and "Undo" in f.text for f in org.feed)
        st = memory.status(org)
        assert st["undo"] and not st["running"] and st["last_run"]
        await org.stop()
    run(go())


def test_long_notebooks_are_summarised_keeping_the_boss_and_the_newest_part(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, FakeBrain(), monkeypatch)
        cap = org.cfg["limits"]["notebook_max_chars"]
        ceo.notebook = before = _long_notebook(cap)
        org.record_lesson("human", "x", "Only one lesson.")      # nothing to merge
        summary = await memory.consolidate(org)
        assert f"notebook {len(before):,} → " in summary
        assert len(ceo.notebook) < len(before)
        assert "The boss decided: matte covers only, never gloss." in ceo.notebook
        assert "Now 29: open thread on the coloring book launch." in ceo.notebook, "the newest part is kept as is"
        data = json.loads(next((org.meta / "memory_backups").glob("cleanup-*.json")).read_text(encoding="utf-8"))
        assert data["notebooks"][ceo.id]["before"] == before and "lessons_before" not in data
        await org.stop()
    run(go())


def test_undo_restores_lessons_and_notebooks_and_keeps_newer_lessons(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, FakeBrain(), monkeypatch)
        ids = _seed(org, ceo)
        ceo.notebook = before = _long_notebook(org.cfg["limits"]["notebook_max_chars"])
        await memory.consolidate(org)
        assert len(org.lessons) == 3 and ceo.notebook != before
        new = org.record_lesson("human", "late", "Recorded after the clean-up.")
        text = memory.undo(org)
        assert "playbook back to 6 lessons" in text and "notebook restored" in text
        assert [l["id"] for l in org.lessons] == ids + [new["id"]]
        assert ceo.notebook == before
        assert "Outline first, then fill in: it halves rework." in (org.root / "PLAYBOOK.md").read_text(encoding="utf-8")
        with pytest.raises(memory.CleanupError):
            memory.undo(org)
        assert memory.status(org)["undo"] is None
        await org.stop()
    run(go())


def test_undo_leaves_a_notebook_rewritten_since(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, FakeBrain(), monkeypatch)
        ceo.notebook = _long_notebook(org.cfg["limits"]["notebook_max_chars"])
        await memory.consolidate(org)
        ceo.notebook = "Rewritten by the CEO since."
        assert "Kept the current notebook" in memory.undo(org)
        assert ceo.notebook == "Rewritten by the CEO since."
        await org.stop()
    run(go())


@pytest.mark.parametrize("answer", [
    "Sure! I merged them.",                                                        # not JSON
    lambda ls: json.dumps({"lessons": [{"from": [ls[0]["id"]], "text": "x"}]}),    # lessons lost
    lambda ls: json.dumps({"lessons": [{"from": [l["id"] for l in ls], "text": "y" * 5000}]}),   # bigger, not smaller
    lambda ls: json.dumps({"lessons": [{"from": [l["id"] for l in ls[:-1]], "text": "merged"}],
                           "dropped": [{"id": ls[-1]["id"], "replaced_by": "nope"}]}),     # dropped for nothing
    lambda ls: json.dumps({"lessons": [{"from": [l["id"] for l in ls] + ["ls_made_up"], "text": "z"}]}),  # unknown id
])
def test_invalid_model_output_is_discarded(tmp_path, monkeypatch, answer):
    async def go():
        org, ceo = await _org(tmp_path, FakeBrain(lessons=answer), monkeypatch)
        _seed(org, ceo)
        before = [dict(l) for l in org.lessons]
        summary = await memory.consolidate(org)
        assert "nothing changed; discarded" in summary
        assert org.lessons == before
        assert not list((org.meta / "memory_backups").glob("cleanup-*.json")), "no backup when nothing changed"
        assert any("discarded" in f.text for f in org.feed)
        await org.stop()
    run(go())


def test_notebook_summary_that_drops_the_boss_or_grows_is_discarded(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, FakeBrain(keep_boss=False), monkeypatch)
        ceo.notebook = before = _long_notebook(org.cfg["limits"]["notebook_max_chars"])
        summary = await memory.consolidate(org)
        assert "about the boss" in summary and ceo.notebook == before
        monkeypatch.setattr(memory, "local_brain", lambda o: FakeBrain(notebook="The boss decided: matte covers only, "
                                                                               "never gloss.\n" + "x" * 9000))
        summary = await memory.consolidate(org)
        assert "didn't get shorter" in summary and ceo.notebook == before
        await org.stop()
    run(go())


def test_contradicted_lessons_are_dropped_only_for_a_newer_one():
    old = {"id": "ls_old", "ts": 1.0, "author_id": "human", "topic": "t", "text": "Use gloss covers."}
    new = {"id": "ls_new", "ts": 2.0, "author_id": "a1", "topic": "t", "text": "Use matte covers."}
    out, merged, dropped = memory.apply_lesson_plan([old, new], {"lessons": [{"from": ["ls_new"]}],
                                                                 "dropped": [{"id": "ls_old", "replaced_by": "ls_new"}]})
    assert out == [new] and (merged, dropped) == (0, 1)
    with pytest.raises(memory.Rejected):
        memory.apply_lesson_plan([old, new], {"lessons": [{"from": ["ls_old"]}],
                                              "dropped": [{"id": "ls_new", "replaced_by": "ls_old"}]})


def test_waits_for_an_idle_gpu_and_runs_at_most_every_few_hours(tmp_path, monkeypatch):
    async def go():
        brain = FakeBrain()
        org, ceo = await _org(tmp_path, brain, monkeypatch)
        _seed(org, ceo)
        pool, host = org.compute, org.compute.hosts[0]
        pool.last_busy = time.time() - 10_000
        host.inflight = 1                                   # a model request is running
        assert await memory.tick(org) == "gpu busy"
        host.inflight = 0
        assert pool.idle_for() < 1, "busy just now: the quiet time starts again"
        host.queued = 1                                     # ...or one is waiting
        pool.last_busy = time.time() - 10_000
        assert await memory.tick(org) == "gpu busy"
        host.queued = 0
        pool.last_busy = time.time() - 60                  # quiet, but not for long enough
        assert await memory.tick(org) == "gpu busy"
        assert brain.calls == []
        pool.last_busy = time.time() - 10_000
        assert await memory.tick(org) == "ran"
        assert brain.calls and len(org.lessons) == 3
        assert await memory.tick(org) == "ran recently"
        await org.stop()
    run(go())


def test_never_uses_claude_only_ollama_through_the_gpu_queue(tmp_path, monkeypatch):
    from workforce.providers import anthropic as anthropic_provider
    from workforce.providers.ollama import OllamaProvider

    def no_claude(*a, **k):
        raise AssertionError("the memory clean-up must never call Claude")
    monkeypatch.setattr(anthropic_provider.AnthropicProvider, "chat", no_claude)
    monkeypatch.setattr("workforce.providers.make_provider", no_claude)

    async def go():
        cfg = make_cfg(tmp_path, mock=False)              # every leader and worker tier is on Claude
        org = Org(cfg)
        ollama = next(h for h in org.compute.hosts if h.kind == "ollama")
        org.record_lesson("human", "covers", "Outline first, then fill in.")
        org.record_lesson("human", "covers", "Outline first, then fill in!")

        ollama.up = False                                  # no Ollama: skipped, never falls back to Claude
        assert memory.local_brain(org) is None
        with pytest.raises(memory.CleanupError, match="never Claude"):
            await memory.consolidate(org)
        org.compute.last_busy = time.time() - 10_000
        assert await memory.tick(org) == "no ollama"

        ollama.up, ollama.models = True, ["qwen2.5-coder:14b"]
        brain = memory.local_brain(org)
        assert isinstance(brain, OllamaProvider) and brain.model == "qwen2.5-coder:14b"
        sent = []

        async def fake_post(self, url, json=None, **kw):
            sent.append((url, json["model"], org.compute.leases["local"].llm))
            ids = [l["id"] for l in org.lessons]
            plan = {"lessons": [{"from": ids, "topic": "covers", "text": "Outline first, then fill in."}]}
            return httpx.Response(200, json={"message": {"content": __import__("json").dumps(plan)}},
                                  request=httpx.Request("POST", url))
        monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)
        await memory.consolidate(org)
        assert sent == [(ollama.url + "/api/chat", "qwen2.5-coder:14b", 1)], "one request, holding the GPU lease"
        assert ollama.served == 1 and len(org.lessons) == 1
        assert org.compute.idle_for() < 5, "its own request counts as GPU work"
    run(go())


def test_demo_mode_never_runs_a_model():
    org = type("O", (), {"cfg": {"mock_mode": True, "ollama": {"enabled": True}}})()
    assert memory.local_brain(org) is None


def test_api_and_buttons(tmp_path, monkeypatch):
    from workforce.server import create_app
    cfg = make_cfg(tmp_path)
    app = create_app(cfg)
    with TestClient(app) as c:
        org = app.state.org
        for rt in org.runtimes.values():
            rt.pause()
        st = c.get("/api/memory").json()
        assert st["ollama"] is False and st["undo"] is None
        r = c.post("/api/memory/consolidate")
        assert r.status_code == 400 and "never Claude" in r.json()["detail"]
        assert c.post("/api/memory/undo").status_code == 400
        monkeypatch.setattr(memory, "local_brain", lambda o: FakeBrain())
        ceo = org.top_leaders()[0]
        _seed(org, ceo)
        assert c.post("/api/memory/consolidate").json()["started"]
        assert run_until(lambda: memory.status(org)["undo"] is not None)
        assert len(org.lessons) == 3
        r = c.post("/api/memory/undo").json()
        assert r["ok"] and len(org.lessons) == 5
        assert c.post("/api/memory/consolidate", headers={"Origin": "https://evil.example"}).status_code == 403


def run_until(cond, timeout=10.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return True
        time.sleep(0.05)
    return False


def test_dashboard_has_the_buttons():
    from workforce.config import ROOT
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
    assert "/api/memory/consolidate" in js and "/api/memory/undo" in js and "Undo last clean-up" in js
    assert 'if ($("#memRun"))' in js and 'if ($("#memUndo"))' in js


def test_merges_keep_trigger_words_and_never_mix_different_ones():
    a = {"id": "ls_a", "ts": 1.0, "author_id": "human", "topic": "pdf", "text": "Embed fonts.", "triggers": ["pdf", "print"]}
    b = {"id": "ls_b", "ts": 2.0, "author_id": "a1", "topic": "pdf", "text": "Embed all fonts.", "triggers": ["print", "pdf"]}
    c = {"id": "ls_c", "ts": 3.0, "author_id": "a1", "topic": "pdf", "text": "Embed fonts in exports."}
    out, merged, _ = memory.apply_lesson_plan([a, b], {"lessons": [{"from": ["ls_a", "ls_b"], "text": "Embed all fonts."}]})
    assert merged == 1 and set(out[0]["triggers"]) == {"pdf", "print"}, "a merged lesson keeps its trigger words"
    with pytest.raises(memory.Rejected, match="different trigger"):
        memory.apply_lesson_plan([a, c], {"lessons": [{"from": ["ls_a", "ls_c"], "text": "Embed fonts."}]})
    # the model sees each lesson's trigger words, and lessons with different ones never share a request
    prompt = memory._lessons_prompt([a, c], lambda i: i or "Boss")
    assert '"when": [\n"pdf",\n"print"\n]' in prompt and '"when": []' in prompt and "same \"when\" list" in prompt
    batches = memory._batches([a, b, c])
    assert sorted(len(x) for x in batches) == [1, 2] and {l["id"] for l in max(batches, key=len)} == {"ls_a", "ls_b"}


def test_undo_never_brings_back_a_retired_lesson(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, FakeBrain(), monkeypatch)
        ids = _seed(org, ceo)
        await memory.consolidate(org)
        merged = next(l for l in org.lessons if len(l.get("sources") or []) > 1)
        src = [x["id"] for x in merged["sources"]]
        org.retire_lesson(merged["id"], by="human", reason="out of date")
        memory.undo(org)
        left = [l["id"] for l in org.lessons]
        assert not set(src) & set(left) and merged["id"] not in left
        assert set(ids) - set(src) <= set(left)            # the other lessons come back as before
        org.save_state()
        assert set(src) <= org.retired_lessons
        await org.stop()
    run(go())


def test_a_retire_during_the_merge_skips_the_merge_and_loses_nothing(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, FakeBrain(), monkeypatch)
        ids = _seed(org, ceo)
        real = memory.consolidate_lessons

        async def retire_meanwhile(o, brain, auto):
            out = await real(o, brain, auto)
            o.retire_lesson(ids[-1], by="human")          # the boss retires one while the model works
            return out
        monkeypatch.setattr(memory, "consolidate_lessons", retire_meanwhile)
        await memory.consolidate(org)
        assert [l["id"] for l in org.lessons] == ids[:-1]   # nothing merged away, nothing lost, the retired one gone
        await org.stop()
    run(go())
