"""Company-wide search: one box (and one agent tool) finds tasks, directives, questions, the feed, the Brain, lessons,
outputs, files and staff."""
import os
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import artifacts, brain, search, tables
from workforce.org import Org
from workforce.prompts import comms_system, leader_system
from workforce.runtime import BaseRuntime
from workforce.server import create_app
from workforce.tools import tools_for
from workforce.tools.lookup import TOP, search_company

KEY = "sk-ant-" + "a1B2c3D4e5F6g7H8i9J0kLmNoPqRsTuV"   # looks like an Anthropic key; built here so no scanner trips on it


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """Nobody works on their own during these tests, and every test walks the workspace afresh."""
    monkeypatch.setattr(BaseRuntime, "start", lambda self: None)
    search.clear_cache()
    yield
    search.clear_cache()


def _org(tmp_path):
    org = Org(make_cfg(tmp_path))
    ceo = org.hire(kind="leader", tier=None, title="CEO", specialty="", parent_id=None, by="human")
    w = org.hire(kind="worker", tier=None, title="Illustrator", specialty="Draws book art", parent_id=ceo.id, by="human")
    return org, ceo, w


def _rt(org, agent):
    rt = type("RT", (), {})()
    rt.org, rt.cfg, rt.agent, rt.current_task = org, org.cfg, agent, None
    return rt


def _link_dir(link, target) -> bool:
    """A directory link: a junction on Windows (no admin rights needed), else a symlink. False if not allowed."""
    import subprocess
    if os.name == "nt":
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True)
        return r.returncode == 0 and link.exists()
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        return False


# ---------------------------------------------------------------- ranking and snippets
def test_whole_words_beat_partial_matches_and_every_word_must_appear(tmp_path):
    org, ceo, w = _org(tmp_path)
    part = org.assign(by=ceo.id, assignee_id=w.id, title="Discovery notes", instructions="what we discovered")
    whole = org.assign(by=ceo.id, assignee_id=w.id, title="Notes", instructions="Pick the cover finish")
    starts = org.assign(by=ceo.id, assignee_id=w.id, title="Notes", instructions="Three coverings to try")
    plural = org.assign(by=ceo.id, assignee_id=w.id, title="Notes", instructions="Two covers")
    plural.updated_ts = time.time() - 60 * 86400
    part.updated_ts = starts.updated_ts = time.time()   # newest, but only partial matches
    whole.updated_ts = time.time() - 30 * 86400
    ids = [h["id"] for h in search.search(org, "cover", kinds=["task"])]
    assert ids == [whole.id, plural.id, starts.id, part.id]
    # Every word must appear somewhere (title or text).
    assert [h["id"] for h in search.search(org, "cover finish", kinds="task")] == [whole.id]
    assert search.search(org, "cover zebra") == []
    assert search.search(org, "   ") == [] and search.search(org, "") == []


def test_newer_items_rank_higher_and_title_matches_count_extra(tmp_path):
    org, ceo, w = _org(tmp_path)
    old = org.assign(by=ceo.id, assignee_id=w.id, title="Job A", instructions="price the pricing sheet")
    new = org.assign(by=ceo.id, assignee_id=w.id, title="Job B", instructions="price the pricing sheet")
    old.updated_ts, new.updated_ts = time.time() - 90 * 86400, time.time()
    titled = org.assign(by=ceo.id, assignee_id=w.id, title="Pricing", instructions="see sheet")
    titled.updated_ts = time.time() - 90 * 86400
    ids = [h["id"] for h in search.search(org, "pricing", kinds=["task"])]
    assert ids == [titled.id, new.id, old.id]


def test_snippet_is_cut_around_the_match(tmp_path):
    org, ceo, w = _org(tmp_path)
    text = "filler words here " * 40 + "the MATTE cover wins" + " more filler after" * 40
    t = org.assign(by=ceo.id, assignee_id=w.id, title="Long brief", instructions=text)
    h = search.search(org, "matte", kinds=["task"])[0]
    assert h["id"] == t.id and h["link"] == f"task:{t.id}"
    assert "the MATTE cover wins" in h["snippet"]
    assert h["snippet"].startswith("…") and h["snippet"].endswith("…")
    assert len(h["snippet"]) <= search.SNIPPET + 2
    assert "\n" not in h["snippet"]
    assert search.snippet("short text", ["nothing"]) == "short text"


def test_every_kind_is_found(tmp_path):
    org, ceo, w = _org(tmp_path)
    t = org.assign(by=ceo.id, assignee_id=w.id, title="Write blurb", instructions="Plain")
    t.result = "Wrote the zephyr blurb"
    d = org.directive("Launch the zephyr line", to_id=ceo.id)
    q = org.ask(w.id, "Which font for zephyr?", to_id="human")
    org.answer(q.id, by="human", answer="Use Inter")
    q2 = org.ask(w.id, "Which colour?", to_id="human")
    org.answer(q2.id, by="human", answer="zephyr blue")
    f = org._feed("report", "Shipped the zephyr page", from_id=ceo.id)
    card = brain.add(org, "Zephyr books cost $12", "pricing")
    lesson = org.record_lesson(w.id, "art", "Zephyr art needs a white border")
    (org.root / "art").mkdir()
    (org.root / "art" / "zephyr-cover.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    artifacts.record(org, org.root / "art" / "zephyr-cover.png", w.id, t.id)
    (org.root / "copy.md").write_text("The zephyr tagline", encoding="utf-8")
    z = org.hire(kind="worker", tier=None, title="Zephyr Writer", specialty="", parent_id=ceo.id, by="human")
    tables.create(org, "orders", "customer, product")
    row = tables.add_row(org, "orders", {"customer": "Ann", "product": "Zephyr pack"})

    hits = search.search(org, "zephyr", limit=200)
    found = {(h["kind"], h["id"]) for h in hits}
    for want in [("task", t.id), ("directive", d.id), ("question", q.id), ("question", q2.id), ("feed", f.id),
                 ("brain", card["id"]), ("lesson", lesson["id"]), ("artifact", "art/zephyr-cover.png"),
                 ("file", "art/zephyr-cover.png"), ("file", "copy.md"), ("agent", z.id), ("row", row["id"])]:
        assert want in found, want
    assert {h["kind"] for h in hits} == set(search.KINDS)
    for h in hits:
        assert set(h) >= {"kind", "id", "title", "snippet", "ts", "link", "score"}
        assert h["link"] == f"{h['kind']}:{h['id']}"
    art = next(h for h in hits if h["kind"] == "artifact")
    assert art["artifact"]["kind"] == "image" and art["artifact"]["exists"] and art["artifact"]["task_title"] == "Write blurb"
    # kinds narrows the search
    assert {h["kind"] for h in search.search(org, "zephyr", kinds=["brain", "lesson"])} == {"brain", "lesson"}
    assert {h["kind"] for h in search.search(org, "zephyr", kinds="file")} == {"file"}


# ---------------------------------------------------------------- files
def test_file_contents_are_searched_without_following_links(tmp_path):
    org, ceo, w = _org(tmp_path)
    root = org.root
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("quokka secret plans", encoding="utf-8")
    (root / "docs").mkdir()
    (root / "docs" / "plan.md").write_text("line one\nthe quokka plan\n", encoding="utf-8")
    (root / "docs" / "big.txt").write_text("quokka " + "x" * (search.MAX_FILE_TEXT + 10), encoding="utf-8")
    (root / "docs" / "blob.bin").write_bytes(b"quokka\0\0binary")
    if not _link_dir(root / "linked", outside):
        pytest.skip("can't make a directory link here")
    try:
        os.symlink(outside / "private.txt", root / "docs" / "link.txt")
    except (OSError, NotImplementedError):
        pass   # file symlinks need extra rights on Windows: the directory junction still covers the rule
    hits = search.search(org, "quokka", kinds=["file"])
    assert [h["id"] for h in hits] == ["docs/plan.md"]
    assert "the quokka plan" in hits[0]["snippet"]
    # A big or binary file is still found by its name.
    assert [h["id"] for h in search.search(org, "blob", kinds=["file"])] == ["docs/blob.bin"]
    assert [h["id"] for h in search.search(org, "big.txt", kinds=["file"])] == ["docs/big.txt"]
    assert not any("linked" in h["id"] or "link.txt" in h["id"] for h in search.search(org, "private", kinds=["file"]))


def test_tooling_folders_and_workforce_files_are_skipped(tmp_path):
    org, ceo, w = _org(tmp_path)
    root = org.root
    for folder in (".git", "node_modules/pkg", ".venv/lib", "sub/.GIT"):
        (root / folder).mkdir(parents=True, exist_ok=True)
        (root / folder / "notes.txt").write_text("wombat", encoding="utf-8")
    for i in range(5):
        org.audit("human", "wombat_action", None, {"note": f"wombat {i}"})
    (root / ".workforce" / "wombat.txt").write_text("wombat", encoding="utf-8")
    assert "wombat" in (root / ".workforce" / "audit.jsonl").read_text(encoding="utf-8")
    assert search.search(org, "wombat") == []
    (root / "real.txt").write_text("wombat", encoding="utf-8")
    search.clear_cache()
    assert [h["id"] for h in search.search(org, "wombat")] == ["real.txt"]


def test_file_cache_rereads_only_changed_files(tmp_path, monkeypatch):
    org, ceo, w = _org(tmp_path)
    (org.root / "a.md").write_text("alpha", encoding="utf-8")
    (org.root / "b.md").write_text("beta", encoding="utf-8")
    reads = []
    real = search._read_text
    monkeypatch.setattr(search, "_read_text", lambda p, size: reads.append(p.name) or real(p, size))
    search.workspace_files(org.root, force=True)
    assert sorted(reads) == ["a.md", "b.md"]
    reads.clear()
    search.workspace_files(org.root)            # within WALK_EVERY_S: straight from the cache
    assert reads == []
    (org.root / "b.md").write_text("beta gamma", encoding="utf-8")   # size changes
    search.workspace_files(org.root, force=True)
    assert reads == ["b.md"]
    assert [h["id"] for h in search.search(org, "gamma", kinds=["file"])] == ["b.md"]


def test_secrets_are_redacted_in_snippets(tmp_path):
    org, ceo, w = _org(tmp_path)
    (org.root / "setup.md").write_text(f"Pelican setup: export ANTHROPIC_API_KEY={KEY} then run", encoding="utf-8")
    t = org.assign(by=ceo.id, assignee_id=w.id, title="Pelican deploy", instructions=f"use key {KEY} for pelican")
    hits = search.search(org, "pelican")
    assert {h["id"] for h in hits} >= {"setup.md", t.id}
    for h in hits:
        assert KEY not in h["snippet"] and KEY not in h["title"]
        assert KEY[:20] not in h["snippet"]
    assert any("[REDACTED]" in h["snippet"] for h in hits)
    # A secret-looking file name is found by name, but its text isn't read.
    (org.root / ".env").write_text("PELICAN_TOKEN=whatever", encoding="utf-8")
    search.clear_cache()
    env = next(h for h in search.search(org, "env", kinds=["file"]) if h["id"] == ".env")
    assert env["snippet"] == "" and env["text"] is False


# ---------------------------------------------------------------- agent tool
def test_search_company_tool(tmp_path):
    org, ceo, w = _org(tmp_path)
    org.assign(by=ceo.id, assignee_id=w.id, title="Cover options", instructions="Matte or gloss cover")
    brain.add(org, "Covers are always matte", "rules")
    for i in range(15):
        (org.root / f"draft-{i}.md").write_text("cover draft", encoding="utf-8")
    out = run(search_company(_rt(org, w), {"query": "cover"}))
    lines = [l for l in out.splitlines() if l.startswith("- ")]
    assert len(lines) == TOP == 10
    assert "Cover options" in out and "Brain fact" in out
    only = run(search_company(_rt(org, w), {"query": "matte", "kinds": ["brain"]}))
    assert only.startswith("- Brain fact") and "Cover options" not in only
    assert run(search_company(_rt(org, w), {"query": "nothinglikethis"})) == "No matches."
    from workforce.tools import ToolError
    with pytest.raises(ToolError):
        run(search_company(_rt(org, w), {"query": "  "}))
    with pytest.raises(ToolError):
        run(search_company(_rt(org, w), {"query": "cover", "kinds": ["planets"]}))


def test_every_agent_has_the_tool_and_leaders_are_told_to_search_first(tmp_path):
    org, ceo, w = _org(tmp_path)
    for kind, role in (("worker", ""), ("leader", ""), ("leader", "comms")):
        assert "search_company" in {t.name for t in tools_for(kind, org.cfg, role)}, (kind, role)
    assert "search_company" in leader_system(org, ceo)
    cos = org.hire(kind="leader", tier=None, title="Chief of Staff", specialty="", parent_id=None, by="human",
                   role_tag="comms")
    assert "search_company" in comms_system(org, cos)


# ---------------------------------------------------------------- API
def _app(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    return TestClient(create_app(cfg))


def test_search_api_per_business_and_across_all(tmp_path, monkeypatch):
    with _app(tmp_path, monkeypatch) as c:
        first = c.get("/api/companies").json()["current"]
        bike = c.post("/api/companies", json={"name": "Bike Shop"}).json()["id"]
        orgs = c.app.state.companies.orgs
        o1, o2 = orgs[first], orgs[bike]
        brain.add(o1, "Narwhal mugs cost $9", "pricing")
        (o2.root / "narwhal.md").write_text(f"narwhal bikes, key {KEY}", encoding="utf-8")

        r = c.get("/api/search", params={"q": "narwhal"}).json()
        assert [(h["kind"], h["company_id"]) for h in r["hits"]] == [("brain", first)]
        assert r["words"] == ["narwhal"]

        r = c.get("/api/search", params={"q": "narwhal"}, headers={"X-Company": bike}).json()
        assert [(h["kind"], h["id"]) for h in r["hits"]] == [("file", "narwhal.md")]
        assert KEY not in r["hits"][0]["snippet"] and "[REDACTED]" in r["hits"][0]["snippet"]

        r = c.get("/api/search", params={"q": "narwhal", "all_companies": "1"}).json()
        assert r["all_companies"] is True
        assert {(h["company_id"], h["kind"]) for h in r["hits"]} == {(first, "brain"), (bike, "file")}
        assert {h["company"] for h in r["hits"]} == {o1.company_name, "Bike Shop"}

        r = c.get("/api/search", params={"q": "narwhal", "kinds": "file", "all_companies": "1"}).json()
        assert [h["kind"] for h in r["hits"]] == ["file"]
        assert c.get("/api/search", params={"q": "narwhal", "kinds": "planets"}).status_code == 400
        assert c.get("/api/search", params={"q": ""}).json()["hits"] == []
        assert len(c.get("/api/search", params={"q": "the", "limit": 2}).json()["hits"]) <= 2
