"""Another website open in the browser can't change anything here, or listen in; agents' programs don't get your passwords."""
import asyncio

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from conftest import make_cfg, run
from workforce.models import Task
from workforce.org import Org
from workforce.server import create_app

EVIL = ("https://evil.example", "http://127.0.0.1.evil.example", "null", "http://[bad", "http://127.0.0.1:3000",
        "http://localhost")


def test_every_change_and_the_live_connection_are_refused(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path)), base_url="http://127.0.0.1:8765", client=("127.0.0.1", 5000)) as c:
        org = c.app.state.org
        a = org.top_leaders()[0]
        for origin in EVIL:
            h = {"origin": origin}
            assert c.post(f"/api/agents/{a.id}/pause", headers=h).status_code == 403, origin
            assert c.post("/api/directives", json={"text": "hi"}, headers=h).status_code == 403
            with pytest.raises(WebSocketDisconnect):
                with c.websocket_connect("ws://127.0.0.1:8765/ws", headers=h) as ws:
                    ws.receive_json()
        missed = [(m, r.path) for r in c.app.routes for m in getattr(r, "methods", None) or ()
                  if m not in ("GET", "HEAD", "OPTIONS") and not r.path.startswith("/hooks/")
                  and c.request(m, r.path, headers={"origin": EVIL[0]}).status_code != 403]
        assert not missed
        assert a.status != "paused" and not org.directives
        for origin in ("http://127.0.0.1:8765", "http://localhost:8765", None):
            h = {"origin": origin} if origin else {}
            assert c.post("/api/directives", json={"text": "hi"}, headers=h).status_code == 200
            with c.websocket_connect("ws://127.0.0.1:8765/ws", headers=h) as ws:
                assert ws.receive_json()["type"] == "snapshot"
        assert "another website" not in c.post("/hooks/none", headers={"origin": EVIL[0]}).text, "webhooks have their own token"


def test_claude_code_staff_get_no_other_passwords(tmp_path, monkeypatch):
    class Captured(Exception):
        pass

    async def go():
        cfg = make_cfg(tmp_path)
        cfg.setdefault("detected_agents", {})["claude_code"] = True
        monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
        monkeypatch.setenv("CLAUDE_CODE_USE_FOUNDRY", "0")
        for k in ("AWS_SECRET_ACCESS_KEY", "GOOGLE_API_KEY", "AZURE_API_KEY", "SMTP_PASSWORD_SHOP", "OTHER_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
            monkeypatch.setenv(k, "x7Kq92LmZp41TtRw88Yb")
        org = Org(cfg)
        await org.start(load=False, halted=True)
        try:
            a = org.hire(kind="worker", tier="coder", title="Developer", specialty="", parent_id=org.top_leaders()[0].id,
                         by="human")
            got = {}

            async def capture(*args, env=None, **kwargs):
                got.update(env)
                raise Captured
            monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
            with pytest.raises(Captured):
                await org.runtimes[a.id]._run_claude_code(Task("demo", "Sample", "Test", "human"), "coder")
            assert {"CLAUDE_CODE_OAUTH_TOKEN", "AWS_SECRET_ACCESS_KEY"} <= set(got) and "PATH" in {k.upper() for k in got}
            assert not {"GOOGLE_API_KEY", "AZURE_API_KEY", "SMTP_PASSWORD_SHOP", "OTHER_API_KEY", "ANTHROPIC_API_KEY"} & set(got)
        finally:
            await org.stop()
    run(go())
