"""Importing Claude Code sessions (and Nimbalyst's, which are Claude Code sessions) and claude.ai exports."""
import io
import json
import os
import stat
import zipfile

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for

from workforce import importer as imp
from workforce.org import Org
from workforce.server import create_app

SID = "11111111-2222-4333-8444-555555555555"
SID2 = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
FAKE_KEY = "sk-ant-" + "test-" + "abcdefghijklmnopqrstuvwxyz0123"   # built at runtime so scanners don't trip


def _rec(kind, content, ts, cwd, **extra):
    role = "user" if kind == "user" else "assistant"
    return {"type": kind, "message": {"role": role, "content": content}, "timestamp": ts, "cwd": cwd,
            "sessionId": SID, "gitBranch": "main", "uuid": ts, **extra}


def _write_session(home, project_dir, sid=SID, lines=None):
    folder = home / ".claude" / "projects" / str(project_dir).replace(os.sep, "-").replace("/", "-")
    folder.mkdir(parents=True, exist_ok=True)
    cwd = str(project_dir)
    lines = lines if lines is not None else [
        {"type": "queue-operation", "operation": "enqueue", "sessionId": sid},
        _rec("user", "<command-name>/clear</command-name>", "2026-12-01T10:00:00Z", cwd),
        _rec("user", "Build a landing page for the bike shop with a contact form", "2026-12-01T10:00:01Z", cwd),
        _rec("assistant", [{"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "I'll start with index.html."},
                           {"type": "tool_use", "id": "t1", "name": "Write", "input": {"file_path": f"{cwd}/index.html", "content": "x"}}],
             "2026-12-01T10:00:05Z", cwd),
        _rec("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}], "2026-12-01T10:00:06Z", cwd),
        _rec("user", "<system-reminder>internal</system-reminder>", "2026-12-01T10:00:07Z", cwd, isMeta=True),
        "this line is not json",
        _rec("assistant", [{"type": "text", "text": "Done. I used a blue theme."}], "2026-12-01T10:01:00Z", cwd),
        _rec("user", "No, don't use blue. Use the shop's green brand colour instead.", "2026-12-01T10:02:00Z", cwd),
        _rec("assistant", [{"type": "text", "text": f"Switched to green. Your key {FAKE_KEY} is not needed."},
                           {"type": "tool_use", "id": "t2", "name": "Edit", "input": {"file_path": f"{cwd}/style.css"}}],
             "2026-12-01T10:03:00Z", cwd),
    ]
    with open(folder / f"{sid}.jsonl", "w", encoding="utf-8") as fh:
        for ln in lines:
            fh.write((ln if isinstance(ln, str) else json.dumps(ln)) + "\n")
    return folder / f"{sid}.jsonl"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    imp._scan_cache.clear()
    return h


def _client(tmp_path):
    return TestClient(create_app(make_cfg(tmp_path)))


def test_lists_sessions_with_titles_and_tolerates_junk(tmp_path, home):
    proj = tmp_path / "bikeshop"
    proj.mkdir()
    _write_session(home, proj)
    _write_session(home, proj, sid=SID2, lines=[{"type": "summary", "summary": "Fix the checkout bug"},
                                                _rec("user", "checkout is broken", "2026-12-02T09:00:00Z", str(proj))])
    (home / ".claude" / "projects" / "junk").mkdir()
    (home / ".claude" / "projects" / "junk" / "not-a-uuid.jsonl").write_text("{}\n")
    out = imp.list_sessions()
    assert [s["id"] for s in out] == [SID2, SID], "newest first"
    first = out[1]
    assert first["title"] == "Build a landing page for the bike shop with a contact form"
    assert first["project"] == str(proj) and first["branch"] == "main"
    assert first["messages"] == 5   # 2 prompts + 3 assistant replies with text
    assert out[0]["title"] == "Fix the checkout bug", "a summary line names the session"
    assert imp.list_sessions("checkout")[0]["id"] == SID2


def test_claude_config_dir_override(tmp_path, home, monkeypatch):
    alt = tmp_path / "alt"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(alt))
    proj = tmp_path / "p"
    proj.mkdir()
    folder = alt / "projects" / "p"
    folder.mkdir(parents=True)
    (folder / f"{SID}.jsonl").write_text(json.dumps(_rec("user", "hello there", "2026-12-01T00:00:00Z", str(proj))) + "\n")
    assert imp.list_sessions()[0]["id"] == SID
    assert imp.display_dir().startswith("$CLAUDE_CONFIG_DIR")


def test_session_ids_are_checked_and_contained(tmp_path, home):
    _write_session(home, tmp_path)
    assert imp.session_file("../../etc/passwd") is None
    assert imp.session_file(SID + "/../x") is None
    assert imp.session_file(SID) is not None
    with _client(tmp_path) as c:
        assert c.get("/api/import/claude-code/sessions/..%2F..%2Fsecret/lessons").status_code == 404
        assert c.post("/api/import/claude-code/markdown", json={"session_id": "../x"}).status_code == 404


def test_api_lists_without_revealing_home(tmp_path, home):
    proj = tmp_path / "bikeshop"
    proj.mkdir()
    _write_session(home, proj)
    with _client(tmp_path) as c:
        r = c.get("/api/import/claude-code/sessions").json()
        assert r["available"] and r["where"] == "~/.claude/projects"
        assert r["sessions"][0]["id"] == SID
        assert str(home) not in json.dumps(r)


def test_continue_as_task_sends_directive_with_resume_marker(tmp_path, home):
    proj = tmp_path / "bikeshop"
    proj.mkdir()
    _write_session(home, proj)
    with _client(tmp_path) as c:
        r = c.post("/api/import/claude-code/continue", json={"session_id": SID, "note": "Add a map too"}).json()
        text = r["directive"]["text"]
        assert "Build a landing page" in text and "Add a map too" in text
        assert imp.resume_line(SID, str(proj)) in text
        assert "style.css" in text and "index.html" in text
        assert FAKE_KEY not in text, "secrets are redacted"
        org = c.app.state.org
        assert org.directives[r["directive"]["id"]].text == text


FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
open(os.environ["FAKE_LOG"], "a").write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd()}) + "\n")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "resumed", "total_cost_usd": 0}), flush=True)
'''


@pytest.mark.skipif(os.name == "nt", reason="uses a script as the fake claude")
def test_claude_code_worker_resumes_marked_session(tmp_path, monkeypatch):
    log = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_LOG", str(log))
    proj = tmp_path / "bikeshop"
    proj.mkdir()

    async def go():
        cfg = make_cfg(tmp_path)
        fake = tmp_path / "claude"
        fake.write_text(FAKE_CLAUDE)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        cfg["tiers"]["coder"]["provider"] = "claude_code"
        cfg["claude_code"]["bin"] = str(fake)
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="coder", title="Engineer", specialty="", parent_id=ceo.id, by="human")
        t1 = org.assign(by="human", assignee_id=w.id, title="Resume", instructions="Finish it.\n" + imp.resume_line(SID, str(proj)))
        assert await wait_for(lambda: t1.status == "done")
        t2 = org.assign(by="human", assignee_id=w.id, title="Plain", instructions="Something else")
        assert await wait_for(lambda: t2.status == "done")
        missing = imp.resume_line(SID, str(tmp_path / "gone"))
        t3 = org.assign(by="human", assignee_id=w.id, title="Missing dir", instructions="x\n" + missing)
        assert await wait_for(lambda: t3.status == "done")
        await org.stop()
    run(go())
    calls = [json.loads(x) for x in log.read_text().splitlines()]
    a1 = calls[0]["argv"]
    assert a1[a1.index("--resume") + 1] == SID and os.path.realpath(calls[0]["cwd"]) == os.path.realpath(proj)
    assert "--resume" not in calls[1]["argv"] and "--resume" not in calls[2]["argv"], "no marker / missing folder: no resume"


def test_resume_marker_from_directive_used_once(tmp_path):
    proj = tmp_path / "p"
    proj.mkdir()

    class T:
        def __init__(self, did, ins=""):
            self.instructions, self.handoff_notes, self.parent_task_id, self.directive_id = ins, "", None, did

    class D:
        def __init__(self, text, origin=None):
            self.text, self.origin_id = text, origin

    class O:
        tasks = {}
        directives = {"raw": D("go\n" + imp.resume_line(SID, str(proj))), "brief": D("a brief", origin="raw")}

    org = O()
    assert imp.resume_marker(org, T("brief")) == (SID, str(proj)), "found through the brief's original directive"
    assert imp.resume_marker(org, T("brief")) is None, "only the first task of that directive resumes"
    assert imp.resume_marker(org, T("brief", imp.resume_line(SID, str(proj)))) == (SID, str(proj)), "own brief always counts"


def test_lessons_extracted_and_saved(tmp_path, home):
    proj = tmp_path / "bikeshop"
    proj.mkdir()
    _write_session(home, proj)
    with _client(tmp_path) as c:
        cands = c.get(f"/api/import/claude-code/sessions/{SID}/lessons").json()["candidates"]
        corrections = [x for x in cands if x["kind"] == "correction"]
        assert len(corrections) == 1 and "green brand colour" in corrections[0]["text"] and corrections[0]["checked"]
        outcome = [x for x in cands if x["kind"] == "outcome"][0]
        assert not outcome["checked"] and FAKE_KEY not in outcome["text"]
        assert corrections[0]["topic"] == "bikeshop"
        r = c.post("/api/import/lessons", json={"lessons": [{"topic": "bikeshop", "text": corrections[0]["text"]}]}).json()
        assert r["saved"] == 1
        org = c.app.state.org
        assert any("green brand colour" in l["text"] for l in org.lessons)
        assert (org.root / "PLAYBOOK.md").exists()


def test_markdown_copy_redacts_and_never_overwrites(tmp_path, home):
    proj = tmp_path / "bikeshop"
    proj.mkdir()
    _write_session(home, proj)
    with _client(tmp_path) as c:
        p1 = c.post("/api/import/claude-code/markdown", json={"session_id": SID}).json()["path"]
        p2 = c.post("/api/import/claude-code/markdown", json={"session_id": SID}).json()["path"]
        assert p1.startswith("imports/claude-code/2026-12-01-build-a-landing-page") and p1 != p2
        text = (c.app.state.org.root / p1).read_text(encoding="utf-8")
        assert "### You" in text and "### Claude" in text and "*Write:" in text
        assert FAKE_KEY not in text and "[REDACTED]" in text
        assert "hidden" not in text, "thinking is not copied"


def _export():
    return [{"uuid": "c-1", "name": "Pricing ideas", "created_at": "2026-11-01T08:00:00Z", "updated_at": "2026-11-02T08:00:00Z",
             "chat_messages": [
                 {"sender": "human", "text": "How should I price bike repairs?"},
                 {"sender": "assistant", "text": "", "content": [{"type": "text", "text": "Use tiers: basic, standard, full."}]},
                 {"sender": "human", "text": "Actually, keep it to two tiers so it's simpler."},
                 {"sender": "assistant", "text": "Two tiers: tune-up and overhaul."}]},
            {"uuid": "c-2", "name": "", "created_at": "2026-10-01T08:00:00Z", "chat_messages": []},
            "garbage"]


def test_claude_ai_export_json_and_zip(tmp_path, home):
    with _client(tmp_path) as c:
        r = c.post("/api/import/claude-ai/upload", content=json.dumps(_export()).encode()).json()
        assert r["conversations"] == 2
        convs = c.get("/api/import/claude-ai").json()["conversations"]
        assert convs[0]["name"] == "Pricing ideas" and convs[0]["messages"] == 4
        assert convs[1]["name"] == "(untitled conversation)"
        cands = c.get("/api/import/claude-ai/c-1/lessons").json()["candidates"]
        assert any("two tiers" in x["text"] for x in cands if x["kind"] == "correction")
        path = c.post("/api/import/claude-ai/markdown", json={"uuid": "c-1"}).json()["path"]
        assert path.startswith("imports/claude-ai/2026-11-01-pricing-ideas")
        assert "tune-up and overhaul" in (c.app.state.org.root / path).read_text(encoding="utf-8")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("data-2026/conversations.json", json.dumps(_export()[:1]))
            z.writestr("data-2026/users.json", "[]")
        r = c.post("/api/import/claude-ai/upload", content=buf.getvalue()).json()
        assert r["conversations"] == 1
        bad = io.BytesIO()
        with zipfile.ZipFile(bad, "w") as z:
            z.writestr("other.txt", "x")
        assert c.post("/api/import/claude-ai/upload", content=bad.getvalue()).status_code == 400
        assert c.post("/api/import/claude-ai/upload", content=b"not json").status_code == 400
        assert c.get("/api/import/claude-ai/nope/lessons").status_code == 404


def test_imports_refused_from_other_websites(tmp_path, home):
    _write_session(home, tmp_path)
    evil = {"Origin": "https://evil.example"}
    with _client(tmp_path) as c:
        assert c.post("/api/import/claude-code/continue", json={"session_id": SID}, headers=evil).status_code == 403
        assert c.post("/api/import/claude-code/markdown", json={"session_id": SID}, headers=evil).status_code == 403
        assert c.post("/api/import/lessons", json={"lessons": [{"text": "x"}]}, headers=evil).status_code == 403
        assert c.post("/api/import/claude-ai/upload", content=b"[]", headers=evil).status_code == 403


def test_start_a_business_from_a_session(tmp_path, home):
    proj = tmp_path / "bikeshop"
    proj.mkdir()
    _write_session(home, proj)
    with _client(tmp_path) as c:
        companies = c.app.state.companies
        first = companies.default_id
        r = c.post("/api/import/start_business", json={"session_id": SID, "name": "Bike Shop", "note": "keep costs low"}).json()
        assert r["ok"] and r["company"]["name"] == "Bike Shop"
        org = companies.orgs[r["company"]["id"]]
        md = org.root / r["transcript"]
        assert md.exists() and "landing page" in md.read_text(encoding="utf-8")
        assert FAKE_KEY not in md.read_text(encoding="utf-8"), "secrets are blanked out of the copy"
        d = next(iter(org.directives.values()))
        assert "BUSINESS_PLAN.md" in d.text and r["transcript"] in d.text and "keep costs low" in d.text
        assert "ask for approval" in d.text and "recommend_brains" in d.text
        assert imp.resume_line(SID, str(proj)) in d.text
        assert FAKE_KEY not in d.text
        assert not companies.orgs[first].directives, "the business you were looking at is untouched"
        # The same name again gets a number; "start right away" skips the approval step.
        r2 = c.post("/api/import/start_business", json={"session_id": SID, "name": "Bike Shop", "approve_first": False}).json()
        assert r2["company"]["name"] == "Bike Shop 2"
        d2 = next(iter(companies.orgs[r2["company"]["id"]].directives.values()))
        assert "start phase 1 right away" in d2.text and "ask for approval" not in d2.text
        assert c.post("/api/import/start_business", json={}).status_code == 400
        assert c.post("/api/import/start_business", json={"session_id": "nope"}).status_code == 404


def test_start_a_business_from_a_claude_ai_conversation(tmp_path, home):
    with _client(tmp_path) as c:
        c.post("/api/import/claude-ai/upload", content=json.dumps(_export()).encode())
        r = c.post("/api/import/start_business", json={"uuid": "c-1"}).json()
        assert r["company"]["name"] == "Pricing ideas"
        org = c.app.state.companies.orgs[r["company"]["id"]]
        assert r["transcript"].startswith("imports/claude-ai/") and (org.root / r["transcript"]).exists()
        d = next(iter(org.directives.values()))
        assert "claude.ai conversation" in d.text and "price bike repairs" in d.text
        assert "resume-claude-session" not in d.text
