"""Pictures on questions and reports to the boss: attach, validate, pass on, and serve."""
import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import prompts
from workforce.models import Directive
from workforce.org import Org
from workforce.server import create_app
from workforce.tools import ToolError

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32   # enough to be a file with an image name


def _art(root):
    (root / "art").mkdir(parents=True, exist_ok=True)
    for n in ("excavator.png", "track_before.png", "track_after.png"):
        (root / "art" / n).write_bytes(PNG)
    (root / "art" / "notes.txt").write_text("not a picture")


async def _call(org, agent, tool, args):
    rt = org.runtimes[agent.id]
    return await rt.tools[tool].handler(rt, args)


def test_approval_question_carries_images_and_pairs(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        zoe = org.comms_agent()
        _art(org.root)
        r = await _call(org, zoe, "report_to_boss", {
            "message": "Approve the art fixes?\nexcavator.png: remove the extra arms; track: outline only.\nA) Approve (recommended)\nB) Redo",
            "needs_reply": True, "approval_of_images": True, "images": ["art/excavator.png"],
            "pairs": [["art/track_before.png", "art/track_after.png"]]})
        q = org.questions[r.split("(")[1].split(")")[0]]
        assert q.approval and q.images == ["art/excavator.png", "art/track_before.png", "art/track_after.png"]
        assert q.pairs == [["art/track_before.png", "art/track_after.png"]]
        f = next(f for f in org.feed if f.question_id == q.id)
        assert f.images == q.images and f.pairs == q.pairs, "the feed item shows them too"
        assert "images" in q.to_dict() and "pairs" in f.to_dict()
        # a path named in the text is attached by itself
        await _call(org, zoe, "report_to_boss", {"message": "Done: art/excavator.png is fixed."})
        assert org.feed[-1].images == ["art/excavator.png"]
        # validation
        for bad, why in ((["../secret.png"], "outside"), (["art/missing.png"], "doesn't exist"),
                         (["art/notes.txt"], "isn't an image")):
            with pytest.raises(ToolError, match=why):
                await _call(org, zoe, "report_to_boss", {"message": "Look", "images": bad})
        with pytest.raises(ToolError, match="attach the images"):
            await _call(org, zoe, "report_to_boss", {"message": "Approve the new cover?", "needs_reply": True,
                                                      "approval_of_images": True})
        await org.stop()
    run(go())


def test_leader_images_reach_the_chief_of_staff(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        ceo, zoe = org.top_leaders()[0], org.comms_agent()
        org.runtimes[zoe.id].pause()            # keep its inbox for the test
        _art(org.root)
        org.directives["dr_boss"] = Directive("dr_boss", "Fix the art", zoe.id)
        org.directives["dr_brief"] = Directive("dr_brief", "Fix the art", ceo.id, from_id=zoe.id, origin_id="dr_boss")
        await _call(org, ceo, "report_to_boss", {"message": "Art fixed; approve?", "directive_id": "dr_brief",
                                                  "needs_reply": True, "approval_of_images": True,
                                                  "images": ["art/excavator.png"]})
        q = next(q for q in org.questions.values() if q.from_id == ceo.id)
        assert q.to_id == zoe.id and q.images == ["art/excavator.png"]
        ev = next(ev for ev in zoe.inbox if ev.get("ref") == q.id)
        assert "art/excavator.png" in ev["text"] and "images=[...]" in ev["text"]
        assert "never ask the boss to approve art" in prompts.comms_system(org, zoe)
        await org.stop()
    run(go())


def test_images_are_served_from_the_workspace(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    with TestClient(create_app(cfg)) as c:
        _art(c.app.state.org.root)
        r = c.get("/api/file", params={"path": "art/excavator.png"})
        assert r.status_code == 200 and r.content == PNG
        assert c.get("/api/file", params={"path": "../outside.png"}).status_code in (400, 403, 404)
