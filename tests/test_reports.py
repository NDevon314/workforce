from fastapi.testclient import TestClient

from conftest import make_cfg
from workforce.server import create_app


def test_reports_outlast_feed_and_filter_noise(tmp_path):
    app = create_app(make_cfg(tmp_path))
    org = app.state.org
    with TestClient(app) as c:
        a = org.top_leaders()[0]
        org.pause(a.id)
        d = org.directive("Compare options", to_id=a.id)
        org.report_to_boss(a.id, "Progress", d.id)
        assert c.get("/api/reports").json()["reports"] == []
        org.report_to_boss(a.id, "Try A.\nHere is why.", d.id, close=True)
        key = org.feed[-1].id
        org.feed.clear()
        org._feed("report", "Internal update")
        org._feed("lesson", "Note")
        rows = c.get("/api/reports").json()["reports"]
        assert len(rows) == 1 and rows[0]["id"] == key and rows[0]["unread"]
        assert rows[0]["preview"] == "Try A."
        args = {"company": org.company_id, "id": key}
        assert c.post("/api/reports/open", params=args).json()["text"] == "Try A.\nHere is why."
        assert not c.get("/api/reports").json()["reports"][0]["unread"]
        assert c.post("/api/reports/open", params=dict(args, company="missing")).status_code == 409
        (org.root / "research.md").write_text("# Findings\nA good option.", encoding="utf8")
        org.artifacts.append({"path":"research.md"})
        file = next(r for r in c.get("/api/reports").json()["reports"] if r.get("path"))
        assert c.post("/api/reports/open", params=dict(args,id=file["id"])).json()["files"] == ["research.md"]


def test_research_draft_hidden_until_its_task_finishes(tmp_path):
    from workforce.models import Task

    app = create_app(make_cfg(tmp_path))
    org = app.state.org
    with TestClient(app) as c:
        (org.root / "research.md").write_text("# Findings", encoding="utf8")
        task = Task("tk_demo", "Research", "Compare options", None, "human")
        org.tasks[task.id] = task
        org.artifacts.append({"path": "research.md", "task_id": task.id})
        for task.status in ("running", "blocked", "failed"):
            assert not c.get("/api/reports").json()["reports"]
        task.status = "done"
        row, = c.get("/api/reports").json()["reports"]
        task.status = "running"
        assert c.post("/api/reports/open", params={"company": org.company_id, "id": row["id"]}).status_code == 404
        del org.tasks[task.id]


def test_first_visit_marks_old_reports_read_once(tmp_path):
    app = create_app(make_cfg(tmp_path))
    org = app.state.org
    with TestClient(app) as c:
        a = org.top_leaders()[0]
        org.pause(a.id)
        for i in range(2):
            d = org.directive(f"Compare {i}", to_id=a.id)
            org.report_to_boss(a.id, f"Answer {i}", d.id, close=True)
            rows = c.get("/api/reports").json()["reports"]
            assert sum(r["unread"] for r in rows) == i
        assert [r["preview"] for r in c.get("/api/reports").json()["reports"] if r["unread"]] == ["Answer 1"]
