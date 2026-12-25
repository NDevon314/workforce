"""Regular briefings for the boss (boss_brief.py): the facts, the schedule, the wording and its fallback."""
import asyncio
import json
import threading
import time

import pytest
from conftest import make_cfg, run
from fastapi.testclient import TestClient

from workforce import boss_brief as bb
from workforce import push
from workforce.models import Directive, Question, Task
from workforce.org import Org, OrgError
from workforce.providers.mock import MockProvider
from workforce.server import create_app

T0 = time.time()
H = 3600
GOOD = "Done: The catalogue is written.\nNow: The shop page is being built.\nNext: Product photos."


def make_org(tmp_path, **over):
    cfg = make_cfg(tmp_path)
    cfg["briefings"].update(over)
    return Org(cfg, company_id="g", company_name="Corner Shop")


def task(org, tid, title, status, ts=T0, **kw):
    org.tasks[tid] = Task(tid, title, "", "ag_x", status=status, created_ts=ts, updated_ts=ts, **kw)


def busy(org):
    task(org, "tk_aaaaaa", "Write the shop concept", "done", result="One page, saved.")
    task(org, "tk_bbbbbb", "Build the prototype (tk_aaaaaa)", "in_progress")
    task(org, "tk_cccccc", "Photograph the products", "queued")


def says(monkeypatch, text):
    asked = []
    monkeypatch.setattr(MockProvider, "one_shot_answer", lambda self, system, messages: asked.append(messages[-1]["content"]) or text)
    return asked


def sent(org):
    return [f for f in org.feed if f.kind == "briefing"]


def test_the_plain_version_is_built_from_the_records(tmp_path):
    org = make_org(tmp_path, tier="")
    busy(org)
    task(org, "tk_dddddd", "Make the trailer", "failed")
    org.goals.append({"id": "gl_1", "text": "Prototype playable", "metric": "levels", "target": 3, "current": 1, "status": "open",
                      "updated_ts": T0})
    item = run(bb.brief(org, T0 + 1))
    lines = item.text.splitlines()
    assert lines[0].startswith("**Done:** Prototype playable: 1 of 3 levels and 1 more. Didn't work: Make the trailer")
    assert lines[1:] == ["**Now:** Build the prototype.", "**Next:** Photograph the products."]
    q = Question("q_1", "ag_x", "human", "Which art style?\nA) Plain\nB) Bold", ts=T0 + 5)
    org.questions["q_1"] = q
    item = run(bb.brief(org, T0 + 10))
    assert item.text.splitlines()[0] == "**Done:** Nothing finished since the last briefing."
    assert item.text.splitlines()[-1] == "**Waiting on you:** Which art style?"
    assert len(org.questions) == 1 and not any(a.inbox for a in org.agents.values())


def test_the_models_words_are_used_only_when_they_hold_up(tmp_path, monkeypatch):
    org = make_org(tmp_path)
    busy(org)
    asked = says(monkeypatch, GOOD)
    item = run(bb.brief(org, T0 + 1))
    assert item.text == ("**Done:** The catalogue is written.\n**Now:** The shop page is being built.\n"
                         "**Next:** Product photos.")
    assert "Write the shop concept (result: One page, saved)" in asked[0] and "tk_" not in asked[0]
    for bad in ("Here you go!", GOOD.replace("Product photos", "Product photos by 15 January"), "Done: x\nNow: y",
                GOOD + "x" * 400):
        org.boss_briefs = {}
        says(monkeypatch, bad)
        assert "Write the shop concept" in run(bb.brief(org, T0 + 1)).text


def test_no_model_still_gives_a_briefing(tmp_path, monkeypatch):
    org = make_org(tmp_path)
    busy(org)

    async def down(*a, **k):
        raise RuntimeError("limit reached")
    monkeypatch.setattr("workforce.evals._call", down)
    assert "Write the shop concept" in run(bb.brief(org, T0 + 1)).text
    monkeypatch.setattr("workforce.evals._call", None)      # never reached once the budget is spent
    monkeypatch.setattr(org, "_over_budget", lambda a: True)
    org.boss_briefs = {}
    assert run(bb.brief(org, T0 + 1))


def test_it_stays_short(tmp_path, monkeypatch):
    org = make_org(tmp_path, tier="")
    for i in range(40):
        for s in ("done", "failed", "in_progress", "queued"):
            task(org, f"tk_{s}{i}", f"{s} " + "a very long task title " * 20, s)
    for i in range(5):
        org.questions[f"q_{i}"] = Question(f"q_{i}", "ag_x", "human", "Long question " * 60)
    text = run(bb.brief(org, T0 + 1)).text
    assert len(text.splitlines()) == 4 and all(len(ln) < 440 for ln in text.splitlines())
    monkeypatch.setitem(org.cfg["briefings"], "tier", "junior")
    says(monkeypatch, "\n".join(f"{k}: " + "word " * 45 for k in ("Done", "Now", "Next")))
    org.boss_briefs = {}
    assert all(len(ln) < 440 for ln in run(bb.brief(org, T0 + 1)).text.splitlines())


def test_a_line_from_the_model_is_never_cut(tmp_path, monkeypatch):
    org = make_org(tmp_path, tier="junior")
    task(org, "tk_1", "Plant the garden", "done")
    line = ("The garden plan is finished, with the paths, beds and pond now agreed. The tool shed has a new door and roof, and "
            "the new seed packets for spring and autumn are ready to print")
    says(monkeypatch, f"Done: {line}\nNow: Nothing is in progress\nNext: Nothing is lined up")
    text = run(bb.brief(org, T0 + 1)).text
    assert line + "." in text and "\u2026" not in text


def test_one_interval_after_work_starts_then_only_when_something_changed(tmp_path):
    async def go():
        org = make_org(tmp_path, tier="")
        assert await bb.tick(org, T0) is None and not org.boss_briefs.get("next_ts")      # no work: no clock
        busy(org)
        await bb.tick(org, T0)
        assert org.boss_briefs["next_ts"] == T0 + bb.FIRST_S, "the first one comes soon: the start is the busiest stretch"
        assert await bb.tick(org, T0 + bb.FIRST_S - 60) is None
        assert await bb.tick(org, T0 + bb.FIRST_S)
        first = T0 + bb.FIRST_S
        assert org.boss_briefs["next_ts"] == first + 2 * H, "after that, one interval apart"
        assert await bb.tick(org, first + 2 * H) is None          # the same work, nothing new
        org.tasks["tk_bbbbbb"].status, org.tasks["tk_bbbbbb"].updated_ts = "done", first + 3 * H
        org.tasks["tk_cccccc"].status, org.tasks["tk_cccccc"].updated_ts = "cancelled", first + 3 * H
        last = await bb.tick(org, first + 4 * H)                  # the work is finished: one last briefing, then quiet
        assert "Build the prototype" in last.text and "shop concept" not in last.text
        assert not org.boss_briefs["next_ts"] and await bb.tick(org, first + 6 * H) is None
        assert len(sent(org)) == 2
    run(go())


def test_paused_or_off_sends_nothing(tmp_path, monkeypatch):
    async def go():
        org = make_org(tmp_path)
        busy(org)
        await bb.tick(org, T0)
        org.halted = True
        assert await bb.tick(org, T0 + 2 * H) is None
        monkeypatch.setattr("workforce.evals._call", None)        # asked by hand while paused: no model runs
        assert "Paused, nobody is working" in (await bb.brief(org, T0 + 2 * H, force=True)).text
        org.halted = False
        bb.set_every(org, "off")
        assert await bb.tick(org, T0 + 9 * H) is None and not org.boss_briefs["next_ts"]
    run(go())


def test_a_restart_keeps_the_clock_and_missed_ones_become_one(tmp_path):
    async def go():
        org = make_org(tmp_path, tier="")
        busy(org)
        await bb.tick(org, T0)
        org.save_state()
        org = make_org(tmp_path, tier="")
        org.load_state()
        assert org.boss_briefs["next_ts"] == T0 + bb.FIRST_S
        assert await bb.tick(org, T0 + 20 * H) is None            # closed all night: not on opening, and only one
        assert org.boss_briefs["next_ts"] == T0 + 20 * H + bb.MISSED_S
        assert await bb.tick(org, T0 + 20.5 * H)
        assert org.boss_briefs["next_ts"] == T0 + 22.5 * H and len(sent(org)) == 1
    run(go())


def test_old_saved_state_loads(tmp_path):
    org = make_org(tmp_path)
    busy(org)
    org.save_state()
    p = org.meta / "state.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    del data["boss_briefs"]
    p.write_text(json.dumps(data), encoding="utf-8")
    org = make_org(tmp_path)
    assert org.load_state() and org.boss_briefs == {} and org.settings()["briefings_every"] == "2h"


def test_the_final_report_isnt_told_twice(tmp_path):
    org = make_org(tmp_path, tier="")
    d = org.directives["dr_1"] = Directive("dr_1", "Make a game", "ag_x", status="closed")
    task(org, "tk_aaaaaa", "Write the shop concept", "done", directive_id="dr_1")
    org._feed("report", "The shop concept is done.", directive_id="dr_1")
    assert run(bb.brief(org, T0 + 1)) is None
    task(org, "tk_bbbbbb", "Build the prototype", "in_progress")
    assert run(bb.brief(org, T0 + 1)).text.startswith("**Done:** The shop concept is done.\n"), "said again, not pointed at"
    d.status, org.boss_briefs = "open", {}                        # a mid-way report may not cover it: still told
    assert "Write the shop concept" in run(bb.brief(org, T0 + 1)).text


def test_the_chief_of_staff_knows_about_briefings(tmp_path):
    org = make_org(tmp_path)
    assert "routine progress" in bb.prompt_line(org)
    org.boss_briefs["every"] = "off"
    assert bb.prompt_line(org) == ""


def test_config_values(tmp_path):
    from workforce.config import validate
    cfg = make_cfg(tmp_path)
    for ok in ("daily", "1h", False):
        cfg["briefings"]["every"] = ok
        validate(cfg)
    for bad in ({"every": "3 days"}, "2h"):
        cfg["briefings"] = bad
        with pytest.raises(ValueError, match="briefings.every"):
            validate(cfg)


def test_the_api_changes_it_per_business_and_briefs_now(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        other = c.post("/api/companies", json={"name": "Bike Shop"}).json()["id"]
        assert c.post("/api/briefings", json={"every": "4h"}).json() == {"ok": True, "every": "4h"}
        assert c.get("/api/state").json()["settings"]["briefings_every"] == "4h"
        assert c.get("/api/state", headers={"X-Company": other}).json()["settings"]["briefings_every"] == "2h"
        assert c.post("/api/briefings", json={"every": "often"}).status_code == 400
        item = c.post("/api/briefings/now").json()
        assert item["kind"] == "briefing" and item["text"].startswith("**Done:** ")
        assert c.get("/api/state").json()["questions"] == []


def test_a_second_click_while_one_is_written_is_refused(tmp_path):
    org = make_org(tmp_path)
    org._briefing_now = True
    with pytest.raises(OrgError, match="already"):
        run(bb.brief(org, force=True))


def test_the_phone_gets_it(tmp_path, monkeypatch):
    hub = push.PushHub(sender=None)
    got = []
    monkeypatch.setattr(hub, "ready", lambda: True)
    monkeypatch.setattr(hub, "send", lambda payload, **kw: got.append(payload))
    org = make_org(tmp_path, tier="")
    hub.attach(org)
    busy(org)
    run(bb.brief(org, T0 + 1))
    assert got[0]["title"] == "Corner Shop: briefing" and got[0]["data"]["kind"] == "briefing" and "**" not in got[0]["body"]


def test_a_task_without_a_real_title_doesnt_break_it(tmp_path):
    from types import SimpleNamespace
    for title in ("", "  ", "tk_c0b225", "**"):
        t = SimpleNamespace(title=title)
        f = {"goals": [], "done": [t], "failed": [t], "doing": [t], "next": [t], "reported": 0, "stopped": []}
        org = SimpleNamespace(halted=False, boss_briefs={}, agents={})
        for x in (f, {**f, "failed": []}):
            assert all("untitled task" in v for v in bb.plain(org, x).values())


def test_pausing_stops_a_briefing_that_is_being_written(tmp_path, monkeypatch):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        started = threading.Event()

        async def slow(org, *a, **kw):
            started.set()
            await asyncio.sleep(60)
        monkeypatch.setattr(bb, "brief", slow)
        cid = c.get("/api/companies").json()["companies"][0]["id"]
        got = []
        t = threading.Thread(target=lambda: got.append(c.post("/api/briefings/now", json={})))
        t.start()
        assert started.wait(5)
        c.post(f"/api/companies/{cid}/pause", json={})
        t.join(10)
        assert got and got[0].status_code == 409 and "paused" in got[0].json()["detail"]


def test_a_briefing_ends_with_where_to_look(tmp_path):
    from workforce import artifacts
    org = make_org(tmp_path, tier="")
    busy(org)
    (org.root / "shop").mkdir()
    for name in ("concept.md", "page.html", "logo.png", "prices.md", "gone.md"):
        (org.root / "shop" / name).write_text("x", encoding="utf-8")
        artifacts.record(org, f"shop/{name}")
        org.artifacts[-1]["ts"] = T0 + len(org.artifacts)          # in the order they were written
    (org.root / "shop" / "gone.md").unlink()                       # deleted since: nothing to look at
    item = run(bb.brief(org, T0 + 10))
    assert item.text.splitlines()[-1] == "**Look at:** shop/prices.md, shop/logo.png, shop/page.html and 1 more"
    task(org, "tk_dddddd", "Write the returns page", "in_progress", ts=T0 + 20)
    item = run(bb.brief(org, T0 + 30))
    assert bb.LOOK not in item.text, "nothing new was written since the last briefing"
    (org.root / "shop" / "returns.md").write_text("x", encoding="utf-8")
    artifacts.record(org, "shop/returns.md")
    org.artifacts[-1]["ts"] = T0 + 40
    item = run(bb.brief(org, T0 + 50, force=True))
    assert item.text.splitlines()[-1] == "**Look at:** shop/returns.md", "a path keeps its own spelling: no capital, no full stop"


def test_nothing_left_is_one_line_and_a_stall_is_said(tmp_path):
    org = make_org(tmp_path, tier="")
    item = run(bb.brief(org, T0 + 1, force=True))
    assert item.text == "**Done:** Everything you asked for is finished, and nothing is running."
    org.directives["dr_1"] = Directive("dr_1", "Open the shop", "ag_x", from_id="human")
    item = run(bb.brief(org, T0 + 2, force=True))
    assert "**Now:** Nothing is being worked on, though a request of yours is still open." in item.text.splitlines()


@pytest.mark.parametrize("phase", ["busy", "slow", "ready"])
def test_briefing_times_the_gpu_queue_and_response_separately(tmp_path, monkeypatch, phase):
    from workforce import providers, evals
    from workforce.providers.base import Reply
    from workforce.providers.ollama import OllamaProvider

    org = make_org(tmp_path)
    busy(org)
    errors, events = [], []
    released = asyncio.Event()
    monkeypatch.setattr(bb.errorlog, "note", lambda where, exc: errors.append(where))
    monkeypatch.setattr(bb, "QUEUE_TIMEOUT_S", .3)
    monkeypatch.setattr(bb, "MODEL_TIMEOUT_S", .1)
    monkeypatch.setattr(evals, "CHECK_EVERY_S", .01)

    class Local:
        name = "ollama"

        async def chat(self, *args):
            try:
                if phase == "busy":
                    await asyncio.Event().wait()
                await asyncio.sleep(.14)  # longer than the response budget
                self.rt.model_started()
                events.append("started")
                if phase == "slow":
                    await OllamaProvider._with_heartbeat(self, self.request(), "fixture")
                return Reply(text=GOOD)
            finally:
                events.append("released")
                released.set()

        async def request(self):
            try:
                await asyncio.Event().wait()
            finally:
                events.append("request stopped")

    def provider(tier, cfg, rt):
        p = Local()
        p.rt = rt
        return p

    monkeypatch.setattr(providers, "make_provider", provider)

    async def go():
        item = await asyncio.wait_for(bb.brief(org, T0 + 1), 3)
        await asyncio.wait_for(released.wait(), 1)
        assert ("last_gpu_busy_ts" in org.boss_briefs) == (phase == "busy")
        assert ("last_model_timeout_ts" in org.boss_briefs) == (phase == "slow")
        assert ("The catalogue is written" in item.text) == (phase == "ready")
        assert ("Write the shop concept" in item.text) == (phase != "ready")
        assert errors == (["briefing model response timed out"] if phase == "slow" else [])
        assert events == {"busy": ["released"], "ready": ["started", "released"],
                          "slow": ["started", "request stopped", "released"]}[phase]

    run(go())
