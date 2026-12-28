"""Owner document review against a real, paused demo business."""
import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg
from workforce import artifacts
from workforce.server import create_app

MAP = "ideas/roadmap.md"
PITCH = "ideas/pitch.md"


@pytest.fixture
def business(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as client:
        companies = client.app.state.companies
        org = companies.orgs[companies.default_id]
        client.post(f"/api/companies/{org.company_id}/pause").raise_for_status()
        assert org.halted
        (org.root / "ideas").mkdir()
        yield client, org


def read(client, path):
    return client.get("/api/documents/read", params={"path": path}).raise_for_status().json()


def review(client, doc, action, **kw):
    payload = {key: doc[key] for key in ("path", "version", "qid")}
    return client.post("/api/documents/review", json=dict(payload, action=action, **kw))


def updates(org, path):
    return [m["text"] for m in org.chats.get(org.comms_agent().id, {}).get("msgs", []) if m.get("review_path") == path]


def pending(client, org):
    (org.root / MAP).write_text("# The orchard\n\n## Milestone 1: Plant trees\n- Plant six trees.\n", encoding="utf8")
    qid = client.post("/api/files/ask_approval", json={"path": MAP}).raise_for_status().json()["question_id"]
    doc = read(client, MAP)
    assert doc["qid"] == qid and doc["state"] == "Needs your OK" and doc["held"]        # the business is paused
    return doc, org.questions[qid]


def test_roadmap_comment_then_approve_closes_the_same_card_once(business):
    client, org = business
    doc, q = pending(client, org)
    review(client, doc, "comment", quote="Plant six trees.", note="Use local trees.").raise_for_status()
    assert q.status == "open" and "Use local trees." in q.thread[-1]["text"]
    assert "Plant six trees." in updates(org, MAP)[0]
    review(client, doc, "approve").raise_for_status()
    assert sum("Use local trees." in e["text"] for e in org.agents[q.from_id].inbox) == 1
    assert q.status == "answered" and org.roadmaps["files"][MAP]["state"] == "approved"
    assert review(client, doc, "approve").status_code == 409
    current = read(client, MAP)
    assert current["state"] == "Approved" and not current["qid"]
    assert len(updates(org, MAP)) == 2 and "You approved" in updates(org, MAP)[-1]
    assert current["history"][0]["text"] == updates(org, MAP)[-1]
    assert [x.id for x in org.questions.values() if x.roadmap_for == MAP] == [q.id]


def test_roadmap_change_goes_to_the_card(business):
    client, org = business
    doc, q = pending(client, org)
    review(client, doc, "change", note="Plant plums instead.", quote="Plant six trees.").raise_for_status()
    rec = org.roadmaps["files"][MAP]
    assert rec["state"] == "changes" and q.status == "answered"
    assert "Plant plums instead." in rec["note"] and "Plant six trees." in rec["note"]
    assert "Plant plums instead." in updates(org, MAP)[0]


def test_roadmap_edited_while_open_cannot_be_approved(business):
    client, org = business
    doc, q = pending(client, org)
    (org.root / MAP).write_text("# Roadmap\nChange everything.", encoding="utf8")
    for version in (doc, read(client, MAP)):
        assert review(client, version, "approve").status_code == 409
    assert q.status == "open" and not updates(org, MAP)


def test_output_review_and_local_picture_allowlist(business):
    client, org = business
    maker = org.top_leaders()[0]
    (org.root / "red plum.png").write_bytes(b"demo")
    (org.root / ".private.png").write_bytes(b"hidden")
    text = ("# Our pitch\nA fruit stand.\n![Local](../red%20plum.png)\n![Private](../.private.png)\n"
            "![Other](https://outside.invalid/picture.png)\n![Vector](shape.svg)\n<script>notExecuted()</script>")
    (org.root / PITCH).write_text(text, encoding="utf8")
    art = artifacts.record(org, PITCH, maker.id)
    doc = read(client, PITCH)
    assert doc["text"] == text and set(doc["images"]) == {"red plum.png"}
    assert doc["title"] == "Our pitch" and doc["state"] == "For reading"
    assert client.get("/api/documents/read", params={"path": ".private.png"}).status_code == 404
    review(client, doc, "comment", note="Try pears.", quote="A fruit stand.").raise_for_status()
    assert art["status"] == "commented" and "A fruit stand." in art["comments"][-1]["text"]
    assert any(t.assignee_id == maker.id and "Try pears." in t.instructions for t in org.tasks.values())
    review(client, doc, "approve").raise_for_status()
    assert art["status"] == "approved" and review(client, doc, "approve").status_code == 409
    assert len(updates(org, PITCH)) == 2
    (org.root / PITCH).write_text("# Our pitch\nWe sell cherries.", encoding="utf8")
    assert review(client, doc, "comment", note="Stale").status_code == 409
    assert len(art["comments"]) == 1


@pytest.mark.parametrize("count", [1, 2])
def test_image_question_closes_only_for_a_single_decision(business, count):
    client, org = business
    maker = org.top_leaders()[0]
    images = ["ideas/concept.png", "ideas/other.png"][:count]
    for path in images:
        (org.root / path).write_bytes(b"art")
        artifacts.record(org, path, maker.id)
    q = org.ask(maker.id, "Approve the artwork?", to_id="human", images=images, approval=True)
    doc = read(client, images[0])
    assert doc["qid"] == q.id and doc["card_only"] == (count == 2)
    result = review(client, doc, "approve")
    if count == 2:
        assert result.status_code == 409 and q.status == "open" and not updates(org, images[0])
    else:
        result.raise_for_status()
        assert q.status == "answered" and artifacts.find(org, images[0])["status"] == "approved"
        assert "You approved" in updates(org, images[0])[-1]


def test_report_html_is_converted_to_inert_text(business):
    client, org = business
    path = "ideas/report.html"
    (org.root / path).write_text('<h1>Harvest report</h1><script>notExecuted()</script><p>20 plums</p>'
                                 '<img src="https://outside.invalid/fruit.png">', encoding="utf8")
    org.report_to_boss(org.comms_agent().id, "See [the harvest](ideas/report.html)")
    rows = client.get("/api/documents").raise_for_status().json()["documents"]
    assert any(row["path"] == path for row in rows)
    doc = read(client, path)
    assert "20 plums" in doc["text"] and "notExecuted" not in doc["text"]
    assert not doc["images"] and "outside.invalid" not in doc["text"]


def test_contractions_keep_the_question_link(business):
    client, org = business
    (org.root / PITCH).write_text("# Fruit stand")
    maker = org.top_leaders()[0]
    q = org.ask(maker.id, "I've put it in ideas/pitch.md, it's ready. Approve?", to_id="human")
    doc = read(client, PITCH)
    assert doc["qid"] == q.id and doc["card_only"]
    assert review(client, doc, "approve").status_code == 409
    assert q.status == "open"


def test_image_with_note_approved_once_without_prior_output(business):
    client, org = business
    path = "ideas/fruit.png"
    (org.root / path).write_bytes(b"demo")
    org.ask(org.top_leaders()[0].id, "Approve this?", to_id="human", images=[path], approval=True)
    doc = read(client, path)
    review(client, doc, "comment", note="Nice contrast.").raise_for_status()
    review(client, doc, "approve").raise_for_status()
    assert artifacts.find(org, path)["status"] == "approved"
    current = read(client, path)
    assert current["state"] == "Approved"
    assert review(client, current, "approve").status_code == 409
    org.artifacts.clear()
    assert read(client, path)["state"] == "Approved"


def test_edited_roadmap_before_next_scan(business):
    client, org = business
    doc, _ = pending(client, org)
    review(client, doc, "approve").raise_for_status()
    with (org.root / MAP).open("a") as out:
        out.write("\n## Milestone 2: Buy another orchard\n- Plant a thousand trees.")
    listed = client.get("/api/documents").raise_for_status().json()["documents"]
    for row in (next(d for d in listed if d["path"] == MAP), read(client, MAP)):
        assert row["state"] == "Changed since you approved it"
