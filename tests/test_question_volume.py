"""Only ordinary human-facing questions participate. Nothing answers a question on the owner's behalf."""
import pytest

from conftest import make_cfg, run
from workforce.org import Org
from workforce.tools import ToolError


def test_repeat_decision_across_question_tools(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        chief = org.comms_agent()
        rt = org.runtimes[chief.id]
        text = "Which paper for the winter brochure?"
        await rt.tools["report_to_boss"].handler(rt, {"message": text, "needs_reply": True})
        q, = org.open_questions_from(chief.id)
        with pytest.raises(ToolError, match="already open"):
            await rt.tools["report_to_boss"].handler(rt, {"message": " WHICH paper for the winter  brochure? ", "needs_reply": True})
        org.answer(q.id, by="human", answer="Use recycled paper")
        with pytest.raises(ToolError, match="Use recycled paper"):
            await rt.tools["report_to_boss"].handler(rt, {"message": text, "needs_reply": True})
        delegated = org.ask(org.top_leaders()[0].id, text, to_id=chief.id)
        with pytest.raises(ToolError, match="Use recycled paper"):
            await rt.tools["pass_question_to_boss"].handler(rt, {"question_id": delegated.id})
        assert delegated.to_id == chief.id and delegated.status == "open"
        assert not org.open_questions_from(chief.id)
        assert len([f for f in org.feed if f.kind == "question"]) == 1
        await org.stop()
    run(go())


def test_group_a_burst_without_answering_or_losing_open_questions(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        chief = org.comms_agent()
        rt = org.runtimes[chief.id]

        async def ask(text, **kw):
            return await rt.tools["report_to_boss"].handler(rt, {"message": text, "needs_reply": True, **kw})

        await ask("Which paper?")
        await ask("Which ink?")
        ids = [q.id for q in org.open_questions_from(chief.id)]
        with pytest.raises(ToolError, match="numbered"):
            await ask("Which cover?")
        assert [q.id for q in org.open_questions_from(chief.id)] == ids
        await ask("1. Which paper?\n2. Which ink?\n3. Which cover?", replaces=ids)
        q, = org.open_questions_from(chief.id)
        assert "Which cover?" in q.text and all(org.questions[i].status == "cancelled" for i in ids)
        assert not q.answer
        await ask("Which binding?")
        await ask("Printer hold expires now. Cancel it?", separate_reason="Unrelated deadline today")
        assert len(org.open_questions_from(chief.id)) == 3
        with pytest.raises(ToolError, match="already open"):
            await ask("Which binding?", separate_reason="Independent")
        assert all(not item.answer for item in org.open_questions_from(chief.id))
        await org.stop()
    run(go())
