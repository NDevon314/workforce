"""Previous decisions can help the asker, without changing the new question."""
import pytest

from conftest import make_cfg, run
from workforce.org import Org


@pytest.mark.parametrize("tool", ["ask_boss", "report_to_boss", "pass_question_to_boss"])
def test_related_decision_only_reaches_asker(tmp_path, tool):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False, halted=True)
        try:
            chief = org.comms_agent()
            rt = org.runtimes[chief.id]
            old = org.ask(chief.id, "Which paper should we use for the winter brochure?")
            org.answer(old.id, by="human", answer="Choose ivory stock.")
            text = "What paper do you prefer for our winter brochure?"
            if tool == "pass_question_to_boss":
                delegated = org.ask(org.top_leaders()[0].id, text, to_id=chief.id)
                args = {"question_id": delegated.id}
            elif tool == "report_to_boss":
                args = {"message": text, "needs_reply": True}
            else:
                args = {"question": text}
            from workforce.tools import leadership
            result = await getattr(leadership, tool)(rt, args)
            assert "Choose ivory stock." in result and "not approval" in result
            current, = [q for q in org.questions.values() if q.to_id == "human" and q.status == "open"]
            assert current.text == text and not current.answer
            assert old.status == "answered" and old.answer == "Choose ivory stock."
            assert "ivory" not in org.feed[-1].text
        finally:
            await org.stop()
    run(go())


@pytest.mark.parametrize("text", ["Which paper should we not use for the winter brochure?",
                                  "Which paper should we use for the summer brochure?",
                                  "Which paper should we use for the winter brochure 2027?"])
def test_related_answer_ignores_changed_scope(text):
    from types import SimpleNamespace
    from workforce.models import Question
    from workforce.tools.leadership import _earlier_answer
    old = Question("old", "A", "human", "Which paper should we use for the winter brochure?",
                   status="answered", answer="Ivory", answered_by="human")
    org = SimpleNamespace(questions={"old": old})
    assert not _earlier_answer(org, Question("new", "A", "human", text), "A")
    assert not _earlier_answer(org, Question("new", "A", "human", old.text, approval=True), "A")
    assert not _earlier_answer(org, Question("new", "B", "human", old.text), "B")
