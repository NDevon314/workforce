from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from conftest import make_cfg, run
from workforce import daily_tokens
from workforce.models import Task
from workforce.org import Org
from workforce.server import create_app


def test_meter(tmp_path, monkeypatch):
    async def exercise():
        cfg = make_cfg(tmp_path)
        org = Org(cfg)
        await org.start(load=False)
        agent = org.top_leaders()[0]
        for i in range(7):
            key = str(i)
            org.tasks[key] = Task(key, "Review a draft", "private", "human", tokens=9999)
            agent.current_task_id = key
            org.add_usage(agent, i, 1, cached=i, gpt=True)
        org.tasks["tk_other"] = Task("tk_other", "Draft", "", "human", "another")
        org.tasks["6"].instructions = "Review tk_other"
        agent.current_task_id = None
        org.add_usage(agent, 9, 1)
        org.add_claude_usage(2, 1)
        await org.stop()
        saved = Org(cfg)
        assert saved.load_state()
        other = SimpleNamespace(daily_tokens=daily_tokens.fresh())
        companies = SimpleNamespace(orgs={"a": other, "b": saved}, meta={"a": {"name": "Tea"}, "b": {"name": "Coffee"}})
        data = daily_tokens.snapshot(companies)
        assert data["total"] == 41
        first = data["businesses"][0]
        assert first["name"] == "Coffee"
        assert [t["tokens"] for t in first["tasks"]] == [7, 6, 5, 4, 3]
        assert first["tasks"][0]["people"] == [agent.name]
        assert first["tasks"][0]["possible_review"]
        assert first["tasks"][0]["references_other"]
        assert not first["tasks"][1]["references_other"]
        assert "tk_other" not in str(data)
        assert "private" not in str(data)
        monkeypatch.setattr(daily_tokens, "today", lambda: "tomorrow")
        assert daily_tokens.snapshot(companies)["total"] == 0
        daily_tokens.record(saved, 4)
        assert daily_tokens.snapshot(companies)["total"] == 4
    run(exercise())


def test_daily_endpoint(tmp_path, monkeypatch):
    for k in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(k, str(tmp_path))
    with TestClient(create_app(make_cfg(tmp_path))) as client:
        r = client.get("/api/daily-tokens")
        assert r.headers["cache-control"] == "no-store"
        assert r.json()["businesses"]


def test_static_text_is_utf8():
    for path in (Path(__file__).resolve().parents[1] / "static").rglob("*"):
        if path.is_file() and path.suffix not in {".png", ".ico"}:
            text = path.read_text(encoding="utf8")
            assert "\xc2" not in text and "\xe2\u20ac" not in text, path
