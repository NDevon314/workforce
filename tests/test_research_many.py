"""Wide research (research_many): one question across many items, run in parallel and merged into one table."""
import asyncio
import csv
import io
import json

import pytest
from conftest import make_cfg, run, wait_for

from workforce import prompts, research
from workforce.models import OrgError
from workforce.org import Org
from workforce.providers.mock import MockProvider
from workforce.tools import ToolError


async def _org(tmp_path, **mock):
    org = Org(make_cfg(tmp_path, **mock))
    await org.start(load=False)
    return org, org.top_leaders()[0]


def _kids(org, parent):
    return research.children(org, parent)


def _active(org, parent):
    return [c for c in _kids(org, parent) if c.open and c.assignee_id]


def _record_notify(org):
    sent = []
    real = org.notify

    def spy(target, ev, wake=True):
        sent.append((target, dict(ev)))
        return real(target, ev, wake)
    org.notify = spy
    return sent


async def _tool(org, leader, **args):
    rt = org.runtimes[leader.id]
    return await rt.tools["research_many"].handler(rt, args)


ITEMS = [f"Competitor {i}" for i in range(1, 11)]


# ---------------------------------------------------------------------------------------------- fan-out and cap
def test_fan_out_makes_one_child_per_item_and_caps_local_parallelism(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path, think_min_s=5, think_max_s=5)   # nothing finishes during the test
        d = org.directive("Price check the competitors", to_id=ceo.id)
        out = await _tool(org, ceo, question="Price of the basic plan", items=ITEMS + ["Competitor 1", "  "],
                          columns=["price", "turnaround", "notes"])
        parent = next(t for t in org.tasks.values() if t.fanout)
        assert parent.id in out and "research/" in out
        kids = _kids(org, parent)
        assert len(kids) == 10                                            # blanks and repeats dropped
        assert [c.fanout_item for c in kids] == ITEMS
        assert parent.fanout["columns"] == ["price", "turnaround"]       # notes is always there anyway
        assert parent.assigned_by == ceo.id and parent.assignee_id is None and parent.status == "in_progress"
        assert all(c.assigned_by == ceo.id and c.parent_task_id == parent.id for c in kids)
        assert parent.directive_id == d.id and all(c.directive_id == d.id for c in kids)   # children inherit it
        # No Claude room in a test: the local tier, and local work shares the GPU, so 2 at a time, not 4.
        assert parent.fanout["tier"] == "local" and parent.fanout["max_parallel"] == 2
        assert len(_active(org, parent)) == 2
        assert sum(1 for c in kids if c.status == "pending" and not c.assignee_id) == 8
        brief = kids[0].instructions
        assert "THIS item only: Competitor 1" in brief and '"price"' in brief and '"sources"' in brief
        # Two temporary research assistants, hired without feed lines; one feed line for the whole fan-out.
        temps = [a for a in org.agents.values() if a.alive and a.role_tag == "temp"]
        assert len(temps) == 2 and all(a.parent_id == ceo.id and a.tier == "local" for a in temps)
        assert not any("hired" in f.text and "Research Assistant" in f.text for f in org.feed)
        assert any("started wide research" in f.text for f in org.feed)
        await org.stop()
    run(go())


def test_parallel_cap_is_kept_while_it_runs_and_all_rows_finish(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        org.claude_via = "login"                                          # Claude has room: junior, 3 at a time
        t = research.start(org, ceo.id, "Turnaround time", ITEMS, max_parallel=3)
        assert t.fanout["tier"] == "junior" and t.fanout["max_parallel"] == 3
        peak = 0
        for _ in range(2000):
            peak = max(peak, len(_active(org, t)))
            if not t.open:
                break
            await asyncio.sleep(0.005)
        assert t.status == "done", t.result
        assert 1 <= peak <= 3
        assert all(c.status == "done" for c in _kids(org, t))
        await org.stop()
    run(go())


def test_idle_workers_go_first_and_sequential_fallback(tmp_path, monkeypatch):
    async def go():
        org, ceo = await _org(tmp_path, think_min_s=5, think_max_s=5)
        mine = org.hire(kind="worker", tier="local", title="Analyst", specialty="", parent_id=ceo.id, by="human")
        t = research.start(org, ceo.id, "Q", ITEMS[:5])
        assert mine.id in t.fanout["workers"] and len(t.fanout["temps"]) == 1   # 2 slots: theirs + one temp
        org.cancel_task(t.id, by=ceo.id, reason="test")
        await asyncio.sleep(0.05)
        # Nobody idle and nobody can be hired: the rows run one after another on one worker of that tier.
        org.assign(by=ceo.id, assignee_id=mine.id, title="Busy", instructions="x")
        monkeypatch.setattr(research, "_hire_temps", lambda *a, **k: ([], "hiring frozen"))
        t2 = research.start(org, ceo.id, "Q2", ITEMS[:5])
        assert t2.fanout["sequential"] and t2.fanout["workers"] == [mine.id] and t2.fanout["max_parallel"] == 1
        assert len(_active(org, t2)) == 1
        await org.stop()
    run(go())


# ---------------------------------------------------------------------------------------------- tier choice
def test_tier_choice_with_and_without_claude_room(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path)
        tier, why = research.choose_tier(org, ceo)
        assert tier == "local" and "Claude isn't connected" in why       # no Claude: the local tier
        org.claude_via = "login"
        assert research.choose_tier(org, ceo)[0] == "junior"              # room on the plan: junior
        assert research.parallel_cap(org, "junior") == 4
        assert research.parallel_cap(org, "local") == 2
        assert research.parallel_cap(org, "junior", 50) == research.MAX_PARALLEL
        org.cfg["limits"]["spill_max_plan_pct"] = 50
        org.ledger.plan = {"seen_at": 1, "windows": {"five_hour": {"pct": 80.0, "resets_at": 4e9}}}
        tier, why = research.choose_tier(org, ceo)
        assert tier == "local" and "80%" in why                           # the plan is busy: local
        org.ledger.plan = {}
        org.brain_mode = "local"
        assert research.choose_tier(org, ceo)[0] == "local"               # the boss chose local mode
        assert research.parallel_cap(org, "junior") == 2                  # junior runs locally in local mode
        org.brain_mode = "auto"
        assert research.choose_tier(org, ceo, "senior")[0] == "senior"    # asked for
        with pytest.raises(OrgError):
            research.choose_tier(org, ceo, "nope")
        with pytest.raises(OrgError):
            research.choose_tier(org, ceo, "manager")                     # a leader tier
        await org.stop()
    run(go())


# ---------------------------------------------------------------------------------------------- merging
def _script(answers):
    def fake(self, t):
        got = answers.get(t.fanout_item)
        if got is not None:
            return got
        return json.dumps({"price": f"${len(t.fanout_item)}", "turnaround": "2 days", "notes": "ok",
                           "sources": [f"https://example.com/{len(t.fanout_item)}"]}), True
    return fake


def test_merge_keeps_a_malformed_answer_as_notes(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(MockProvider, "_research_answer", _script({
            "Beta": ("Sorry, no JSON: the price is about $40 | per month", True),
            "Gamma": ('Here you go:\n```json\n{"Price": "$9", "notes": "found it", "sources": "https://g.example"}\n```', True),
        }))
        org, ceo = await _org(tmp_path)
        t = research.start(org, ceo.id, "Price and turnaround", ["Alpha", "Beta", "Gamma"], columns=["price", "turnaround"])
        assert await wait_for(lambda: not t.open)
        assert t.status == "done"
        assert "3 rows, 0 failed" in t.result and "1 not in the asked format" in t.result
        md = (org.root / t.fanout["path"]).read_text(encoding="utf-8")
        assert "the price is about $40 \\| per month" in md                # raw text kept, pipe escaped
        assert "| Gamma | $9 |" in md and "No value given for: turnaround" in md   # fenced JSON, key case ignored
        rows = list(csv.DictReader(io.StringIO((org.root / t.fanout["csv"]).read_text(encoding="utf-8"))))
        beta = next(r for r in rows if r["item"] == "Beta")
        assert beta["status"] == "unparsed" and "about $40" in beta["notes"] and beta["price"] == ""
        assert next(r for r in rows if r["item"] == "Gamma")["sources"] == "https://g.example"
        await org.stop()
    run(go())


def test_a_failed_child_is_retried_then_listed_and_the_leader_hears_once(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(MockProvider, "_research_answer", _script({
            "Broken": ("Malformed tool call: invalid arguments", False)}))
        org, ceo = await _org(tmp_path)
        sent = _record_notify(org)
        t = research.start(org, ceo.id, "Price", ["Alpha", "Broken", "Delta"], columns=["price"])
        assert await wait_for(lambda: not t.open)
        broken = next(c for c in _kids(org, t) if c.fanout_item == "Broken")
        assert broken.status == "failed"
        assert [r["action"] for r in broken.recovery] == ["retry"]       # automatic recovery tried once first
        assert t.status == "done" and "3 rows, 1 failed" in t.result
        assert "Failed: \"Broken\"" in t.result and t.fanout["path"] in t.result
        md = (org.root / t.fanout["path"]).read_text(encoding="utf-8")
        assert "## Failed items" in md and "- Broken: FAILED" in md
        # The leader gets one event, for the parent, and never a child's result.
        kid_ids = {c.id for c in _kids(org, t)}
        to_ceo = [ev for target, ev in sent if target == ceo.id]
        assert not any(ev.get("ref") in kid_ids for ev in to_ceo)
        done = [ev for ev in to_ceo if ev.get("ref") == t.id]
        assert len(done) == 1 and done[0]["kind"] == "task_done" and "Wide research completed" in done[0]["text"]
        assert "demo" not in done[0]["text"] and "$5" not in done[0]["text"]   # rows stay in the file
        await org.stop()
    run(go())


def test_all_rows_failing_fails_the_parent(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(MockProvider, "_research_answer", lambda self, t: ("Ollama is unreachable: connection refused", False))
        org, ceo = await _org(tmp_path)
        org.cfg["limits"]["infra_max_retries"] = 0                        # infrastructure: no waiting for it here
        t = research.start(org, ceo.id, "Q", ["One", "Two"])
        assert await wait_for(lambda: not t.open)
        assert t.status == "failed" and "2 rows, 2 failed" in t.result
        await org.stop()
    run(go())


# ---------------------------------------------------------------------------------------------- guards
def test_cancel_cascades_to_children_and_lets_temps_go(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path, think_min_s=5, think_max_s=5)
        t = research.start(org, ceo.id, "Q", ITEMS[:6])
        temps = list(t.fanout["temps"])
        assert temps and all(org.agents[a].alive for a in temps)
        org.cancel_task(t.id, by=ceo.id, reason="Not needed")
        assert t.status == "cancelled"
        assert all(c.status == "cancelled" for c in _kids(org, t))
        assert await wait_for(lambda: not any(org.agents[a].alive for a in temps), timeout=5)
        assert all(not org.agents[a].queue and not org.agents[a].current_task_id for a in temps)
        assert not any("fired" in f.text and "Research Assistant" in f.text for f in org.feed)   # let go quietly
        assert not (org.root / t.fanout["path"]).exists()
        await org.stop()
    run(go())


def test_one_fan_out_per_leader_and_at_most_30_items(tmp_path):
    async def go():
        org, ceo = await _org(tmp_path, think_min_s=5, think_max_s=5)
        await _tool(org, ceo, question="Q", items=["a", "b"])
        with pytest.raises(ToolError, match="already have a wide research running"):
            await _tool(org, ceo, question="Q2", items=["c"])
        first = research.running(org, ceo.id)
        org.cancel_task(first.id, by=ceo.id, reason="x")
        await asyncio.sleep(0.05)
        with pytest.raises(ToolError, match="the most is 30"):
            await _tool(org, ceo, question="Q3", items=[f"item {i}" for i in range(31)])
        await _tool(org, ceo, question="Q4", items=[f"item {i}" for i in range(30)])   # 30 is fine
        assert len(_kids(org, research.running(org, ceo.id))) == 30
        await org.stop()
    run(go())


def test_children_stay_out_of_the_leader_briefing(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(MockProvider, "_research_answer",
                            lambda self, t: (json.dumps({"answer": f"ROWVALUE-{t.fanout_item}"}), True))
        org, ceo = await _org(tmp_path, think_min_s=0.3, think_max_s=0.3)
        sent = _record_notify(org)
        t = research.start(org, ceo.id, "Price", ["Alpha", "Beta", "Gamma"])
        text = prompts.briefing(org, ceo, [])
        delegated = text.split("## Work you've delegated that's still open")[1].split("\n\n")[0]
        assert "wide research, 0/3 items done" in delegated and t.id in delegated
        assert "Research 1/3" not in delegated and "UNASSIGNED" not in delegated   # one line, not a row each
        assert "temporary, for wide research" in text
        assert await wait_for(lambda: not t.open)
        assert all("ROWVALUE" in c.result for c in _kids(org, t))
        assert "ROWVALUE" in (org.root / t.fanout["path"]).read_text(encoding="utf-8")
        assert not any("ROWVALUE" in ev.get("text", "") for target, ev in sent if target == ceo.id)
        assert "ROWVALUE" not in prompts.briefing(org, ceo, [ev for target, ev in sent if target == ceo.id])
        await org.stop()
    run(go())


# ---------------------------------------------------------------------------------------------- files
def test_files_written(tmp_path, monkeypatch):
    async def go():
        monkeypatch.setattr(MockProvider, "_research_answer", _script({
            "=HYPERLINK(evil)": (json.dumps({"price": "-5", "turnaround": "@now", "notes": "", "sources": []}), True)}))
        org, ceo = await _org(tmp_path)
        items = ["Alpha", "Beta", "=HYPERLINK(evil)"]
        t = research.start(org, ceo.id, "Price & turnaround?", items, columns=["price", "turnaround"])
        assert await wait_for(lambda: not t.open)
        assert t.fanout["path"] == "research/price-turnaround.md" and t.fanout["csv"] == "research/price-turnaround.csv"
        md = (org.root / t.fanout["path"]).read_text(encoding="utf-8")
        assert md.startswith("# Wide research: Price & turnaround?")
        assert "| Item | price | turnaround | Notes | Sources |" in md
        assert "| Alpha | $5 | 2 days | ok | https://example.com/5 |" in md
        rows = list(csv.reader(io.StringIO((org.root / t.fanout["csv"]).read_text(encoding="utf-8"))))
        assert rows[0] == ["item", "price", "turnaround", "notes", "sources", "status"]
        assert [r[0] for r in rows[1:]] == ["Alpha", "Beta", "'=HYPERLINK(evil)"]   # no formula runs in Excel
        assert rows[3][1:3] == ["'-5", "'@now"]
        # A second run of the same question gets its own file.
        t2 = research.start(org, ceo.id, "Price & turnaround?", ["Alpha"])
        assert t2.fanout["path"] == "research/price-turnaround-2.md"
        assert await wait_for(lambda: not t2.open)
        # The temporary staff are let go once it's over.
        assert await wait_for(lambda: not any(a.alive and a.role_tag == "temp" for a in org.agents.values()), timeout=8)
        await org.stop()
    run(go())


def test_parse_row():
    cols = ["price", "turnaround"]
    r = research.parse_row('{"price": 12, "Turn around": ["2", "days"], "sources": "https://a https://b"}', cols)
    assert r["status"] == "ok" and r["values"] == {"price": "12", "turnaround": "2; days"}
    assert r["sources"] == ["https://a", "https://b"]
    bad = research.parse_row("[1, 2]", cols)
    assert bad["status"] == "unparsed" and bad["notes"] == "[1, 2]"
    assert research.clean_columns("Price, price, notes, ") == ["Price"]
    assert research.clean_columns(None) == ["answer"]
