"""Output guardrails: risky words in customer-facing files (trademarks, claims, personal data, placeholders)."""
import json

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import guardrails, prompts
from workforce.org import Org
from workforce.runtime import BaseRuntime
from workforce.server import create_app
from workforce.tools.base import ToolError
from workforce.tools.leadership import ask_boss
from workforce.tools.workspace import edit_file, write_file


@pytest.fixture(autouse=True)
def _no_runtimes(monkeypatch):
    monkeypatch.setattr(BaseRuntime, "start", lambda self: None)


def _team(tmp_path, name=""):
    org = Org(make_cfg(tmp_path), company_name=name)
    ceo = org.hire(kind="leader", tier=None, title="CEO", specialty="", parent_id=None, by="human")
    w = org.hire(kind="worker", tier=None, title="Copywriter", specialty="", parent_id=ceo.id, by="human")
    t = org.assign(by=ceo.id, assignee_id=w.id, title="Write the listing", instructions="Etsy listing for the book.")
    return org, ceo, w, t


def _rt(org, agent, task=None):
    rt = type("RT", (), {})()
    rt.org, rt.cfg, rt.agent, rt.current_task = org, org.cfg, agent, task
    return rt


def _hits(org, text, path="site/index.html"):
    return [(f["severity"], f["match"]) for f in guardrails.scan_text(org, path, text)]


# --------------------------------------------------------------------------- matching
def test_whole_words_and_case(tmp_path):
    org, *_ = _team(tmp_path)
    assert _hits(org, "A cat and a little caterpillar on a leaf.") == []
    assert _hits(org, "Disneyland-style fun, a scatter of cats") == []          # whole words only
    assert ("block", "paw patrol") in _hits(org, "Our paw patrol pups!")         # any case
    assert ("block", "Paw-Patrol") in _hits(org, "Paw-Patrol pals")
    assert ("block", "Caterpillar bulldozer") in _hits(org, "A big Caterpillar bulldozer")
    assert ("block", "CAT®") in _hits(org, "Draw a CAT® digger")
    assert _hits(org, "Kids marvel at the stars") == []
    assert ("block", "Marvel") in _hits(org, "Marvel heroes colouring")
    assert ("warn", "FDA approved") in _hits(org, "FDA approved crayons")      # the longer phrase wins
    assert ("warn", "Guaranteed") in _hits(org, "Guaranteed to delight")
    assert ("warn", "topaz") not in _hits(org, "a blue topaz gem") and ("warn", "Topaz") in _hits(org, "Faster than Topaz")


def test_personal_data_and_placeholders(tmp_path):
    org, *_ = _team(tmp_path)
    hits = _hits(org, "Call (555) 123-4567 or jo@gmail.com, 12 Oak Street.\n[PHONE NUMBER] TODO lorem ipsum XXX")
    assert {m for _, m in hits} >= {"(555) 123-4567", "jo@gmail.com", "12 Oak Street", "[PHONE NUMBER]", "TODO",
                                    "lorem ipsum", "XXX"}
    assert _hits(org, "1920x1080 at 3840 x 2160, v1.2.3, 2024-12-18, ISBN 978-0-306-40615-7, a todo list") == []
    assert _hits(org, "See the [FAQ](faq.html)") == []
    assert [m for _, m in _hits(org, "Visit 4 Elm Rd. today")] == ["4 Elm Rd."]
    assert _hits(org, "Includes 12 Lucky St Patrick's pages, 5 minutes away on the way") == []


def test_allow_list_business_name_and_own_contacts(tmp_path):
    org, *_ = _team(tmp_path, name="Topaz Upscaling")
    org.brain.append({"id": "bf1", "text": "Contact: hello@topazup.com or 555-987-6543", "status": "active"})
    assert _hits(org, "Topaz Upscaling: mail hello@topazup.com or call (555) 987-6543") == []
    assert [m for _, m in _hits(org, "or write to jo@gmail.com")] == ["jo@gmail.com"]
    guardrails.allow(org, "Paw Patrol")
    assert _hits(org, "Paw Patrol pups") == []
    assert ("block", "Bluey") in _hits(org, "Paw Patrol and Bluey")


def test_globs_and_code_files(tmp_path):
    g = guardrails.DEFAULT_GLOBS
    assert guardrails.path_matches("site/index.html", g) and guardrails.path_matches("storefront/about.md", g)
    assert guardrails.path_matches("listing.txt", g) and guardrails.path_matches("etsy/listing-2.md", g)
    assert guardrails.path_matches("anything/page.html", g)
    assert not guardrails.path_matches("README.md", g) and not guardrails.path_matches("notes/plan.md", g)
    assert not guardrails.path_matches("site/app.js", g) and not guardrails.path_matches("site/build.py", g)
    assert not guardrails.path_matches("site/node_modules/x/index.html", g)
    assert guardrails.path_matches("site/app.js", ["site/**/*.js"])            # only when a glob names it


# --------------------------------------------------------------------------- write_file / edit_file
def test_write_file_warn_note_and_block_refusal(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    rt = _rt(org, w, t)
    out = run(write_file(rt, {"path": "site/index.html", "content": "<p>Satisfaction guaranteed!</p>"}))
    assert "Guardrail notes" in out and "'Satisfaction guaranteed'" in out and (org.root / "site/index.html").exists()

    with pytest.raises(ToolError) as e:
        run(write_file(rt, {"path": "listing.md", "content": "Paw Patrol colouring book"}))
    assert "not written" in str(e.value) and "Paw Patrol" in str(e.value) and "guardrail_exception" in str(e.value)
    assert not (org.root / "listing.md").exists()

    assert "Guardrail" not in run(write_file(rt, {"path": "site/app.js", "content": "// Disney TODO"}))
    assert "Guardrail" not in run(write_file(rt, {"path": "notes/ideas.md", "content": "Paw Patrol is popular"}))

    guardrails.allow(org, "Paw Patrol")          # the boss allowed it (licensed)
    assert "Wrote" in run(write_file(rt, {"path": "listing.md", "content": "Paw Patrol colouring book"}))


def test_edit_file_only_answers_for_what_it_adds(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    rt = _rt(org, w, t)
    (org.root / "site").mkdir()
    (org.root / "site/index.html").write_text("<h1>Bluey book</h1><p>old</p>", encoding="utf-8")
    out = run(edit_file(rt, {"path": "site/index.html", "old_text": "old", "new_text": "new"}))
    assert out == "Edited site/index.html."
    with pytest.raises(ToolError):
        run(edit_file(rt, {"path": "site/index.html", "old_text": "new", "new_text": "LEGO bricks"}))
    assert "LEGO" not in (org.root / "site/index.html").read_text(encoding="utf-8")


def test_defaults_off_and_severity_change(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    rt = _rt(org, w, t)
    guardrails.set_defaults(org, False)
    assert _hits(org, "Disney TODO guaranteed") == []
    assert "Guardrail" not in run(write_file(rt, {"path": "site/a.html", "content": "Disney"}))
    guardrails.set_defaults(org, True)
    guardrails.update_rule(org, "Placeholders left in", severity="block")
    with pytest.raises(ToolError):
        run(write_file(rt, {"path": "site/b.html", "content": "Call [PHONE NUMBER]"}))
    guardrails.update_rule(org, "Placeholders left in", enabled=False)
    assert "Wrote" in run(write_file(rt, {"path": "site/b.html", "content": "Call [PHONE NUMBER]"}))
    assert ("block", "Disney") in _hits(org, "Disney")


# --------------------------------------------------------------------------- the done-check bounce
async def _started(tmp_path):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    w = org.hire(kind="worker", tier="local", title="Copywriter", specialty="", parent_id=ceo.id, by="human")
    org.pause(w.id)
    return org, ceo, w


def test_findings_send_the_task_back_once(tmp_path):
    async def go():
        org, ceo, w = await _started(tmp_path)
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Shop page", instructions="Write it")
        org.start_task(t, w)
        await write_file(_rt(org, w, t), {"path": "storefront/about.md", "content": "Call [PHONE NUMBER] today"})
        org.complete(t.id, by=w.id, result="Page done", ok=True)
        assert t.status == "queued" and t.guard_bounced and t.bounces == 1 and w.queue[0] == t.id
        assert any(r.get("guardrail") and "storefront/about.md" in r["label"] for r in t.check_results)
        msg = prompts.worker_task_message(org, w, t)
        assert "SENT BACK (1x)" in msg and "[PHONE NUMBER]" in msg and "Guardrail findings" in msg
        assert any("guardrails found risky text" in e["text"] for e in ceo.inbox)

        w.queue.remove(t.id)
        org.start_task(t, w)
        org.complete(t.id, by=w.id, result="It's a real number now? No: left it", ok=True)
        assert t.status == "done", "sent back only once"
        assert "Guardrail findings still in the files" in t.result

        t2 = org.assign(by=ceo.id, assignee_id=w.id, title="Notes", instructions="Internal notes")
        w.queue.remove(t2.id)
        org.start_task(t2, w)
        await write_file(_rt(org, w, t2), {"path": "notes/todo.md", "content": "TODO: Paw Patrol idea"})
        org.complete(t2.id, by=w.id, result="ok", ok=True)
        assert t2.status == "done" and not t2.guard_bounced       # not a customer-facing file
        await org.stop()
    run(go())


def test_files_written_outside_the_tools_are_checked(tmp_path):
    """Claude Code workers and shell commands write files directly: recently changed customer-facing files count."""
    async def go():
        org, ceo, w = await _started(tmp_path)
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Site", instructions="Build it")
        org.start_task(t, w)
        (org.root / "site").mkdir()
        (org.root / "site/index.html").write_text("<p>lorem ipsum</p>", encoding="utf-8")
        org.complete(t.id, by=w.id, result="Built", ok=True)
        assert t.status == "queued" and t.guard_bounced
        await org.stop()
    run(go())


# --------------------------------------------------------------------------- exceptions from a leader
def test_leader_asks_for_an_exception(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    out = run(ask_boss(_rt(org, ceo), {"question": "We licensed Bluey from BBC Studios.", "guardrail_exception": "Bluey"}))
    q = next(q for q in org.questions.values() if q.status == "open")
    assert q.id in out and q.to_id == "human" and "A) Allow" in q.text and "B) Keep blocked" in q.text
    assert guardrails.view(org)["pending"][0]["word"] == "Bluey"
    org.answer(q.id, by="human", answer="A) Allow")
    assert "Bluey" in guardrails.load(org)["allow"] and guardrails.load(org)["pending"] == {}
    assert any("allowed \"Bluey\"" in e["text"] for e in ceo.inbox)
    assert _hits(org, "Bluey colouring pages") == []

    run(ask_boss(_rt(org, ceo), {"question": "Can we?", "guardrail_exception": "Peppa Pig"}))
    q2 = next(q for q in org.questions.values() if q.status == "open")
    org.answer(q2.id, by="human", answer="B) Keep blocked")
    assert "Peppa Pig" not in guardrails.load(org)["allow"]
    assert any("kept \"Peppa Pig\" blocked" in e["text"] for e in ceo.inbox)


# --------------------------------------------------------------------------- the API and the gallery
def test_api(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        g = c.get("/api/guardrails").json()
        assert g["defaults"] is True and len([r for r in g["rules"] if r["builtin"]]) == len(guardrails.DEFAULT_RULES)
        evil = {"Origin": "https://evil.example"}
        assert c.post("/api/guardrails/rules", json={"name": "x", "words": ["y"]}, headers=evil).status_code == 403
        assert c.post("/api/guardrails/rules", json={"name": "Nothing"}).status_code == 400
        assert c.post("/api/guardrails/rules", json={"name": "Bad", "pattern": "(("}).status_code == 400
        r = c.post("/api/guardrails/rules", json={"name": "Competitors", "words": ["Upscale Pro"], "severity": "block",
                                                  "why": "we never name competitors"})
        assert r.status_code == 200 and r.json()["severity"] == "block"
        assert c.post("/api/guardrails/rules", json={"name": "competitors", "words": ["z"]}).status_code == 400
        found = c.post("/api/guardrails/check", json={"text": "Better than upscale pro and Disney"}).json()["findings"]
        assert {f["rule"] for f in found} == {"Competitors", "Trademarked characters and toys"}

        assert c.patch("/api/guardrails/rules", json={"name": "Claims that need proof", "severity": "block"}).json()["severity"] == "block"
        assert c.patch("/api/guardrails/rules", json={"name": "Claims that need proof", "words": ["x"]}).status_code == 400
        assert c.patch("/api/guardrails/rules", json={"name": "Nope", "enabled": False}).status_code == 404
        assert c.patch("/api/guardrails", json={"defaults": False}).json()["defaults"] is False
        found = c.post("/api/guardrails/check", json={"text": "Upscale Pro and Disney"}).json()["findings"]
        assert [f["rule"] for f in found] == ["Competitors"], "defaults off: only the boss's own rules"
        c.patch("/api/guardrails", json={"defaults": True})

        assert c.post("/api/guardrails/allow", json={"word": "Disney"}).json()["allow"] == ["Disney"]
        assert c.post("/api/guardrails/check", json={"text": "Disney"}).json()["findings"] == []
        assert c.delete("/api/guardrails/allow?word=disney").json()["allow"] == []
        assert c.delete("/api/guardrails/allow?word=disney").status_code == 400
        assert c.delete("/api/guardrails/rules?name=Trademarked characters and toys").status_code == 400
        assert c.delete("/api/guardrails/rules?name=Competitors", headers=evil).status_code == 403
        assert c.delete("/api/guardrails/rules?name=Competitors").json() == {"ok": True}
        assert (org.meta / "guardrails.yaml").exists()

        actions = [json.loads(x)["action"] for x in (org.meta / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
        for a in ("guardrail_add", "guardrail_edit", "guardrail_defaults", "guardrail_allow", "guardrail_unallow",
                  "guardrail_delete"):
            assert a in actions, a


def test_gallery_shows_findings(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        w = next(a for a in org.agents.values())
        (org.root / "site").mkdir()
        (org.root / "site/index.html").write_text("<p>Best in the world</p>", encoding="utf-8")
        (org.root / "site/about.html").write_text("<p>Hello</p>", encoding="utf-8")
        from workforce import artifacts
        artifacts.record(org, "site/index.html", w.id)
        artifacts.record(org, "site/about.html", w.id)
        rows = {a["path"]: a for a in c.get("/api/artifacts").json()["artifacts"]}
        assert [f["match"] for f in rows["site/index.html"]["findings"]] == ["Best in the world"]
        assert rows["site/about.html"]["findings"] == []
