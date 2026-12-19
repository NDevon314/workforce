"""The Gallery: outputs agents write are recorded; the boss approves them or rejects them with a reason."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import artifacts
from workforce.org import Org, OrgError
from workforce.prompts import briefing
from workforce.runtime import BaseRuntime
from workforce.server import create_app
from workforce.tools import media
from workforce.tools.workspace import edit_file, write_file


@pytest.fixture(autouse=True)
def _no_runtimes(monkeypatch):
    """Nobody works on their own during these tests: the tests drive tasks and files by hand."""
    monkeypatch.setattr(BaseRuntime, "start", lambda self: None)


def _team(tmp_path):
    org = Org(make_cfg(tmp_path))
    ceo = org.hire(kind="leader", tier=None, title="CEO", specialty="", parent_id=None, by="human")
    w = org.hire(kind="worker", tier=None, title="Illustrator", specialty="", parent_id=ceo.id, by="human")
    t = org.assign(by=ceo.id, assignee_id=w.id, title="Draw the hero", instructions="A fox on a hill.")
    return org, ceo, w, t


def _rt(org, agent, task=None):
    rt = type("RT", (), {})()
    rt.org, rt.cfg, rt.agent, rt.current_task = org, org.cfg, agent, task
    rt.note_activity = rt.note_wait = rt.touch = lambda *a: None
    return rt


def test_write_and_edit_file_record_an_artifact(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    rt = _rt(org, w, t)
    run(write_file(rt, {"path": "copy/hero.md", "content": "# Hero\nfirst"}))
    assert len(org.artifacts) == 1
    a = org.artifacts[0]
    assert (a["path"], a["task_id"], a["agent_id"], a["kind"], a["status"]) == ("copy/hero.md", t.id, w.id, "text", "new")
    artifacts.approve(org, ["copy/hero.md"])
    run(edit_file(rt, {"path": "copy/hero.md", "old_text": "first", "new_text": "second"}))
    assert len(org.artifacts) == 1, "deduped by path"
    assert org.artifacts[0]["status"] == "new", "an overwrite is new again"
    run(write_file(rt, {"path": "site/index.html", "content": "<p>hi</p>"}))
    run(write_file(rt, {"path": "notes.bin", "content": "x"}))
    assert [a["kind"] for a in org.artifacts] == ["text", "html", "other"]
    assert artifacts.kind_of("brief.pdf") == "pdf" and artifacts.kind_of("ART/X.PNG") == "image"


def test_generated_image_is_recorded(tmp_path, monkeypatch):
    png = b"\x89PNG\r\n\x1a\nfake"

    def handler(request: httpx.Request):
        if request.url.path == "/prompt":
            return httpx.Response(200, json={"prompt_id": "p1"})
        if request.url.path == "/history/p1":
            return httpx.Response(200, json={"p1": {"status": {"status_str": "success"}, "outputs": {"9": {"images": [
                {"filename": "a.png", "subfolder": "", "type": "output"}, {"filename": "b.png", "subfolder": "", "type": "output"}]}}}})
        if request.url.path == "/view":
            return httpx.Response(200, content=png)
        return httpx.Response(404)

    real = httpx.AsyncClient
    monkeypatch.setattr(media.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    cfg = make_cfg(tmp_path, mock=False)
    cfg["comfyui"]["hosts"] = [{"name": "gpu-box", "url": "http://gpubox:8188"}]
    org = Org(cfg)
    w = org.hire(kind="worker", tier=None, title="Illustrator", specialty="", parent_id=None, by="human")
    t = org.assign(by="human", assignee_id=w.id, title="Fox", instructions="draw")
    run(media.generate_image(_rt(org, w, t), {"prompt": "a fox", "output_path": "art/fox.png", "seed": 1}))
    assert [(a["path"], a["kind"], a["task_id"], a["agent_id"]) for a in org.artifacts] == [
        ("art/fox.png", "image", t.id, w.id), ("art/fox_1.png", "image", t.id, w.id)]


def test_approve_marks_it_and_the_leader_sees_it(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    artifacts.record(org, "art/x.png", w.id, t.id)
    artifacts.record(org, "art/y.png", w.id, t.id)
    done = artifacts.approve(org, ["art/x.png"])
    assert done[0]["status"] == "approved" and org.artifacts[1]["status"] == "new"
    assert "Boss approved: art/x.png" in briefing(org, ceo, [])
    assert "art/y.png" not in briefing(org, ceo, []), "undecided outputs aren't verdicts"


def test_reject_creates_a_follow_up_with_the_reason(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    org.complete(t.id, by=w.id, result="drawn", ok=True)
    artifacts.record(org, "art/x.png", w.id, t.id)
    out = artifacts.reject(org, "art/x.png", "  Too dark,\n make it brighter ")
    f = org.tasks[out["task_id"]]
    assert f.assignee_id == w.id and f.parent_task_id == t.id and f.open
    assert "Too dark, make it brighter" in f.instructions and "art/x.png" in f.instructions
    a = org.artifacts[0]
    assert a["status"] == "rejected" and a["reason"] == "Too dark, make it brighter" and a["followup_task_id"] == f.id
    assert any("Rejected art/x.png" in x.text and "Too dark" in x.text for x in org.feed)
    assert "Boss rejected: art/x.png" in briefing(org, ceo, [])
    audit = (org.meta / "audit.jsonl").read_text(encoding="utf-8")
    assert '"reject_output"' in audit and "Too dark" in audit
    # Rejected again while the follow-up is still open: the note goes on that task, no pile of new ones.
    n = len(org.tasks)
    artifacts.reject(org, "art/x.png", "still too dark")
    assert len(org.tasks) == n and "still too dark" in f.handoff_notes
    with pytest.raises(artifacts.OrgError, match="why"):
        artifacts.reject(org, "art/x.png", "  ")


def test_reject_goes_to_the_leader_when_the_agent_is_gone(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    org.complete(t.id, by=w.id, result="drawn", ok=True)
    artifacts.record(org, "art/x.png", w.id, t.id)
    org.fire(w.id, by="human", reason="left")
    out = artifacts.reject(org, "art/x.png", "wrong colours")
    assert out["assignee_id"] == ceo.id and org.tasks[out["task_id"]].parent_task_id == t.id


def test_filters_and_api(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier=None, title="Illustrator", specialty="", parent_id=ceo.id, by="human")
        t1 = org.assign(by="human", assignee_id=w.id, title="Art", instructions="x")
        t2 = org.assign(by="human", assignee_id=ceo.id, title="Plan", instructions="y")
        (org.root / "art").mkdir()
        (org.root / "art/a.png").write_bytes(b"png")
        artifacts.record(org, "art/a.png", w.id, t1.id)
        artifacts.record(org, "art/b.png", w.id, t1.id)
        artifacts.record(org, "plan.pdf", ceo.id, t2.id)
        artifacts.record(org, "site.html", ceo.id, t2.id)

        def paths(q=""):
            return [a["path"] for a in c.get("/api/artifacts" + q).json()["artifacts"]]
        assert paths() == ["site.html", "plan.pdf", "art/b.png", "art/a.png"], "newest first"
        assert paths(f"?agent={w.id}") == ["art/b.png", "art/a.png"]
        assert paths(f"?task={t2.id}") == ["site.html", "plan.pdf"]
        assert paths("?kind=image") == ["art/b.png", "art/a.png"]
        assert paths("?kind=pdf,html") == ["site.html", "plan.pdf"]
        assert paths("?limit=1") == ["site.html"]
        body = c.get("/api/artifacts").json()
        first = body["artifacts"][-1]
        assert first["exists"] is True and first["agent_name"] == w.name and first["task_title"] == "Art"
        assert body["counts"] == {"new": 4, "commented": 0, "approved": 0, "rejected": 0, "aside": 0}
        assert {x["id"] for x in body["agents"]} == {w.id, ceo.id}

        assert c.post("/api/artifacts/approve", json={"paths": ["art/a.png", "plan.pdf"]}).json()["approved"] == [
            "art/a.png", "plan.pdf"]
        assert paths("?status=approved") == ["plan.pdf", "art/a.png"]
        assert paths("?status=new&kind=image") == ["art/b.png"]
        r = c.post("/api/artifacts/reject", json={"path": "art/b.png", "reason": "blurry"})
        # t1 is still open, so the rejection goes onto it rather than a new task.
        assert r.status_code == 200 and r.json()["task_id"] == t1.id and "blurry" in t1.handoff_notes
        assert paths("?status=rejected") == ["art/b.png"]
        assert c.get("/api/artifacts?status=bogus").status_code == 400
        assert c.post("/api/artifacts/approve", json={"paths": ["nope.png"]}).status_code == 404
        assert c.post("/api/artifacts/reject", json={"path": "site.html", "reason": ""}).status_code == 400
        # The same-site guard, like every other change.
        evil = {"Origin": "https://evil.example"}
        assert c.post("/api/artifacts/approve", json={"paths": ["site.html"]}, headers=evil).status_code == 403
        assert c.post("/api/artifacts/reject", json={"path": "site.html", "reason": "x"}, headers=evil).status_code == 403


def test_saved_and_legacy_state_load(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    artifacts.record(org, "art/x.png", w.id, t.id)
    artifacts.approve(org, ["art/x.png"])
    org.save_state()
    again = Org(make_cfg(tmp_path))
    assert again.load_state()
    assert again.artifacts[0]["path"] == "art/x.png" and again.artifacts[0]["status"] == "approved"
    # State saved before the gallery existed: no "artifacts" key at all.
    path = org.meta / "state.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.pop("artifacts")
    path.write_text(json.dumps(data), encoding="utf-8")
    old = Org(make_cfg(tmp_path))
    assert old.load_state() and old.artifacts == []


def test_cap_keeps_the_newest(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "MAX_ARTIFACTS", 50)
    org, ceo, w, t = _team(tmp_path)
    for i in range(80):
        artifacts.record(org, f"out/{i}.md", w.id, t.id)
    assert len(org.artifacts) == 50
    assert org.artifacts[0]["path"] == "out/30.md" and org.artifacts[-1]["path"] == "out/79.md"
    artifacts.record(org, "out/40.md", w.id, t.id)
    assert len(org.artifacts) == 50 and org.artifacts[-1]["path"] == "out/40.md"
    assert sum(a["path"] == "out/40.md" for a in org.artifacts) == 1
    assert len(artifacts.load([{"path": f"p{i}.txt"} for i in range(70)])) == 50
    assert artifacts.record(org, "../outside.txt", w.id) is None, "only files inside the workspace"


def test_a_comment_goes_to_the_maker_and_stays_on_the_output(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    run(write_file(_rt(org, w, t), {"path": "art/fox.md", "content": "a fox"}))
    t.status = "done"
    out = artifacts.comment(org, "art/fox.md", "Love it.\nMake the tail longer?")
    a, task = out["artifact"], org.tasks[out["task_id"]]
    assert out["assignee_id"] == w.id and task.parent_task_id == t.id and "Make the tail longer?" in task.instructions
    assert a["status"] == "commented" and a["reason"] == "" and "Boss commented on art/fox.md" in briefing(org, ceo, [])
    artifacts.comment(org, "art/fox.md", "And greener eyes")            # while they're on it: added to the same task
    assert "greener eyes" in org.tasks[out["task_id"]].handoff_notes and len(org.tasks) == 2
    run(write_file(_rt(org, w, task), {"path": "art/fox.md", "content": "a fox, longer tail"}))
    a = org.artifacts[-1]
    assert a["status"] == "new" and [c["text"][:8] for c in a["comments"]] == ["Love it.", "And gree"], "kept on the new version"
    assert artifacts.load(json.loads(json.dumps(org.artifacts))) == org.artifacts
    for bad, why in (("  ", "Write your comment"), ("x" * 2001, "2,000")):
        with pytest.raises(OrgError, match=why):
            artifacts.comment(org, "art/fox.md", bad)


def _three(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    for n in (1, 2, 12):
        (org.root / "art").mkdir(exist_ok=True)
        (org.root / "art" / f"fox-{n}.png").write_bytes(b"x")
        artifacts.record(org, f"art/fox-{n}.png", w.id, t.id)
    return org, ceo, [f"art/fox-{n}.png" for n in (1, 2, 12)]


def _states(org):
    return [a["status"] for a in org.artifacts]


PICK = "Which fox?\nA) fox-1.png: soft (recommended)\nB) fox-2.png: bold\nC) fox-12.png: plain"


def test_options_are_offered_to_set_aside_but_an_answer_never_does_it(tmp_path):
    org, ceo, paths = _three(tmp_path)
    q = org.ask(ceo.id, PICK, images=paths)
    assert artifacts.alternatives(org)["art/fox-1.png"] == ["art/fox-2.png", "art/fox-12.png"]
    org.answer(q.id, by="human", answer="B")
    q = org.ask(ceo.id, "Ready?\nA) Publish fox-1.png as it is\nB) Redo fox-2.png first", images=paths[:2])
    org.answer(q.id, by="human", answer="B")
    assert _states(org) == ["new"] * 3, "an option can name a picture to say no to it"
    artifacts.approve(org, ["art/fox-2.png"], aside=artifacts.alternatives(org)["art/fox-2.png"])
    assert _states(org)[:2] == ["aside", "approved"] and len(org.tasks) == 1, "nobody is asked to redo anything"


def test_several_pictures_under_one_yes_or_no_are_no_choice(tmp_path):
    org, ceo, paths = _three(tmp_path)
    q = org.ask(ceo.id, "Ship these?\nA) Yes (recommended)\nB) No", images=paths)
    assert not artifacts.alternatives(org)
    org.answer(q.id, by="human", answer="A")
    assert _states(org) == ["new"] * 3
    org.ask(ceo.id, "Which one?\nA) Soft\nB) Bold\nC) Plain", images=paths)      # as many as there are options: only offered
    assert artifacts.alternatives(org)["art/fox-2.png"] == ["art/fox-1.png", "art/fox-12.png"]


def test_set_aside_comment_and_approve_over_the_api(tmp_path, monkeypatch):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        for n in ("a", "b", "c"):
            (org.root / f"{n}.md").write_text("x", encoding="utf-8")
            artifacts.record(org, f"{n}.md")
        assert c.post("/api/artifacts/approve", json={"paths": ["a.md"], "aside": ["a.md", "b.md"]}).json()["approved"] == ["a.md"]
        got = c.get("/api/artifacts").json()
        assert {x["path"]: x["status"] for x in got["artifacts"]} == {"a.md": "approved", "b.md": "aside", "c.md": "new"}
        assert got["counts"] == {"new": 1, "commented": 0, "approved": 1, "rejected": 0, "aside": 1}
        assert all(x["alternatives"] == [] and x["comments"] == [] for x in got["artifacts"])
        c.post("/api/artifacts/aside", json={"paths": ["a.md", "b.md"], "undo": True})
        assert _states(org) == ["approved", "new", "new"], "only what was set aside is put back"
        r = c.post("/api/artifacts/comment", json={"path": "c.md", "text": "Shorter, please"})
        assert r.status_code == 200 and r.json()["assignee_name"] and r.json()["artifact"]["comments"][0]["text"] == "Shorter, please"
        assert c.post("/api/artifacts/comment", json={"path": "nope.md", "text": "x"}).status_code == 404
        assert c.post("/api/artifacts/comment", json={"path": "c.md", "text": " "}).status_code == 400
