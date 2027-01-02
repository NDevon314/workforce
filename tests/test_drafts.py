"""What the boss typed and hasn't sent outlives a restart (drafts.py)."""
import time

import pytest
from conftest import make_cfg
from fastapi.testclient import TestClient

from workforce import drafts
from workforce.models import Question
from workforce.server import create_app


@pytest.fixture
def cfg(tmp_path):
    return make_cfg(tmp_path)


def _put(client, **kw):
    return client.post("/api/drafts", json={"set": kw})


def test_typed_text_is_there_after_a_restart_and_gone_once_emptied(cfg):
    with TestClient(create_app(cfg)) as c:
        assert _put(c, request="Paint the red bike", manager="How are").status_code == 200
        assert c.post("/api/drafts", json={"set": {"request": "x"}}, headers={"Origin": "https://evil.example"}).status_code == 403
    with TestClient(create_app(cfg)) as c:
        assert c.get("/api/drafts").json()["drafts"] == {"request": "Paint the red bike", "manager": "How are"}
        _put(c, request=None, manager="")
        assert c.get("/api/drafts").json()["drafts"] == {}


def test_a_key_is_not_written_down(cfg):
    with TestClient(create_app(cfg)) as c:
        secret = "sk-ant-" + "api03-" + "A1b2C3d4" * 8
        _put(c, request="use " + secret)
        assert c.get("/api/drafts").json()["drafts"] == {}
        assert all(secret not in p.read_text(encoding="utf-8") for p in c.app.state.companies.base.glob("drafts*.json"))


def test_an_answer_goes_once_its_question_is_closed_and_old_ones_go(cfg, monkeypatch):
    with TestClient(create_app(cfg)) as c:
        cid, org = next(iter(c.app.state.companies.orgs.items()))
        org.questions["q_1"] = q = Question("q_1", org.top_leaders()[0].id, "human", "Red or blue?")
        key = f"q|{cid}|q_1|own"
        _put(c, **{key: "Red, bec"})
        assert c.get("/api/drafts").json()["drafts"] == {key: "Red, bec"}
        q.status = "answered"
        assert c.get("/api/drafts").json()["drafts"] == {}
        _put(c, request="old")
        now = time.time()
        monkeypatch.setattr(drafts.time, "time", lambda: now + 31 * 86400)
        assert c.get("/api/drafts").json()["drafts"] == {}


def test_the_oldest_go_when_there_are_too_many(cfg, monkeypatch):
    monkeypatch.setattr(drafts, "MOST", 2)
    with TestClient(create_app(cfg)) as c:
        for k in ("a", "b", "c"):
            _put(c, **{k: k})
            time.sleep(0.02)
        assert set(c.get("/api/drafts").json()["drafts"]) == {"b", "c"}
