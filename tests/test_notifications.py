from fastapi.testclient import TestClient

from conftest import make_cfg
from workforce.server import create_app


def test_notification_history_and_read_race(tmp_path):
    app = create_app(make_cfg(tmp_path))
    org = app.state.org
    url = "/api/notifications"
    with TestClient(app) as c:
        org.bus.emit("feed", {"kind": "alert", "id": "a", "text": "Low memory"})
        org.bus.emit("feed", {"kind": "alert", "id": "b", "text": "Another alert"})
        q = dict(to_id="human", status="open", id="q", text="Ready?")
        org.bus.emit("question", q)
        org.bus.emit("feed", dict(q, kind="question", question_id="q"))
        org.bus.emit("chat_unread", {"name": "Pat", "agent_id": "pat", "text": "Done"})
        items = c.get(url).json()["items"]
        assert [n["text"] for n in items[:4]] == ["Pat: Done", "Ready?", "Another alert", "Low memory"]
        data = {"company": org.company_id, "view": "tasks", "text": "<demo>"}
        assert c.post(url, json=data, headers={"Origin": "https://elsewhere.invalid"}).status_code == 403
        assert c.post(url, json=data).is_success
        assert c.post(url + "/read", json={"through": items[0]["id"]}).is_success
        assert c.get(url + "?count=true").json() == {"unread": 1, "items": []}
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        assert any(n["text"] == "<demo>" for n in c.get(url).json()["items"])


def test_history_retains_only_300_and_hides_archived_businesses(tmp_path):
    from contextlib import closing
    from types import SimpleNamespace
    from workforce.notifications import History

    companies = SimpleNamespace(registry=tmp_path / "companies.json", orgs={"demo": object()},
                                meta={"demo": {"name": "Workshop"}})
    history = History(companies)
    with closing(history.connect()) as db, db:
        db.executemany("INSERT INTO notices(company, text) VALUES('demo', ?)",
                       [(str(i),) for i in range(300)])
    history.add("demo", "alert", "test", "One more")
    history.add("archived", "message", "other", "Private archived note")
    rows = history.rows()
    assert len(rows) == history.unread() == 299
    assert rows[0]["text"] == "One more" and rows[-1]["text"] == "2"
    assert all(n["business"] == "Workshop" for n in rows)
