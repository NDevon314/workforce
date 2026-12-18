"""Company templates: export a business as a .zip, start a new business from one (templates.py)."""
import io
import json
import zipfile

from fastapi.testclient import TestClient

from conftest import make_cfg

from workforce import templates as tpl
from workforce.models import PAUSED
from workforce.server import create_app

# Built from pieces so no real-looking key sits on one line of this file (scripts/check_secrets.py).
FAKE_KEY = "sk-" + "ant-" + "api03-" + "Q7x9Lm2P" * 5
FAKE_ENV_VALUE = "wf-" + "Zr8" * 10


def _app(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    return TestClient(create_app(cfg))


def _setup_company(c):
    """A small company with a worker, coaching, a notebook, a budget, a routine and lessons; everyone paused."""
    companies = c.app.state.companies
    org = companies.orgs[companies.default_id]
    for a in list(org.agents.values()):
        c.post(f"/api/agents/{a.id}/pause")
    ceo = next(a for a in org.agents.values() if a.title == "CEO")
    w = c.post("/api/hire", json={"kind": "worker", "title": "Illustrator", "specialty": "Line art for coloring books",
                                  "parent_id": ceo.id, "name": "Iris"}).json()
    c.post(f"/api/agents/{w['id']}/pause")
    c.post(f"/api/agents/{w['id']}/guidance", json={"text": "Clean thick outlines, no shading."})
    c.post(f"/api/agents/{ceo.id}/budget", json={"tokens": 250000, "cost_usd": 12.5, "period": "week"})
    c.post("/api/budget", json={"tokens": 900000, "cost_usd": 40, "period": "month"})
    ceo.notebook = "Plan: 3 books a month."
    ceo.tokens_in, ceo.cost_usd = 12345, 1.5            # runtime numbers: never exported
    ceo.inbox.append({"ts": 0, "kind": "system", "text": "private inbox item"})
    assert c.post("/api/routines", json={"title": "Weekly sales check", "brief": "Check Etsy sales and report.",
                                         "assignee_id": ceo.id, "schedule": "weekly mon 09:00"}).status_code == 200
    c.post("/api/lessons", json={"topic": "printing", "text": "Use 300 dpi for print files."})
    c.post("/api/lessons", json={"topic": "etsy", "text": "Bundle three books for the best price.",
                                 "triggers": "etsy, bundle"})
    return org


def _export(c, cid, files=False):
    r = c.get(f"/api/companies/{cid}/export" + ("?include_files=1" if files else ""))
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    return r.content


def _shape(org):
    alive = {a.id: a for a in org.agents.values() if a.alive}
    return sorted((a.name, a.title, a.kind, a.tier, a.specialty, a.guidance, a.notebook, a.role_tag, a.token_budget,
                   a.budget_cost_usd, a.budget_period, alive[a.parent_id].name if a.parent_id in alive else None)
                  for a in alive.values())


def _import(c, data, name=None, multipart=True):
    if multipart:
        return c.post("/api/companies/import", files={"file": ("t.zip", data, "application/zip")},
                      data={"name": name} if name else None)
    return c.post("/api/companies/import" + (f"?name={name}" if name else ""), content=data,
                  headers={"Content-Type": "application/zip"})


def test_round_trip_keeps_org_routines_and_playbook(tmp_path, monkeypatch):
    with _app(tmp_path, monkeypatch) as c:
        src = _setup_company(c)
        data = _export(c, src.company_id)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            assert z.namelist() == ["company.json"], "no workspace files unless asked"
            cj = json.loads(z.read("company.json"))
        assert cj["format"] == tpl.FORMAT and cj["name"] == src.company_name
        assert not any(k in a for a in cj["agents"] for k in ("tokens_in", "cost_usd", "inbox", "log", "status", "id"))
        assert "private inbox item" not in json.dumps(cj)

        r = _import(c, data)
        assert r.status_code == 200, r.text
        new = r.json()
        assert new["id"] != src.company_id and new["name"] == f"{src.company_name} (copy)"
        dst = c.app.state.companies.orgs[new["id"]]
        assert dst.root != src.root
        assert _shape(dst) == _shape(src)
        assert not set(dst.agents) & set(src.agents), "fresh ids"
        assert all(a.tokens_in == 0 and a.cost_usd == 0 and not a.inbox for a in dst.agents.values())
        # Routines: same work, pointed at the matching person in the new company.
        (sr,), (dr,) = src.routines.values(), dst.routines.values()
        assert (dr.title, dr.brief, dr.schedule, dr.enabled) == (sr.title, sr.brief, sr.schedule, sr.enabled)
        assert dst.agents[dr.assignee_id].name == src.agents[sr.assignee_id].name
        assert dr.next_ts and dr.runs == 0
        # Budgets: the caps travel, the spending doesn't.
        ceo = next(a for a in dst.agents.values() if a.title == "CEO")
        assert (ceo.token_budget, ceo.budget_cost_usd, ceo.budget_period) == (250000, 12.5, "week")
        assert ceo.budget_state.get("tokens", 0) == 0
        assert {k: dst.company_budget.get(k) for k in ("tokens", "cost_usd", "period")} == \
            {"tokens": 900000, "cost_usd": 40.0, "period": "month"}
        assert not (dst.company_budget.get("state") or {}).get("tokens")
        # Playbook, with trigger words.
        assert [(l["topic"], l["text"], l.get("triggers")) for l in dst.lessons] == \
            [(l["topic"], l["text"], l.get("triggers")) for l in src.lessons]
        assert dst.lessons[1]["triggers"] == ["etsy", "bundle"]
        assert "300 dpi" in (dst.root / "PLAYBOOK.md").read_text(encoding="utf-8")
        # It survives a save and reload like any business.
        dst.save_state()
        assert json.loads((dst.meta / "state.json").read_text(encoding="utf-8"))["routines"][0]["title"] == dr.title

        # A second import gets a name that's free; a given name is used; a taken name is refused.
        assert _import(c, data, multipart=False).json()["name"] == f"{src.company_name} (copy) 2"
        assert _import(c, data, name="Coloring Co").json()["name"] == "Coloring Co"
        assert _import(c, data, name="Coloring Co").status_code == 400


def test_imported_agents_start_paused(tmp_path, monkeypatch):
    with _app(tmp_path, monkeypatch) as c:
        src = _setup_company(c)
        for a in src.agents.values():      # even if the source was running, the copy is paused
            c.post(f"/api/agents/{a.id}/resume")
        new = _import(c, _export(c, src.company_id)).json()
        dst = c.app.state.companies.orgs[new["id"]]
        alive = [a for a in dst.agents.values() if a.alive]
        assert alive and all(a.status == PAUSED for a in alive)
        assert all(dst.runtimes[a.id].paused for a in alive)
        assert all(any(tpl.IMPORTED_NOTE in e.text for e in a.log) for a in alive)
        assert any(tpl.IMPORTED_NOTE in f.text for f in dst.feed)
        assert not dst.tasks and not dst.directives
        some = alive[0]
        assert c.post(f"/api/agents/{some.id}/resume", headers={"X-Company": new["id"]}).status_code == 200
        assert not dst.runtimes[some.id].paused


def test_no_secrets_in_the_zip(tmp_path, monkeypatch):
    monkeypatch.setenv("WIDGET_API_KEY", FAKE_ENV_VALUE)
    from workforce.secrets import forget_cache
    forget_cache()
    with _app(tmp_path, monkeypatch) as c:
        src = _setup_company(c)
        worker = next(a for a in src.agents.values() if a.title == "Illustrator")
        c.post(f"/api/agents/{worker.id}/guidance", json={"text": f"Use the shop key {FAKE_KEY} for uploads."})
        next(a for a in src.agents.values() if a.title == "CEO").notebook = f"env value {FAKE_ENV_VALUE}"
        (src.root / "notes.txt").write_text(f"key: {FAKE_KEY}\nhello", encoding="utf-8")
        (src.root / "secrets.env").write_text(f"ANTHROPIC_API_KEY={FAKE_KEY}\n", encoding="utf-8")
        (src.root / ".env").write_text("X=1\n", encoding="utf-8")
        (src.root / "art").mkdir()
        (src.root / "art" / "page1.svg").write_text("<svg/>", encoding="utf-8")
        (src.root / "big.bin").write_bytes(b"\0")
        monkeypatch.setattr(tpl, "MAX_FILE", 10 ** 6)   # stands in for the 20 MB limit
        (src.root / "huge.bin").write_bytes(b"\0" * 2 * 10 ** 6)

        data = _export(c, src.company_id, files=True)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = set(z.namelist())
            blob = b"".join(z.read(n) for n in names)
            cj = json.loads(z.read("company.json"))
        assert FAKE_KEY.encode() not in blob and FAKE_ENV_VALUE.encode() not in blob
        assert b"[REDACTED]" in blob
        assert "Use the shop key [REDACTED] for uploads." in [a["guidance"] for a in cj["agents"]]
        assert {"files/notes.txt", "files/art/page1.svg", "files/big.bin"} <= names
        assert not any(n.endswith(("secrets.env", ".env", "huge.bin")) or "/.workforce/" in n
                       or n.startswith("files/.workforce") for n in names)
        skipped = {s["path"]: s["reason"] for s in cj["skipped_files"]}
        assert "secret" in skipped["secrets.env"] and "secret" in skipped[".env"] and "MB" in skipped["huge.bin"]

        # Files come back in the new company's folder.
        new = _import(c, data).json()
        dst = c.app.state.companies.orgs[new["id"]]
        assert (dst.root / "art" / "page1.svg").read_text(encoding="utf-8") == "<svg/>"
        assert "[REDACTED]" in (dst.root / "notes.txt").read_text(encoding="utf-8")
        assert not (dst.root / "secrets.env").exists()


def _zip(entries: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for n, body in entries.items():
            z.writestr(n, body)
    return buf.getvalue()


GOOD = json.dumps({"format": tpl.FORMAT, "version": 1, "name": "Evil",
                   "agents": [{"key": "a1", "name": "Ava", "title": "CEO", "kind": "leader", "tier": "executive"}]})


def test_path_traversal_and_bad_zips_are_rejected(tmp_path, monkeypatch):
    with _app(tmp_path, monkeypatch) as c:
        before = set(c.app.state.companies.meta)
        for bad in ["files/../../evil.txt", "../evil.txt", "files/a/../../../evil.txt", "/abs/evil.txt",
                    "C:/evil.txt", "files\\..\\..\\evil.txt", "files/c:evil.txt"]:
            r = _import(c, _zip({"company.json": GOOD, bad: "boom"}))
            assert r.status_code == 400 and "Unsafe path" in r.json()["detail"], bad
        assert not list(tmp_path.rglob("evil.txt"))
        assert _import(c, b"not a zip").status_code == 400
        assert _import(c, _zip({"readme.txt": "hi"})).status_code == 400            # no company.json
        assert _import(c, _zip({"company.json": "{\"format\": \"other\"}"})).status_code == 400
        monkeypatch.setattr(tpl, "MAX_UNPACKED", 1000)
        r = _import(c, _zip({"company.json": GOOD, "files/big.txt": "x" * 5000}))
        assert r.status_code == 400 and "MB" in r.json()["detail"]
        assert set(c.app.state.companies.meta) == before, "nothing was created"


def test_hand_written_template_is_made_safe(tmp_path, monkeypatch):
    """Unknown tiers fall back, loops in the chart are cut, a template can't write Workforce's own state."""
    cj = json.dumps({"format": tpl.FORMAT, "version": 1, "name": "Hand made",
                     "agents": [{"key": "a1", "name": "Ava", "title": "CEO", "kind": "leader", "tier": "no-such-tier", "parent": "a2"},
                                {"key": "a2", "name": "Ben", "title": "VP", "kind": "leader", "tier": "manager", "parent": "a1"},
                                {"key": "a3", "name": "Cleo", "title": "Writer", "kind": "worker", "tier": "junior", "parent": "a3"}],
                     "routines": [{"title": "x", "brief": "y", "assignee": "a9", "schedule": "daily 09:00"},
                                  {"title": "Daily", "brief": "Do it", "assignee": "a3", "schedule": "nonsense"}],
                     "playbook": [{"topic": "t", "text": "a lesson"}]})
    with _app(tmp_path, monkeypatch) as c:
        r = _import(c, _zip({"company.json": cj, "files/.workforce/state.json": "{}", "files/ok.md": "hi"}))
        assert r.status_code == 200, r.text
        dst = c.app.state.companies.orgs[r.json()["id"]]
        by = {a.name: a for a in dst.agents.values()}
        by.update({"Ava": by["CEO"], "Ben": by["VP"], "Cleo": by["Writer"]})   # staff are named by title on import
        assert by["Ava"].tier != "no-such-tier" and by["Ava"].tier in dst.cfg["tiers"]
        assert by["Cleo"].parent_id is None, "a worker can't report to itself"
        assert by["Ava"].parent_id is None or by["Ben"].parent_id is None, "the loop is cut"
        assert not dst.routines, "routines for missing people or with bad schedules are dropped"
        assert [l["text"] for l in dst.lessons] == ["a lesson"]
        assert (dst.root / "ok.md").exists()


def test_import_skips_tooling_folders_at_any_depth_and_windows_device_names(tmp_path, monkeypatch):
    bad = ["files/.GIT/config", "files/.git./config", "files/.git /hooks/pre-commit", "files/sub/.Workforce/x",
           "files/a/b/.git/config", "files/NUL.txt", "files/docs/con", "files/com1.log", "files/LPT9 .md",
           "files/node_modules/x.js", "files/.claude/settings.json", "files/.Claude/agents/x.md", "files/.mcp.json",
           "files/CLAUDE.md", "files/.vscode/tasks.json", "files/CONIN$", "files/COM0.txt"]
    company, files = tpl.open_zip(_zip({"company.json": GOOD, "files/ok.md": "hi", "files/sub/notes.md": "n",
                                        **{n: "boom" for n in bad}}))
    assert sorted(rel for rel, _ in files) == ["ok.md", "sub/notes.md"]
    with _app(tmp_path, monkeypatch) as c:
        r = _import(c, _zip({"company.json": GOOD, "files/ok.md": "hi", **{n: "boom" for n in bad}}))
        assert r.status_code == 200, r.text
        dst = c.app.state.companies.orgs[r.json()["id"]]
        assert (dst.root / "ok.md").exists()
        assert not any(p.name in ("config", "x", "pre-commit") for p in dst.root.rglob("*"))
        assert not (dst.root / "sub").exists() and not (dst.root / "docs").exists()


def _link_dir(link, target) -> bool:
    """A directory link: a junction on Windows (no admin rights needed), else a symlink. False if not allowed."""
    import os
    import subprocess
    if os.name == "nt":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        return r.returncode == 0 and link.exists()
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


def test_export_never_follows_links_out_of_the_workspace(tmp_path):
    import pytest
    root, outside = tmp_path / "ws", tmp_path / "outside"
    (root / "art").mkdir(parents=True)
    outside.mkdir()
    (outside / "private.txt").write_text("not yours", encoding="utf-8")
    (root / "art" / "page.svg").write_text("<svg/>", encoding="utf-8")
    (root / "Sub").mkdir()
    (root / "Sub" / ".GIT").mkdir()
    (root / "Sub" / ".GIT" / "config").write_text("x", encoding="utf-8")
    if not _link_dir(root / "linked", outside):
        pytest.skip("can't make a directory link here")
    keep, _ = tpl._workspace_files(root)
    names = [rel for _, rel in keep]
    assert names == ["art/page.svg"], names


def test_the_boss_answers_never_go_into_a_template(tmp_path):
    root = tmp_path / "ws"
    (root / "docs" / "boss-decisions").mkdir(parents=True)
    (root / "docs" / "boss-decisions" / "q_1.md").write_text("29 Legal name: Jane Example, jane@example.com", encoding="utf-8")
    (root / "docs" / "README.md").write_text("hi", encoding="utf-8")
    keep, skipped = tpl._workspace_files(root)
    assert [r for _, r in keep] == ["docs/README.md"]
    assert skipped and skipped[0][0] == "docs/boss-decisions/q_1.md" and "boss's answers" in skipped[0][1]
