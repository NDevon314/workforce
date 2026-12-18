"""Eval sets: graders (ReDoS-safe regex, invalid JSON), runs and their comparison, one run at a time, running outside
the task system, the judge, a case from a finished task, leader proposals, persistence, the seed and the API."""
import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for

from workforce import budgets, evals
from workforce.models import Task
from workforce.org import Org, OrgError
from workforce.providers.mock import MockProvider
from workforce.tools import ToolError


async def _org(tmp_path, **cfg_over):
    cfg = make_cfg(tmp_path)
    for k, v in cfg_over.items():
        cfg[k] = v
    org = Org(cfg)
    await org.start(load=False)
    for rt in org.runtimes.values():
        rt.pause()                       # nobody takes turns during the test
    return org


def _script(monkeypatch, answers: dict, calls: list | None = None):
    """Mock eval answers by task title (and the judge's verdict under the key 'judge')."""
    def answer(self, system, messages):
        ask = messages[-1]["content"]
        if calls is not None:
            calls.append((system, ask))
        if "rubric" in system.lower():
            return answers.get("judge", '{"pass": true, "reason": "ok"}')
        return next((v for k, v in answers.items() if f"# Task: {k}" in ask), "no answer")
    monkeypatch.setattr(MockProvider, "one_shot_answer", answer)


def _audit(org):
    path = org.meta / "audit.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


# ------------------------------------------------------------------ graders
def test_graders():
    g = evals.clean_grader({"type": "contains", "values": ["HOLIDAY20", "20%"]})
    assert evals.grade(g, "Use code holiday20 for 20% off") == (True, "Has all of: HOLIDAY20, 20%")
    ok, why = evals.grade(g, "Use code HOLIDAY20 now")
    assert not ok and why == "Missing: 20%"
    n = evals.clean_grader("not_contains: lorem, TODO")
    assert n == {"type": "not_contains", "values": ["lorem", "TODO"]}
    assert evals.grade(n, "Clean copy.")[0] and evals.grade(n, "LOREM ipsum")[1] == "Has: lorem"
    assert evals.clean_grader({"type": "contains", "value": "one\ntwo, three"})["values"] == ["one", "two, three"]
    m = evals.clean_grader("max_words: 5")
    assert evals.grade(m, "one two three four five") == (True, "5 words (limit 5)")
    assert not evals.grade(m, "one two three four five six")[0]
    j = evals.clean_grader({"type": "json_keys", "keys": ["title", "tags"]})
    assert evals.grade(j, '{"title": "Mug", "tags": ["a"]}') == (True, "JSON has all keys")
    assert evals.grade(j, '```json\n{"title": "Mug", "tags": []}\n```')[0], "one fenced block is fine"
    ok, why = evals.grade(j, '{"title": "Mug"}')
    assert not ok and why == "JSON is missing keys: tags"
    ok, why = evals.grade(j, "Here you go: {title: Mug}")
    assert not ok and why.startswith("Not valid JSON")
    ok, why = evals.grade(j, '["title", "tags"]')
    assert not ok and "not an object" in why
    assert not evals.grade(j, "")[0]
    r = evals.clean_grader({"type": "regex", "pattern": r"\bcode [A-Z]+\d+\b"})
    assert evals.grade(r, "use CODE holiday20 today")[0], "regex is case-insensitive"
    assert evals.grade(r, "no code here") == (False, "No match for the regex")
    t0 = time.monotonic()
    assert not evals.grade(evals.clean_grader(r"regex: x+y"), "x" * 100_000)[0], "only the start of a long answer"
    assert time.monotonic() - t0 < 3
    jd = evals.clean_grader("judge: Friendly and mentions the discount")
    assert jd == {"type": "judge", "rubric": "Friendly and mentions the discount"}
    assert evals.describe(g) == "contains: HOLIDAY20, 20%" and evals.describe(m) == "at most 5 words"
    for bad in ("sparkles: x", "no colon here", {"type": "contains"}, {"type": "max_words", "max": "lots"},
                {"type": "max_words", "max": 0}, {"type": "json_keys"}, {"type": "judge"}, {"type": "regex"},
                {"type": "regex", "pattern": "(unclosed"}, {"type": "regex", "pattern": "x" * 400}, 42):
        with pytest.raises(OrgError):
            evals.clean_grader(bad)


def test_regex_redos_guard():
    with pytest.raises(OrgError, match="repeats a repeat"):
        evals.clean_grader({"type": "regex", "pattern": r"(a+)+$"})
    with pytest.raises(OrgError, match="repeats a repeat"):
        evals.clean_grader(r"regex: (\w+\s?)*$")
    evals.probe_regex(r"\d{3}-\d{4}")                    # a normal pattern gets through the probe
    with pytest.raises(OrgError, match="too slow"):      # slow without a nested repeat: caught by the probe
        evals.probe_regex(r"(a|aa)*c")


def test_judge_verdict_parsing():
    assert evals.parse_verdict('{"pass": false, "reason": "No discount"}') == (False, "No discount")
    assert evals.parse_verdict('Sure.\n```json\n{"pass": true, "reason": "Good"}\n```') == (True, "Good")
    assert evals.parse_verdict("PASS - friendly and correct")[0] is True
    assert evals.parse_verdict("I think so?")[0] is None


# ------------------------------------------------------------------ runs
def test_run_is_recorded_and_compared(tmp_path, monkeypatch):
    async def go():
        org = await _org(tmp_path)
        s = evals.add_set(org, "copy-basics", role="Copywriter", target="local")
        a = evals.add_case(org, s["id"], "Sale", "Announce the sale with code HOLIDAY20.", "contains: HOLIDAY20")
        b = evals.add_case(org, s["id"], "Tagline", "One short tagline.", {"type": "max_words", "max": 6})
        c = evals.add_case(org, s["id"], "Listing", "JSON with title.", {"type": "json_keys", "keys": ["title"]})
        _script(monkeypatch, {"Sale": "Use HOLIDAY20! " + "x" * 3000, "Tagline": "Warm light, slow evenings.",
                              "Listing": "not json"})
        r1 = await evals.run_set(org, s["id"])
        assert r1["tier"] == "local" and r1["status"] == "done" and r1["as"] == "Copywriter"
        assert [x["status"] for x in r1["results"]] == ["pass", "pass", "fail"]
        assert (r1["passed"], r1["failed"], r1["pass_rate"]) == (2, 1, round(2 / 3, 4))
        res = r1["results"][0]
        assert len(res["output"]) == evals.MAX_OUTPUT and res["tokens"] > 0 and res["duration_s"] >= 0
        assert res["case_id"] == a["id"] and r1["model"] and r1["tokens"] > 0
        assert r1["results"][2]["reason"].startswith("Not valid JSON")
        assert evals.running(org) is None, "the lock is released"
        _script(monkeypatch, {"Sale": "Big sale!", "Tagline": "Warm light.", "Listing": '{"title": "Mug"}'})
        r2 = await evals.run_set(org, s["id"], tier="junior")
        assert r2["tier"] == "junior"
        d = evals.detail(org, s["id"])
        assert [x["id"] for x in d["runs"]] == [r2["id"], r1["id"]], "newest first"
        cmp = d["comparison"]
        assert cmp["prev_run_id"] == r1["id"] and cmp["prev_tier"] == "local"
        assert cmp["change"] == round(r2["pass_rate"] - r1["pass_rate"], 4) == 0.0
        assert [x["title"] for x in cmp["newly_failing"]] == ["Sale"] and cmp["newly_failing"][0]["reason"] == "Missing: HOLIDAY20"
        assert [x["title"] for x in cmp["newly_passing"]] == ["Listing"]
        assert d["runs"][1]["vs_prev"] is None
        summ = evals.set_summary(org, s)
        assert summ["last"]["pass_rate"] == r2["pass_rate"] and summ["newly_failing"] == 1 and summ["change"] == 0.0
        feed = [f.text for f in org.feed if f.text.startswith("Eval \"copy-basics\"")]
        assert "Newly failing: Sale" in feed[-1] and "vs the last run on local" in feed[-1]
        audit = [e for e in _audit(org) if e["action"] == "eval_run"]
        assert len(audit) == 2 and audit[-1]["entity"]["name"] == "copy-basics" and audit[-1]["detail"]["newly_failing"] == ["Sale"]
        for _ in range(evals.MAX_RUNS + 3):
            await evals.run_set(org, s["id"])
        assert len(evals.runs_of(org, s["id"])) == evals.MAX_RUNS, "only the last 20 runs are kept"
        assert b["id"] and c["id"]
        await org.stop()
    run(go())


def test_one_run_at_a_time(tmp_path, monkeypatch):
    async def go():
        org = await _org(tmp_path)
        org.cfg["mock"]["think_min_s"] = org.cfg["mock"]["think_max_s"] = 0.3
        s = evals.add_set(org, "a", target="local")
        evals.add_case(org, s["id"], "One", "x", "contains: x")
        s2 = evals.add_set(org, "b", target="local")
        evals.add_case(org, s2["id"], "Two", "y", "contains: y")
        st = evals.start_run(org, s["id"])
        assert st["set_id"] == s["id"] and st["total"] == 1
        with pytest.raises(OrgError, match="already going"):
            evals.start_run(org, s2["id"])
        with pytest.raises(OrgError, match="already going"):
            await evals.run_set(org, s["id"])
        with pytest.raises(OrgError, match="is running"):
            evals.delete_set(org, s["id"])
        assert await wait_for(lambda: evals.running(org) is None, timeout=10)
        assert len(evals.runs_of(org, s["id"])) == 1
        evals.start_run(org, s2["id"])        # free again
        assert await wait_for(lambda: evals.running(org) is None, timeout=10)
        empty = evals.add_set(org, "empty")
        with pytest.raises(OrgError, match="no cases"):
            evals.start_run(org, empty["id"])
        assert evals.running(org) is None, "a refused run doesn't hold the lock"
        await org.stop()
    run(go())


def test_runs_outside_the_task_system(tmp_path, monkeypatch):
    async def go():
        org = await _org(tmp_path)
        ceo = org.top_leaders()[0]
        writer = org.hire(kind="worker", tier="junior", title="Copywriter", specialty="Etsy listings", parent_id=ceo.id,
                          by="human")
        org.runtimes[writer.id].pause()
        writer.guidance = "Always write in British English."
        org.lessons.append({"id": "ls_1", "topic": "copy", "text": "Name the discount code in the first sentence.",
                            "ts": time.time(), "triggers": ["discount"]})
        woken = []
        for rt in org.runtimes.values():
            monkeypatch.setattr(rt, "wake", lambda rt=rt: woken.append(rt.agent.id))
        calls = []
        _script(monkeypatch, {"Sale": "HOLIDAY20 saves you 20%."}, calls)
        s = evals.add_set(org, "copy", role="Copywriter", target="Copywriter")
        evals.add_case(org, s["id"], "Sale", "Write a discount announcement.", "contains: HOLIDAY20")
        before_files = sorted(p.relative_to(org.root).as_posix() for p in org.root.rglob("*")
                              if ".workforce" not in p.parts)
        tasks, inboxes = dict(org.tasks), {a.id: list(a.inbox) for a in org.agents.values()}
        tokens = {a.id: a.tokens_in + a.tokens_out for a in org.agents.values()}
        r = await evals.run_set(org, s["id"])
        assert r["tier"] == "junior" and r["as"] == "Copywriter", "the target's tier and title"
        assert org.tasks == tasks, "no task is created"
        assert woken == [] and {a.id: list(a.inbox) for a in org.agents.values()} == inboxes, "nobody is woken"
        assert {a.id: a.tokens_in + a.tokens_out for a in org.agents.values()} == tokens, "no agent is charged"
        after_files = sorted(p.relative_to(org.root).as_posix() for p in org.root.rglob("*")
                             if ".workforce" not in p.parts)
        assert after_files == before_files, "nothing is written to the workspace"
        system, ask = calls[0]
        assert "Copywriter" in system and "Etsy listings" in system and "no tools" in system.lower()
        assert "British English" in system, "the worker's coaching notes are in"
        assert "Name the discount code" in system, "playbook lessons that match the task are in"
        assert "# Task: Sale" in ask and "Write a discount announcement." in ask
        assert not any(a.title == "Eval: copy" for a in org.agents.values())
        await org.stop()
    run(go())


def test_local_runs_queue_for_the_gpu(tmp_path, monkeypatch):
    async def go():
        org = await _org(tmp_path)
        org.cfg["tiers"]["local"]["provider"] = "ollama"     # a real local brain (not the mock)
        used = []

        class FakeUse:
            def __init__(self, kind, model=None, **kw):
                used.append((kind, model, kw.get("who")))

            async def __aenter__(self):
                raise RuntimeError("no machines in this test")

            async def __aexit__(self, *a):
                return False
        monkeypatch.setattr(org.compute, "use", FakeUse)
        s = evals.add_set(org, "local-check", target="local")
        evals.add_case(org, s["id"], "One", "x", "contains: x")
        r = await evals.run_set(org, s["id"])
        assert used and used[0][0] == "ollama" and used[0][2] == "Eval: local-check", "it asks compute for the GPU"
        res = r["results"][0]
        assert res["status"] == "error" and "model call failed" in res["reason"]
        assert r["pass_rate"] is None and r["errors"] == 1, "a failed call isn't counted as a fail"
        await org.stop()
    run(go())


def test_tiers_and_budgets(tmp_path, monkeypatch):
    async def go():
        org = await _org(tmp_path)
        s = evals.add_set(org, "x", target="junior")
        evals.add_case(org, s["id"], "One", "x", "contains: demo")
        with pytest.raises(OrgError, match="whole agent"):
            await evals.run_set(org, s["id"], tier="coder")
        with pytest.raises(OrgError, match="No tier"):
            await evals.run_set(org, s["id"], tier="nope")
        budgets.set_budget(org, None, tokens=10)
        b = budgets.Budget(org, None)
        b.state["tokens"] = 50
        with pytest.raises(OrgError, match="company budget is used up"):
            await evals.run_set(org, s["id"])
        r = await evals.run_set(org, s["id"], tier="local")     # local is free: still runs
        assert r["results"][0]["status"] == "pass"
        budgets.set_budget(org, None, tokens=None)
        budgets.set_budget(org, None, tokens=1_000_000)
        b.state["tokens"] = 0
        r = await evals.run_set(org, s["id"])
        assert r["tier"] == "junior" and b.state["tokens"] == r["tokens"] > 0, "Claude tokens count on the company budget"
        assert org.claude_usage["tokens"] >= r["tokens"]
        org.set_brain_mode("local", "testing")
        with pytest.raises(OrgError, match="local mode"):
            await evals.run_set(org, s["id"])
        await org.stop()
    run(go())


def test_judge_runs_or_is_skipped(tmp_path, monkeypatch):
    async def go():
        org = await _org(tmp_path)
        s = evals.add_set(org, "judged", target="local")
        evals.add_case(org, s["id"], "Note", "A thank-you note.", "judge: Warm, under 50 words, signs off")
        _script(monkeypatch, {"Note": "Thanks so much! - Ana", "judge": '{"pass": false, "reason": "Too short"}'})
        assert org.claude_via is None
        r = await evals.run_set(org, s["id"])
        res = r["results"][0]
        assert res["status"] == "skipped" and "Claude has no room" in res["reason"] and "isn't connected" in res["reason"]
        assert r["pass_rate"] is None and r["skipped"] == 1 and res["output"] == "Thanks so much! - Ana"
        org.claude_via = "login"
        r = await evals.run_set(org, s["id"])
        assert r["results"][0]["status"] == "fail" and r["results"][0]["reason"] == "Judge: Too short"
        _script(monkeypatch, {"Note": "Thanks so much! - Ana", "judge": "PASS warm and short"})
        r = await evals.run_set(org, s["id"])
        assert r["results"][0]["status"] == "pass"
        org.set_brain_mode("local", "testing")
        r = await evals.run_set(org, s["id"])
        assert r["results"][0]["status"] == "skipped" and "local mode" in r["results"][0]["reason"]
        await org.stop()
    run(go())


# ------------------------------------------------------------------ making cases
def test_case_from_task(tmp_path):
    async def go():
        org = await _org(tmp_path)
        s = evals.add_set(org, "from-tasks")
        t = Task("tk_done1", "Holiday banner copy", "Write banner copy for the holiday sale.", "human", status="done",
                 result="Banner copy: Holiday sale, 20% off with HOLIDAY20. HOLIDAY20 works until Friday.")
        org.tasks[t.id] = t
        c = evals.case_from_task(org, s["id"], t.id)
        assert c["input"] == {"title": "Holiday banner copy", "instructions": "Write banner copy for the holiday sale."}
        assert c["grader"]["type"] == "contains" and "HOLIDAY20" in c["grader"]["values"] and c["suggested"]
        assert c["source"] == "task tk_done1"
        evals.update_case(org, s["id"], c["id"], grader="contains: HOLIDAY20, 20%")
        assert not c["suggested"], "edited by the boss"
        open_t = Task("tk_open1", "Still going", "x", "human", status="in_progress")
        org.tasks[open_t.id] = open_t
        with pytest.raises(OrgError, match="isn't finished"):
            evals.case_from_task(org, s["id"], open_t.id)
        with pytest.raises(OrgError, match="No task"):
            evals.case_from_task(org, s["id"], "tk_nope")
        empty = Task("tk_done2", "Order page", "Build it.", "human", status="done", result="")
        org.tasks[empty.id] = empty
        assert evals.case_from_task(org, s["id"], empty.id)["grader"]["values"] == ["Order"]
        await org.stop()
    run(go())


async def _call(org, agent, tool, args):
    rt = org.runtimes[agent.id]
    return await rt.tools[tool].handler(rt, args)


def test_propose_approve_decline(tmp_path):
    async def go():
        org = await _org(tmp_path)
        ceo = org.top_leaders()[0]
        assert "propose_eval_case" in org.runtimes[ceo.id].tools
        spec = org.runtimes[ceo.id].tools["propose_eval_case"].spec()
        assert len(json.dumps(spec)) < 900, "short: local leaders have 16k of context"
        out = await _call(org, ceo, "propose_eval_case", {"set_name": "copy-basics", "title": "Sale banner",
                                                          "instructions": "Banner for the sale, code HOLIDAY20.",
                                                          "grader": "contains: HOLIDAY20"})
        q = next(q for q in org.questions.values() if q.text.startswith(evals.PROPOSAL_HEAD))
        assert q.id in out and q.to_id == "human"
        assert "(a new set)" in q.text and "Grader: contains: HOLIDAY20" in q.text and "A) Add" in q.text
        assert org.eval_sets == [], "nothing is added before the boss says so"
        with pytest.raises(ToolError, match="already waiting"):
            await _call(org, ceo, "propose_eval_case", {"set_name": "COPY-BASICS", "title": "sale banner",
                                                        "instructions": "x", "grader": "contains: x"})
        with pytest.raises(ToolError, match="repeats a repeat"):
            await _call(org, ceo, "propose_eval_case", {"set_name": "x", "title": "t", "instructions": "i",
                                                        "grader": "regex: (a+)+"})
        with pytest.raises(ToolError, match="type: value"):
            await _call(org, ceo, "propose_eval_case", {"set_name": "x", "title": "t", "instructions": "i",
                                                        "grader": "make it good"})
        ceo.inbox.clear()
        org.answer(q.id, by="human", answer="A")
        s = evals.find(org, "copy-basics")
        assert s and [c["input"]["title"] for c in s["cases"]] == ["Sale banner"]
        assert s["cases"][0]["grader"] == {"type": "contains", "values": ["HOLIDAY20"]}
        assert "proposed by" in s["cases"][0]["source"]
        assert any("added your eval case" in e["text"] for e in ceo.inbox)
        with pytest.raises(ToolError, match="already has a case"):
            await _call(org, ceo, "propose_eval_case", {"set_name": "copy-basics", "title": "Sale banner",
                                                        "instructions": "x", "grader": "max_words: 9"})
        await _call(org, ceo, "propose_eval_case", {"set_name": "copy-basics", "title": "Tagline",
                                                    "instructions": "x", "grader": "max_words: 9"})
        q2 = org.open_questions_from(ceo.id)[-1]
        assert "(a new set)" not in q2.text
        org.answer(q2.id, by="human", answer="B) Don't add it")
        assert len(s["cases"]) == 1 and any("don't add your eval case" in e["text"] for e in ceo.inbox)
        await _call(org, ceo, "propose_eval_case", {"set_name": "copy-basics", "title": "Footer",
                                                    "instructions": "x", "grader": "max_words: 9"})
        q3 = org.open_questions_from(ceo.id)[-1]
        org.answer(q3.id, by="human", answer="Only with a 5 word limit")
        assert len(s["cases"]) == 1 and any("5 word limit" in e["text"] for e in ceo.inbox)
        assert not org.eval_proposals
        acts = [(e["action"], e["actor"]["id"]) for e in _audit(org) if e["action"].startswith("eval_")]
        assert ("eval_set_add", "human") in acts and ("eval_case_add", "human") in acts
        await org.stop()
    run(go())


# ------------------------------------------------------------------ persistence and the seed
def test_restart_persistence(tmp_path, monkeypatch):
    async def go():
        org = await _org(tmp_path)
        ceo = org.top_leaders()[0]
        s = evals.add_set(org, "copy", role="Copywriter", target="local")
        c = evals.add_case(org, s["id"], "Sale", "x", {"type": "regex", "pattern": r"HOLIDAY\d+"})
        _script(monkeypatch, {"Sale": "HOLIDAY20"})
        r = await evals.run_set(org, s["id"])
        q = evals.propose(org, ceo.id, "copy", "Tagline", "y", "max_words: 8")
        await org.stop()
        org2 = Org(make_cfg(tmp_path))
        await org2.start(load=True)
        s2 = evals.get(org2, s["id"])
        assert (s2["name"], s2["role"], s2["target"], s2["cases"][0]["id"], s2["cases"][0]["grader"]["pattern"]) == \
            ("copy", "Copywriter", "local", c["id"], r"HOLIDAY\d+")
        assert [x["id"] for x in evals.runs_of(org2, s["id"])] == [r["id"]]
        assert evals.runs_of(org2, s["id"])[0]["results"][0]["status"] == "pass"
        assert q.id in org2.eval_proposals and org2.questions[q.id].status == "open"
        org2.answer(q.id, by="human", answer="yes")
        assert [x["input"]["title"] for x in s2["cases"]] == ["Sale", "Tagline"], "a proposal answered after a restart"
        assert org2.eval_running is None
        await org2.stop()
        path = org2.meta / "state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data.pop("eval_sets")                      # a save from before eval sets existed
        data.pop("eval_proposals")
        path.write_text(json.dumps(data), encoding="utf-8")
        org3 = Org(make_cfg(tmp_path))
        await org3.start(load=True)
        assert org3.eval_sets == [] and org3.eval_proposals == {}
        await org3.stop()
        assert evals.load([{"name": "ok", "cases": [{"input": {"title": "t"}, "grader": "sparkles: x"},
                                                    {"input": {"title": "u"}, "grader": "max_words: 3"}]},
                           {"no": "name"}, "junk"])[0]["cases"][0]["input"]["title"] == "u"
    run(go())


def test_seed_only_when_asked_and_empty(tmp_path):
    async def go():
        org = await _org(tmp_path / "a")
        assert org.eval_sets == [], "off by default: live businesses are untouched"
        await org.stop()
        org = await _org(tmp_path / "b", evals={"seed_example": True})
        assert [s["name"] for s in org.eval_sets] == [evals.SEED_NAME] and len(org.eval_sets[0]["cases"]) == 3
        assert {c["grader"]["type"] for c in org.eval_sets[0]["cases"]} == {"max_words", "contains", "json_keys"}
        r = await evals.run_set(org, org.eval_sets[0]["id"])
        assert r["status"] == "done" and r["passed"] == 3, "the mock brain's demo answers pass the example"
        await org.stop()
        cfg = make_cfg(tmp_path / "b")
        cfg["evals"] = {"seed_example": True}
        org2 = Org(cfg)
        await org2.start(load=True)
        assert len(org2.eval_sets) == 1, "not seeded twice"
        await org2.stop()
        org3 = await _org(tmp_path / "c", evals={"seed_example": True})
        sid = org3.eval_sets[0]["id"]
        evals.delete_set(org3, sid)
        evals.add_set(org3, "mine")
        assert evals.seed_example(org3) is None, "a business with eval sets isn't seeded"
        await org3.stop()
    run(go())


# ------------------------------------------------------------------ API
def test_api_routes(tmp_path, monkeypatch):
    from workforce.server import create_app
    evil = {"Origin": "https://evil.example"}
    _script(monkeypatch, {"Sale": "Code HOLIDAY20", "Tag": "short"})
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        lst = c.get("/api/evals").json()
        assert lst["sets"] == [] and "local" in lst["tiers"] and "coder" not in lst["tiers"] and "judge" in lst["graders"]
        assert c.post("/api/evals", json={"name": "x"}, headers=evil).status_code == 403
        r = c.post("/api/evals", json={"name": "copy", "role": "Copywriter", "target": "local"})
        assert r.status_code == 200, r.text
        sid = r.json()["id"]
        assert c.post("/api/evals", json={"name": "COPY"}).status_code == 400, "names are unique"
        assert c.post("/api/evals", json={"name": "  "}).status_code == 400
        assert c.patch(f"/api/evals/{sid}", json={"role": "Writer"}).json()["role"] == "Writer"
        assert c.patch("/api/evals/ev_nope", json={"role": "x"}).status_code == 404
        assert c.post(f"/api/evals/{sid}/run", json={}).status_code == 400, "no cases yet"
        a = c.post(f"/api/evals/{sid}/cases", json={"title": "Sale", "instructions": "x",
                                                    "grader": {"type": "contains", "values": ["HOLIDAY20"]}})
        assert a.status_code == 200, a.text
        b = c.post(f"/api/evals/{sid}/cases", json={"title": "Tag", "grader": "max_words: 3"}).json()
        assert c.post(f"/api/evals/{sid}/cases", json={"title": "Bad", "grader": {"type": "regex", "pattern": "(a+)+"}}).status_code == 400
        assert c.post(f"/api/evals/{sid}/cases", json={"title": "Bad", "grader": "max_words: lots"}).status_code == 400
        assert c.post(f"/api/evals/{sid}/cases", json={"title": "x", "grader": "contains: y"}, headers=evil).status_code == 403
        e = c.patch(f"/api/evals/{sid}/cases/{b['id']}", json={"grader": {"type": "max_words", "value": "4"}})
        assert e.status_code == 200 and e.json()["grader"] == {"type": "max_words", "max": 4}
        assert c.patch(f"/api/evals/{sid}/cases/ec_nope", json={"title": "x"}).status_code == 404
        t = Task("tk_api1", "Shop FAQ", "Write the FAQ.", "human", status="done", result="FAQ about shipping shipping.")
        org.tasks[t.id] = t
        f = c.post(f"/api/evals/{sid}/cases/from_task/{t.id}")
        assert f.status_code == 200 and f.json()["grader"]["values"][0] == "shipping" and f.json()["suggested"]
        assert c.post(f"/api/evals/{sid}/cases/from_task/tk_nope").status_code == 404
        assert c.delete(f"/api/evals/{sid}/cases/{f.json()['id']}").json() == {"ok": True}
        assert c.post(f"/api/evals/{sid}/run", json={"tier": "coder"}).status_code == 400
        assert c.post(f"/api/evals/{sid}/run", json={}, headers=evil).status_code == 403
        go = c.post(f"/api/evals/{sid}/run", json={"tier": "local"})
        assert go.status_code == 200 and go.json()["running"]["set_id"] == sid, "returns at once"
        busy = c.post(f"/api/evals/{sid}/run", json={})
        assert busy.status_code in (200, 409)        # 409 while the first one is still going
        deadline = time.time() + 15
        while c.get(f"/api/evals/{sid}").json()["running"] and time.time() < deadline:
            time.sleep(0.05)
        d = c.get(f"/api/evals/{sid}").json()
        assert d["runs"] and d["runs"][-1]["tier"] == "local" and d["set"]["name"] == "copy"
        assert d["runs"][-1]["results"][0]["status"] == "pass"
        if busy.status_code == 200:
            assert d["comparison"] is not None
        while c.post(f"/api/evals/{sid}/run", json={}).status_code == 409 and time.time() < deadline:
            time.sleep(0.05)
        while c.get(f"/api/evals/{sid}").json()["running"] and time.time() < deadline:
            time.sleep(0.05)
        d = c.get(f"/api/evals/{sid}").json()
        cmp = d["comparison"]
        assert cmp and cmp["prev_run_id"] == d["runs"][1]["id"] and "newly_failing" in cmp and "change" in cmp
        lst = c.get("/api/evals").json()["sets"][0]
        assert lst["last"]["pass_rate"] == 1.0 and lst["runs"] >= 2 and lst["change"] == 0.0
        assert c.get("/api/evals/ev_nope").status_code == 404
        assert c.delete(f"/api/evals/{sid}", headers=evil).status_code == 403
        assert c.delete(f"/api/evals/{sid}").json() == {"ok": True}
        assert c.delete(f"/api/evals/{sid}").status_code == 404
        acts = {e["action"] for e in _audit(org)}
        assert {"eval_set_add", "eval_set_edit", "eval_case_add", "eval_case_edit", "eval_case_delete", "eval_run",
                "eval_set_delete"} <= acts
        named = next(e for e in _audit(org) if e["action"] == "eval_case_edit")
        assert named["entity"]["name"] == "copy: Tag"


def test_api_run_conflict_is_409(tmp_path, monkeypatch):
    from workforce.server import create_app
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        sid = c.post("/api/evals", json={"name": "slow", "target": "local"}).json()["id"]
        c.post(f"/api/evals/{sid}/cases", json={"title": "One", "grader": "contains: demo"})
        org.eval_running = {"set_id": "ev_other", "name": "other", "tier": "local"}   # someone else's run
        r = c.post(f"/api/evals/{sid}/run", json={})
        assert r.status_code == 409 and "already going" in r.json()["detail"]
        org.eval_running = None
