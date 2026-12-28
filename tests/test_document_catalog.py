"""Synthetic workspace records for the owner's Documents tab."""
import os

from conftest import make_cfg
from workforce import artifacts
from workforce.document_catalog import catalog, html_text, safe_path
from workforce.models import Question
from workforce.org import Org


def test_recorded_and_linked_documents(tmp_path):
    org = Org(make_cfg(tmp_path))
    root = org.root
    (root / "odd").mkdir()
    (root / "odd" / "ideas.md").write_text("# Willow pitch\nA game about a tree.")
    artifacts.record(org, "odd/ideas.md")
    (root / "art.png").write_bytes(b"fixture")
    (root / "hero.png").write_bytes(b"fixture")
    artifacts.record(org, "hero.png")
    (root / "other.txt").write_text("Daily notes\nOur first build.")
    org._feed("report", "Read [pitch](odd/ideas.md) and other.txt", images=["art.png"])
    (root / "code.py").write_text("# report")
    artifacts.record(org, "code.py")
    docs = {d["path"]: d for d in catalog(org)}
    assert set(docs) == {"odd/ideas.md", "other.txt", "art.png"}
    pitch = docs["odd/ideas.md"]
    assert pitch["title"] == "Willow pitch" and pitch["summary"] == "A game about a tree."
    assert pitch["group"] == "Pitch" and pitch["artifact"]
    assert docs["other.txt"]["group"] == "Reports" and docs["art.png"]["group"] == "Art"


def test_approval_lifecycle_and_versions(tmp_path):
    org = Org(make_cfg(tmp_path))
    path = org.root / "design.md"
    path.write_text("# Fox design")
    written = path.stat().st_mtime - 5       # Windows' clock ticks in 15 ms: an approval in the same tick looks older than the file
    os.utime(path, (written, written))
    artifacts.record(org, path)
    artifacts.approve(org, ["design.md"])
    first = catalog(org)[0]
    assert first["state"] == "Approved"
    path.write_text("# Fox design\nRevised.")
    os.utime(path, (first["ts"] + 8, first["ts"] + 8))
    assert catalog(org)[0]["state"] == "Changed since you approved it"
    artifacts.record(org, path)
    row = catalog(org)[0]
    assert row["version"] != first["version"] and row["state"] == "Changed since you approved it"
    artifacts.set_aside(org, ["design.md"])
    assert catalog(org)[0]["older"]


def test_roadmap_plan_and_approval_cards(tmp_path):
    org = Org(make_cfg(tmp_path))
    for name in ["a.md", "b.md", "c.md", "d.md", "e.png", "f.png"]:
        (org.root / name).write_text("# Garden")
    org.roadmaps["files"] = {
        "a.md": {"state": "pending", "qid": "q1"},
        "b.md": {"state": "replaced"},
        "c.md": {"state": "pending", "qid": "q2", "ok": True},
    }
    org.questions["q1"] = Question("q1", "leader", "human", "Plan?", plan_for="directive")
    org.questions["q2"] = Question("q2", "leader", "human", "Updated", fixed=True, roadmap_for="c.md")
    org.questions["q3"] = Question("q3", "leader", "human", "Please approve d.md")
    org.questions["q4"] = Question("q4", "leader", "human", "Which?", approval=True, images=["e.png", "f.png"])
    entries = catalog(org)
    assert entries[-1]["path"] == "b.md" and entries[-1]["older"]
    docs = {d["path"]: d for d in entries}
    assert docs["a.md"]["card_only"] and docs["a.md"]["qid"] == "q1"
    assert docs["c.md"]["state"] == "Changed since you approved it" and not docs["c.md"]["card_only"]
    assert docs["d.md"]["state"] == "Needs your OK" and docs["d.md"]["qid"] == "q3"
    assert docs["f.png"]["card_only"] and docs["e.png"]["qid"] == "q4"


def test_private_and_outside_paths(tmp_path):
    org = Org(make_cfg(tmp_path))
    (org.meta / "private.md").write_text("private")
    (tmp_path / "outside.md").write_text("outside")
    for path in [".workforce/private.md", "../outside.md", "//host/file.md", "C:/report.md",
                 "https://host/report.md", "x:stream.md", "x.py", "docs/boss-decisions/q_1.md"]:
        assert safe_path(org, path) is None
    assert "secret" not in html_text("<h1>Pitch</h1><script>secret()</script><p>Read this.</p>")
    assert "# Pitch" in html_text("<h1>Pitch</h1>")


def test_explicit_revisions_keep_newest_and_preserve_other_outputs(tmp_path):
    org = Org(make_cfg(tmp_path))
    for name in ["pitch_v2.md", "pitch_v1.md", "concept-1.png", "concept-2.png"]:
        (org.root / name).write_text("# Garden pitch")
        artifacts.record(org, name)
    assert [r["path"] for r in catalog(org) if r["older"]] == ["pitch_v1.md"]
