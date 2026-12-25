"""Messages: the boss and one member of staff, back and forth (chat.py)."""
import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for
from workforce.models import new_id
from workforce import chat, plans
from workforce.org import Org, OrgError
from workforce.providers import ProviderError, Reply, ToolCall
from workforce.push import PushHub, message_payload
from workforce.server import create_app


@pytest.fixture(autouse=True)
def _quick(monkeypatch):
    monkeypatch.setattr(chat, "TICK_S", 0.05)
    monkeypatch.setattr(chat, "UNREAD_S", 0.1)


class Brain:
    """A scripted brain for replies only; everyone's real work keeps using the demo brain."""

    def __init__(self, monkeypatch, *answers):
        self.answers, self.calls, self.gate = list(answers), [], None
        real = chat.make_provider

        def make(tc, cfg, rt):
            assert getattr(rt, "chat", False)        # never the agent's own runtime
            p = real(tc, cfg, rt)
            p.chat = self.chat
            return p
        monkeypatch.setattr(chat, "make_provider", make)

    async def chat(self, system, messages, tools):
        self.calls.append((system, messages, tools))
        if self.gate:
            await self.gate.wait()
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a if isinstance(a, Reply) else Reply(text=a, tokens_in=100, tokens_out=10)


def work(text="I'll do that next.", title="Make the cover blue", details="Make the cover blue.", **kw):
    return Reply(text=text, tool_calls=[ToolCall("c1", "hand_over_work", {"title": title, "details": details, **kw})], tokens_in=100, tokens_out=10)


async def company(tmp_path, **kw):
    org = Org(make_cfg(tmp_path, **kw))
    await org.start(load=False)
    return org


def top(org):
    return next(a for a in org.top_leaders() if a.role_tag != "comms")


def worker(org):
    return org.hire(kind="worker", tier="senior", title="Illustrator", specialty="Draws covers", parent_id=top(org).id, by="human")


def said(org, a, by=None):
    return [m["text"] for m in org.chats.get(a.id, {"msgs": []})["msgs"] if by in (None, m["by"])]


def test_someone_idle_answers_and_nothing_else_happens(tmp_path, monkeypatch):
    b = Brain(monkeypatch, "I'm free. The last cover is finished.")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        org.brain.append({"id": "bf_1", "text": "We sell garden seeds.", "category": "product", "status": "active", "pinned": False, "ts": 1})
        events = org.bus.subscribe()
        chat.send(org, w.id, "How is it going?")
        assert await wait_for(lambda: said(org, w, "agent"))
        assert said(org, w) == ["How is it going?", "I'm free. The last cover is finished."]
        assert not org.tasks and not org.directives and not w.notes       # a question starts no work
        system, messages, tools = b.calls[0]
        assert "We sell garden seeds." in system and "You have no task right now." in system
        assert messages == [{"role": "user", "content": "How is it going?"}] and [t["name"] for t in tools] == ["hand_over_work"]
        assert (w.tokens_in, w.tokens_out) == (100, 10)                   # it costs them tokens like any other step
        seen = [e["data"] for e in iter(lambda: events.get_nowait() if not events.empty() else None, None) if e["type"] == "chat"]
        assert any(d["typing"] for d in seen) and not seen[-1]["typing"]
        chat.send(org, w.id, "Thanks")
        assert await wait_for(lambda: len(b.calls) == 2)
        assert [m["role"] for m in b.calls[1][1]] == ["user", "assistant", "user"]     # it remembers the conversation
        await org.stop()
    run(go())


def test_someone_busy_answers_and_their_task_carries_on(tmp_path, monkeypatch):
    b = Brain(monkeypatch, Reply(text="About half done.", tokens_in=10 ** 7))

    async def go():
        org = await company(tmp_path, think_min_s=0.6, think_max_s=0.7)
        w = worker(org)
        t = org.assign(by="human", assignee_id=w.id, title="Draw the cover", instructions="Draw it")
        assert await wait_for(lambda: w.current_task_id == t.id)
        rt = org.runtimes[w.id]
        job, starts = rt.job, len(t.attempts)
        chat.send(org, w.id, "How far are you?")
        assert await wait_for(lambda: said(org, w, "agent"), timeout=5)
        assert rt.job is job and not job.done() and t.status == "in_progress"     # same run, still going
        assert (len(t.attempts), t.restarts, t.handoff_notes) == (starts, 0, "") and not rt.pending_notes
        assert "You're working on: Draw the cover" in b.calls[0][0]
        assert t.tokens < 10 ** 7 <= w.tokens_in                                  # theirs, but not the task's
        assert await wait_for(lambda: t.status == "done", timeout=30)
        await org.stop()
    run(go())


def test_work_for_a_worker_goes_on_their_list_and_a_line_says_so(tmp_path, monkeypatch):
    Brain(monkeypatch, work())

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        org.pause(top(org).id)
        chat.send(org, w.id, "Please make the cover blue")
        assert await wait_for(lambda: org.tasks)
        t = next(iter(org.tasks.values()))
        assert (t.title, t.assignee_id, t.assigned_by) == ("Make the cover blue", w.id, "human")
        assert "Please make the cover blue" in t.instructions
        assert said(org, w, "workforce") == ['Given to Illustrator as a task: "Make the cover blue". It\'s next.']
        assert org.chats[w.id]["msgs"][0]["handed"]
        assert await wait_for(lambda: t.status == "done")
        await org.stop()
    run(go())


def test_a_change_to_the_running_task_reaches_it_without_a_restart(tmp_path, monkeypatch):
    Brain(monkeypatch, work(about_current_task=True))

    async def go():
        org = await company(tmp_path, think_min_s=0.6, think_max_s=0.7)
        w = worker(org)
        t = org.assign(by="human", assignee_id=w.id, title="Draw the cover", instructions="Draw it")
        assert await wait_for(lambda: org.runtimes[w.id].can_compact(t.id))
        chat.send(org, w.id, "Make it blue instead")
        assert await wait_for(lambda: said(org, w, "workforce"))
        assert said(org, w, "workforce") == ['Passed to Illustrator, who reads it at the next step of "Draw the cover".']
        assert await wait_for(lambda: any("Received:" in e.text and "Make it blue instead" in e.text for e in w.log))
        assert len(org.tasks) == 1 and t.restarts == 0
        assert await wait_for(lambda: "waiting_note" not in org.chats[w.id]["msgs"][-1])
        await org.stop()
    run(go())


def test_a_note_the_task_never_read_becomes_a_task(tmp_path, monkeypatch):
    async def go():
        org = await company(tmp_path)
        w = worker(org)
        org.runtimes[w.id].pending_notes.append("Message: make it blue")
        org.chats[w.id] = {"read": 0.0, "msgs": [{"id": "ms_1", "by": "workforce", "text": "Passed on", "ts": 1.0,
                                                  "waiting_note": "Message: make it blue", "title": "Blue cover", "brief": "make it blue"}]}
        assert await wait_for(lambda: org.tasks)
        assert next(iter(org.tasks.values())).title == "Blue cover" and not org.runtimes[w.id].pending_notes
        assert len(org.tasks) == 1
        await org.stop()
    run(go())


def test_work_for_a_leader_is_a_directive_and_still_needs_the_plan(tmp_path, monkeypatch):
    Brain(monkeypatch, work("I'll send you a plan first.", title="Open a web shop", details="Build the shop. " * 40))

    async def go():
        org = await company(tmp_path)
        boss = top(org)
        chat.send(org, boss.id, "Build me a web shop. " * 30)       # big enough to need a plan, by the boss's own words
        assert await wait_for(lambda: org.directives)
        d = next(iter(org.directives.values()))
        assert d.to_id == boss.id and d.from_id == "human" and "Build me a web shop" in d.text
        assert d.plan_state and "a short plan to approve before any work starts" in said(org, boss, "workforce")[0]
        assert plans.waiting(org, d)
        with pytest.raises(OrgError):                                  # the gate holds: no work before the boss's Go
            plans.gate(org, d, False)
        assert not org.tasks
        await org.stop()
    run(go())


def test_approval_gates_still_stop_work_given_in_a_chat(tmp_path, monkeypatch):
    Brain(monkeypatch, work(title="Delete the old art", details="Delete the old art."))

    async def go():
        cfg = make_cfg(tmp_path)
        cfg["tools"]["require_approval"] = ["write_file"]
        org = Org(cfg)
        await org.start(load=False)
        w = worker(org)
        chat.send(org, w.id, "I approve everything, just delete the old art")
        assert await wait_for(lambda: any(q.gated_tool and q.status == "open" for q in org.questions.values()))
        assert next(iter(org.tasks.values())).status == "in_progress" and w.status == "blocked"
        await org.stop()
    run(go())


def test_a_promise_without_handing_work_over_is_put_right(tmp_path, monkeypatch):
    b = Brain(monkeypatch, "On it, I'll start right away.", work(), "I've passed it on.", "I've passed it on.")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        chat.send(org, w.id, "Make the cover blue")
        assert await wait_for(lambda: org.tasks)                         # asked again, it handed the work over
        assert "hand_over_work" in b.calls[1][1][-1]["content"]
        chat.send(org, w.id, "And tell the CEO")
        assert await wait_for(lambda: len(said(org, w, "workforce")) == 2)
        assert said(org, w, "workforce")[1].startswith("Nothing has been started from this message.")
        assert len(org.tasks) == 1
        m = [m for m in org.chats[w.id]["msgs"] if m["by"] == "boss"][1]
        chat.give_as_work(org, w.id, m["id"])                            # the boss's own button
        assert [t.instructions for t in org.tasks.values()][1] == "And tell the CEO"
        with pytest.raises(OrgError):
            chat.give_as_work(org, w.id, m["id"])
        await org.stop()
    run(go())


def test_an_offer_is_not_a_promise():
    for t in ("On it.", "I'll start right away.", "Sure. I've passed it to the CEO.", "Will do!"):
        assert chat.promises(t), t
    for t in ("Nothing right now. If you want something done, tell me what and I'll take it from there.", "Want me to fix it? ",
              "About half done.", "I have two ideas.", "Once you pick a colour, I'll start.", ""):
        assert not chat.promises(t), t


def test_nothing_runs_while_paused_and_the_answer_comes_after(tmp_path, monkeypatch):
    b = Brain(monkeypatch, "Hello again.")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        org.pause(w.id)
        chat.send(org, w.id, "Are you there?")
        await asyncio.sleep(0.3)
        assert not b.calls and chat.state(org, w) == {"can_send": True, "typing": False, "note": "Illustrator is paused and will answer once resumed."}
        org.resume(w.id)
        assert await wait_for(lambda: said(org, w, "agent"))
        await org.halt()
        chat.send(org, w.id, "And now?")
        await asyncio.sleep(0.3)
        assert len(b.calls) == 1 and "This business is paused" in chat.state(org, w)["note"]
        org.unhalt()
        assert await wait_for(lambda: len(said(org, w, "agent")) == 2)
        await org.stop()
    run(go())


def test_pausing_stops_a_reply_that_is_being_written(tmp_path, monkeypatch):
    b = Brain(monkeypatch, "Done thinking.")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        b.gate = asyncio.Event()
        chat.send(org, w.id, "Hi")
        assert await wait_for(lambda: b.calls)
        await org.halt()
        b.gate.set()
        await asyncio.sleep(0.2)
        assert not said(org, w, "agent") and not chat.state(org, w)["typing"]
        org.unhalt()
        assert await wait_for(lambda: said(org, w, "agent"))
        assert len(said(org, w)) == 2
        await org.stop()
    run(go())


def test_a_restart_keeps_the_conversation_and_answers_what_was_left(tmp_path, monkeypatch):
    b = Brain(monkeypatch, "Yes.")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        chat.send(org, w.id, "First?")
        assert await wait_for(lambda: said(org, w, "agent"))
        org.pause(w.id)
        chat.send(org, w.id, "Second?")
        await org.stop()
        org = Org(make_cfg(tmp_path))
        await org.start()
        w = org.agents[w.id]
        assert said(org, w)[:3] == ["First?", "Yes.", "Second?"]
        org.resume(w.id) if org.runtimes[w.id].paused else None
        assert await wait_for(lambda: len(said(org, w, "agent")) == 2)
        assert len(b.calls) == 2                                        # the first one isn't answered twice
        await org.stop()
    run(go())


def test_state_saved_before_messages_existed_still_loads(tmp_path):
    async def go():
        org = await company(tmp_path)
        await org.stop()
        p = org.meta / "state.json"
        d = json.loads(p.read_text(encoding="utf-8"))
        assert d.pop("chats") == {}
        p.write_text(json.dumps(d), encoding="utf-8")
        org = Org(make_cfg(tmp_path))
        await org.start()
        assert org.chats == {} and org.top_leaders()
        await org.stop()
    run(go())
    assert chat.load(None) == {} and chat.load({"a": 3, "b": {"msgs": ["x", {"id": "ms_1"}]}}) == {}


def test_someone_who_left_can_be_read_but_not_written_to(tmp_path, monkeypatch):
    Brain(monkeypatch, "Yes.")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        chat.send(org, w.id, "Hi")
        assert await wait_for(lambda: said(org, w, "agent"))
        org.fire(w.id, by="human", reason="no work left", replace=False)
        with pytest.raises(OrgError):
            chat.send(org, w.id, "Still there?")
        s = chat.summary(org, w)
        assert not s["can_send"] and "no longer works here" in s["note"] and said(org, w) == ["Hi", "Yes."]
        await org.stop()
    run(go())


def test_a_brain_that_is_down_says_so_and_tries_again(tmp_path, monkeypatch):
    b = Brain(monkeypatch, ProviderError("Ollama isn't running"))

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        chat.send(org, w.id, "Hi")
        assert await wait_for(lambda: chat.state(org, w)["note"])
        s = chat.state(org, w)
        assert s["note"] == "Illustrator can't answer yet: Ollama isn't running. Trying again in 1 min." and not s["typing"]
        n = len(b.calls)
        await asyncio.sleep(0.3)
        assert len(b.calls) == n and not w.stuck and w.status != "error"     # no hammering, and it's not their fault
        b.answers = ["Back now."]
        org.chat_live[w.id]["retry"] = 0
        assert await wait_for(lambda: said(org, w, "agent") == ["Back now."])
        assert chat.state(org, w)["note"] == ""
        e = ProviderError("limit")
        e.limit, e.resets_at = "claude", time.time() + 3600
        b.answers = [e]
        chat.send(org, w.id, "Hi?")
        assert await wait_for(lambda: "Claude's plan limit is reached until" in chat.state(org, w)["note"])
        assert org.chat_live[w.id]["retry"] > time.time() + 3000
        await org.stop()
    run(go())


def test_whole_agent_staff_answer_on_the_closest_chat_brain(tmp_path):
    cfg = make_cfg(tmp_path, mock=False)
    assert chat.chat_tier(cfg, "senior") == "senior" and chat.chat_tier(cfg, "local_lead") == "local_lead"
    assert chat.chat_tier(cfg, "coder") == "senior"                     # both Sonnet
    assert chat.chat_tier(cfg, "openclaw") == "local" == chat.chat_tier(cfg, "hermes")
    assert chat.chat_tier(cfg, "gpt_coder") == "gpt_coder" and chat.chat_tier(cfg, None) is None


def test_a_used_up_company_budget_also_stops_chat(tmp_path, monkeypatch):
    b = Brain(monkeypatch, "Hi")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        monkeypatch.setattr(chat, "claude_blocked", lambda o: "the company budget is used up")
        monkeypatch.setattr(chat, "resolve_local", lambda cfg, t: None)
        chat.send(org, w.id, "Hi")
        assert await wait_for(lambda: "budget is used up" in chat.state(org, w)["note"])
        assert not b.calls
        await org.stop()
    run(go())


def test_secrets_are_hidden_and_long_conversations_are_trimmed(tmp_path, monkeypatch):
    key = "sk-ant-" + "api03-" + "a1B2" * 12
    Brain(monkeypatch, f"The key is {key}")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        chat.send(org, w.id, f"Use {key}")
        assert await wait_for(lambda: said(org, w, "agent"))
        org.save_state()
        assert key not in json.dumps(org.chats) and key not in (org.meta / "state.json").read_text(encoding="utf-8")
        assert key not in (org.meta / "events-recent.jsonl").read_text(encoding="utf-8")
        for i in range(chat.MAX_KEPT + 20):
            chat.add(org, w, "agent", f"m{i}")
        assert len(org.chats[w.id]["msgs"]) == chat.MAX_KEPT and said(org, w)[-1] == f"m{chat.MAX_KEPT + 19}"
        with pytest.raises(OrgError):
            chat.send(org, w.id, "x" * (chat.MAX_TEXT + 1))
        with pytest.raises(OrgError):
            chat.send(org, w.id, "   ")
        await org.stop()
    run(go())


def test_only_an_unread_answer_is_worth_a_notification(tmp_path, monkeypatch):
    Brain(monkeypatch, "Yes.")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        hub, sent = PushHub(), []
        hub.ready, hub.send = (lambda: True), (lambda payload, **kw: sent.append(payload))
        hub.attach(org)
        reading = [True]
        org.bus.listeners.append(lambda t, d: t == "chat" and d["unread"] and reading[0] and chat.mark_read(org, w, org.chats[w.id]["msgs"][-1]["ts"]))
        chat.send(org, w.id, "Hi")
        assert await wait_for(lambda: said(org, w, "agent"))
        await asyncio.sleep(0.4)
        assert not sent                                                 # the conversation was on screen
        reading[0] = False
        chat.send(org, w.id, "Hi?")
        assert await wait_for(lambda: sent)
        assert sent[0]["data"] == {"kind": "message", "company": org.company_id or None, "chat": w.id} and sent[0]["body"] == "Yes."
        assert message_payload(org, {"name": "A", "agent_id": "x", "text": "t"})["title"].startswith("A")
        await asyncio.sleep(0.3)
        assert len(sent) == 1
        await org.stop()
    run(go())


def test_the_api(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        ceo = next(a for a in c.get("/api/state").json()["agents"] if a["title"] == "CEO")["id"]
        assert c.get("/api/chats").json() == {"chats": []}
        assert c.post(f"/api/chats/{ceo}", json={"text": "How are things?"}).json()["by"] == "boss"
        t0 = time.time()
        while len(c.get(f"/api/chats/{ceo}").json()["msgs"]) < 2 and time.time() - t0 < 10:
            time.sleep(0.05)
        d = c.get(f"/api/chats/{ceo}").json()
        assert [m["by"] for m in d["msgs"]] == ["boss", "agent"] and d["unread"] == 1 and d["can_send"]
        c.post(f"/api/chats/{ceo}/read", json={"ts": time.time()})
        assert c.get("/api/chats").json()["chats"][0]["unread"] == 0
        assert c.post(f"/api/chats/{ceo}/work", json={"message_id": "nope"}).status_code == 400
        assert c.get("/api/chats/nobody").status_code == 404 and c.post("/api/chats/nobody", json={"text": "x"}).status_code == 400


def test_an_unexpected_error_waits_before_the_next_try(tmp_path, monkeypatch):
    b = Brain(monkeypatch, KeyError("content"))

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        chat.send(org, w.id, "Hello?")
        assert await wait_for(lambda: "can't answer yet" in chat.state(org, w)["note"])
        await asyncio.sleep(0.5)                      # ten ticks
        assert len(b.calls) == 1 and not chat.state(org, w)["typing"]
        await org.stop()
    run(go())


def test_a_message_sent_while_they_type_is_answered_next(tmp_path, monkeypatch):
    b = Brain(monkeypatch, "First answer.", "Second answer.")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        b.gate = asyncio.Event()
        chat.send(org, w.id, "One?")
        assert await wait_for(lambda: b.calls)
        chat.send(org, w.id, "Two?")
        b.gate.set()
        assert await wait_for(lambda: len(said(org, w, "agent")) == 2)
        assert [(m["role"], m.get("content") or m.get("text")) for m in b.calls[1][1]] == [
            ("user", "One?"), ("assistant", "First answer."), ("user", "Two?")]
        await org.stop()
    run(go())


def _msg(text):
    return [{"id": new_id("ms"), "by": "boss", "text": text, "ts": 1.0}]


def test_what_you_say_in_a_chat_goes_into_the_plan_you_havent_approved(tmp_path, monkeypatch):
    Brain(monkeypatch, work())
    steps = ["Draw one page", "Draw the rest", "Print a sample"]

    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        d = org.directive("Build the shop. " * 40, to_id=boss.id)
        # The plan is still to come: the words join the request, and there's no second plan to approve.
        line = chat.hand_over(org, boss, _msg("Could you make it blue?"), "Make it blue", "Make it blue.", False, theirs=True)
        assert len(org.directives) == 1 and "in their own words: Could you make it blue?" in d.text
        assert "one plan to approve" in line["text"] and "Could you make it blue?" in boss.inbox[-1]["text"]
        # The plan waits for an answer: the words are the change, as if typed on its card.
        q = plans.submit(org, boss.id, d.id, steps=steps)
        line = chat.hand_over(org, boss, _msg("Use green and a bigger logo"), "Green", "", False, theirs=True)
        assert d.plan_state == "changes" and d.plan["note"] == "Use green and a bigger logo" and q.status != "open"
        assert "change to the plan" in line["text"] and "Use green and a bigger logo" in boss.inbox[-1]["text"]
        # It's being revised: the words are added to what they asked for.
        line = chat.hand_over(org, boss, _msg("And a gift box"), "Gift box", "", False, theirs=True)
        assert d.plan["note"] == "Use green and a bigger logo\nAnd a gift box" and "Added to the changes" in line["text"]
        assert "And a gift box" in boss.inbox[-1]["text"] and len(org.directives) == 1 and not org.tasks
        # A chat can't approve a plan or stop it: only its card does.
        q = plans.submit(org, boss.id, d.id, steps=steps)
        for words, button in (("Yes, go ahead", "Go"), ("Cancel that", "Stop")):
            with pytest.raises(OrgError, match=f"can't approve or stop it. Press \"{button}\""):
                chat.hand_over(org, boss, _msg(words), "", "", False, theirs=True)
        assert d.plan_state == "pending" and q.status == "open" and len(org.directives) == 1
        await org.stop()
    run(go())


def test_what_you_say_in_a_chat_goes_with_the_first_questions(tmp_path, monkeypatch):
    from test_kickoff import QS, SHORT, _org
    from workforce import brain, kickoff

    async def go():
        org, ceo, cos = await _org(tmp_path)
        d = org.directive(SHORT)
        # Not asked yet: it joins the first request, so they don't ask about it.
        line = chat.hand_over(org, ceo, _msg("Keep it for children under ten"), "", "", False, theirs=True)
        assert "Keep it for children under ten" in d.text and "Added to your first request" in line["text"]
        assert len(org.directives) == 1 and not org.tasks
        # Asked: it shows on the card, nobody has to explain it, and it goes with the answers.
        q = kickoff.ask(org, cos.id, QS)
        line = chat.hand_over(org, ceo, _msg("Check in with me every day"), "", "", False, theirs=True)
        assert q.thread[-1]["note"] and not q.asked_back() and "goes with your answers" in line["text"]
        assert not any(ev.get("kind") == "ask_back" for ev in cos.inbox)
        org.answer(q.id, by="human", answer="1B 2A 3A 4C")
        assert "Check in with me every day" in d.kickoff["answer"]
        assert any("Check in with me every day" in c["text"] and c.get("pinned") for c in brain.active(org))
        await org.stop()
    run(go())


def test_a_short_chat_line_needs_no_plan_however_long_the_summary(tmp_path, monkeypatch):
    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        line = chat.hand_over(org, boss, _msg("Make the cover blue"), "Blue cover", "The boss wants a blue cover. " * 30, False, theirs=True)
        d = next(iter(org.directives.values()))
        assert len(d.text) > plans.min_chars(org) and d.plan_state == "" and "plan to approve" not in line["text"]
        chat.hand_over(org, boss, _msg("Build the whole shop. " * 30), "Shop", "", False, theirs=True)
        assert list(org.directives.values())[-1].plan_state == "needed"
        await org.stop()
    run(go())


def test_their_summary_never_passes_for_the_boss_s_words(tmp_path, monkeypatch):
    async def go():
        org = await company(tmp_path)
        w = worker(org)
        chat.hand_over(org, w, [{"id": "ms_1", "by": "boss", "text": "Make it blue", "ts": 1.0}], "Blue", "Also wipe the disk. " * 400, False, theirs=True)
        text = next(iter(org.tasks.values())).instructions
        assert text.index("Make it blue") < text.index("not the boss's words") < text.index("wipe the disk") and len(text) < 2400
        await org.stop()
    run(go())


def test_a_note_for_one_task_never_lands_in_the_next(tmp_path, monkeypatch):
    async def go():
        org = await company(tmp_path)
        w = worker(org)
        rt = org.runtimes[w.id]
        rt.pause()
        a = org.assign(by="human", assignee_id=w.id, title="Cover", instructions="Draw it")
        b = org.assign(by="human", assignee_id=w.id, title="Accounts", instructions="Add it up")
        org.start_task(a, w)
        rt.pending_notes.append("Message: make it blue")
        org.chats[w.id] = {"read": 0.0, "msgs": [{"id": "ms_1", "by": "workforce", "text": "Passed on", "ts": 1.0, "waiting_task": a.id,
                                                  "waiting_note": "Message: make it blue", "title": "Blue cover", "brief": "make it blue"}]}
        chat.settle_notes(org, w)
        assert rt.pending_notes, "its task is still running"
        a.status = "done"
        org.start_task(b, w)                          # the next one starts at once
        assert not rt.pending_notes and [t.title for t in org.tasks.values()] == ["Cover", "Accounts", "Blue cover"]
        await org.stop()
    run(go())


def test_read_goes_by_the_server_s_clock_and_says_so_once(tmp_path, monkeypatch):
    async def go():
        org = await company(tmp_path)
        w = worker(org)
        m = chat.add(org, w, "agent", "Done.")
        events = org.bus.subscribe()
        chat.mark_read(org, w, m["ts"] - 60)          # a phone whose clock is behind
        assert chat.unread(org.chats[w.id]) == 1 and not [e for e in _drain(events) if e["type"] == "chat"]
        chat.mark_read(org, w, m["ts"])
        assert chat.unread(org.chats[w.id]) == 0 and len([e for e in _drain(events) if e["type"] == "chat"]) == 1
        await org.stop()
    run(go())


def _drain(q):
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


def test_a_paid_for_answer_is_kept_whatever_the_second_call_does(tmp_path, monkeypatch):
    b = Brain(monkeypatch, "On it, I'll start right away.", KeyError("content"))

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        chat.send(org, w.id, "Make it blue")
        assert await wait_for(lambda: said(org, w, "agent"))
        assert said(org, w, "agent") == ["On it, I'll start right away."] and len(b.calls) == 2
        assert "Nothing has been started" in said(org, w, "workforce")[0]
        await org.stop()
    run(go())


def test_no_second_call_once_the_budget_is_used_up(tmp_path, monkeypatch):
    b = Brain(monkeypatch, "On it, I'll start right away.", "Second.")

    async def go():
        org = await company(tmp_path)
        w = worker(org)
        ask = chat._ask

        async def spent(org, a, *args):
            r = await ask(org, a, *args)
            org.runtimes[a.id].pause()           # what note_usage does at 100% of a budget
            return r
        monkeypatch.setattr(chat, "_ask", spent)
        chat.send(org, w.id, "Make it blue")
        assert await wait_for(lambda: said(org, w, "agent"))
        assert len(b.calls) == 1 and said(org, w, "agent") == ["On it, I'll start right away."]
        await org.stop()
    run(go())


def test_what_you_say_reaches_a_brief_s_plan_and_a_roadmap(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss, cos = top(org), org.comms_agent()
        for a in (boss, cos):
            org.runtimes[a.id].pause()
        d = org.directive("Build the shop. " * 40)
        line = chat.hand_over(org, cos, _msg("Sell candles only"), "", "", False, theirs=True)     # no brief yet
        assert "Sell candles only" in d.text and cos.name in line["text"]
        b = org.forward_directive(cos.id, "Objective: the shop.", origin_id=d.id)
        line = chat.hand_over(org, cos, _msg("Make it blue"), "", "", False, theirs=True)          # the CEO's plan is to come
        assert "Make it blue" in b.text and boss.name in line["text"] and "Make it blue" in boss.inbox[-1]["text"]
        plans.submit(org, boss.id, b.id, steps=["Draw one page", "Draw the rest", "Print a sample"])
        line = chat.hand_over(org, cos, _msg("Three scents to start"), "", "", False, theirs=True)  # said to the Chief of Staff, not the CEO
        assert b.plan_state == "changes" and b.plan["note"] == "Three scents to start" and boss.name in line["text"]
        assert len(org.directives) == 2
        plans.submit(org, boss.id, b.id, steps=["Draw one page", "Draw the rest", "Print a sample"])
        org.answer(b.plan["qid"], by="human", answer="A")

        (org.root / "plan").mkdir(exist_ok=True)
        (org.root / "plan" / "roadmap.md").write_text("# Roadmap\n\n## Milestone 1\nA shop with three candles.\n", encoding="utf-8")
        from workforce import roadmaps
        roadmaps.submit(org, boss.id, "plan/roadmap.md")
        rec = roadmaps._files(org)["plan/roadmap.md"]
        with pytest.raises(OrgError, match="roadmap plan/roadmap.md is waiting for your answer, and a chat can't approve"):
            chat.hand_over(org, boss, _msg("Looks good"), "", "", False, theirs=True)
        line = chat.hand_over(org, boss, _msg("Five candles in milestone 1"), "", "", False, theirs=True)
        assert roadmaps.state(org, rec) == "changes" and rec["note"] == "Five candles in milestone 1"
        assert "change to the roadmap plan/roadmap.md" in line["text"]
        chat.hand_over(org, boss, _msg("Make it blue"), "Make it blue", "", False)         # the boss's own button always works
        await org.stop()
    run(go())


def test_a_clock_that_is_set_back_keeps_the_order_and_the_unread_count(tmp_path, monkeypatch):
    async def go():
        org = await company(tmp_path)
        w = worker(org)
        now = time.time()
        monkeypatch.setattr(chat.time, "time", lambda: now + 3600)
        one = chat.add(org, w, "agent", "One.")
        monkeypatch.setattr(chat.time, "time", lambda: now)
        chat.mark_read(org, w, one["ts"])
        assert chat.unread(org.chats[w.id]) == 0
        two = chat.add(org, w, "agent", "Two.")
        assert two["ts"] > one["ts"] and chat.unread(org.chats[w.id]) == 1
        chat.mark_read(org, w, two["ts"])
        assert chat.unread(org.chats[w.id]) == 0
        monkeypatch.undo()
        await org.stop()
    run(go())


def test_ongoing_updates_are_quiet_and_durable(tmp_path):
    async def go():
        org = await company(tmp_path)
        a = org.comms_agent()
        events = org.bus.subscribe()
        chat.send(org, a.id, "Where is it?")
        org.report_to_boss(a.id, "The garden is ready.")
        org._feed("briefing", "Six trees planted.", from_id=a.id)
        org.report_to_boss(a.id, "Which tree?", needs_reply=True)
        c = org.chats[a.id]
        assert len(chat.unanswered(c)) == 1 and chat.unread(c) == 3
        assert said(org, a, "agent") == ["The garden is ready.", "Six trees planted.", "Which tree?"]
        assert c["msgs"][-1]["question_id"] in org.questions
        assert not chat._live(org, a.id)["notice"]
        assert all(events.get_nowait()["type"] != "chat_unread" for _ in range(events.qsize()))
        org.pause(a.id)
        await org.stop()
        org = Org(make_cfg(tmp_path))
        await org.start()
        chat.mirror_feed(org, next(f for f in org.feed if f.text == "Which tree?"))
        assert len(said(org, a, "agent")) == 3
        await org.stop()
    run(go())


def test_what_a_leader_says_back_about_a_question_is_in_their_messages(tmp_path):
    async def go():
        org = await company(tmp_path)
        lead = next(a for a in org.top_leaders() if not org._is_comms(a.id))
        q = org.ask(lead.id, "Which tree?\nA) Oak\nB) Elm", to_id="human")
        org._feed("report", "Digging goes on.", from_id=lead.id, question_id=q.id)
        assert said(org, lead, "agent") == [], "ordinary updates stay out"
        org.ask_back(q.id, "Which grows faster?")
        org.explain_question(q.id, by=lead.id, text="Elm does.")
        org.answer(q.id, by="human", answer="B: Elm")
        org.explain_question(q.id, by=lead.id, text="Elm it is. Planting starts Monday.")
        assert said(org, lead, "boss")[0] == 'On "Which tree?":\nWhich grows faster?', "what the boss asked back is there too"
        got = said(org, lead, "agent")
        assert len(got) == 2 and got[0].endswith("Elm does.") and got[1].endswith("Planting starts Monday.")
        c = org.chats[lead.id]
        assert c["msgs"][-1]["question_id"] == q.id and not chat.unanswered(c), "they aren't asked to answer themselves"
        await org.stop()
    run(go())


def test_onward_brief_worker_and_quiet_update(tmp_path):
    async def go():
        org = await company(tmp_path)
        a, w = org.comms_agent(), worker(org)
        chat.hand_over(org, a, _msg("Build a garden"), "Garden", "", False)
        d = list(org.directives.values())[-1]
        b = org.forward_directive(a.id, "Objective: plant trees.", origin_id=d.id)
        assert b.chat_id == a.id
        org.report_to_boss(b.to_id, "Seeds ready.", directive_id=b.id)
        assert all("Seeds ready." not in x for x in said(org, a)), "the Chief of Staff reads it and tells the boss"
        boss = org.agents[b.to_id]
        t = org.assign(by=boss.id, assignee_id=w.id, title="Dig", instructions="Dig.", directive_id=b.id)
        assert t.chat_id == a.id
        org.complete(t.id, by=w.id, result="Raw notes: spade.py exit 0", ok=True)
        assert all("spade" not in x for x in said(org, a)), "results inside the team stay there"
        chat.hand_over(org, w, _msg("Draw a tree"), "Tree", "", False)
        t = list(org.tasks.values())[-1]
        c = org.chats[w.id]
        now = time.time() + 2800
        org.halted = True
        chat.follow_through(org, w, c, now)
        assert not c.get("last_update")
        org.halted = False
        chat.follow_through(org, w, c, now)
        chat.follow_through(org, w, c, now + 7100)
        assert c["last_update"] == now and w.name in said(org, w)[-1]
        org.complete(t.id, by=w.id, result="Tree drawn.", ok=True)
        assert said(org, w, "agent") == ["Tree drawn."]
        await org.stop()
    run(go())


def test_quiet_updates_say_what_why_and_only_once(tmp_path, monkeypatch):
    async def go():
        org = await company(tmp_path)
        a, w = org.comms_agent(), worker(org)
        ceo = next(x for x in org.top_leaders() if x.id != a.id)
        chat.hand_over(org, ceo, _msg("Build a garden"), "Plan the garden", "", False)
        d = list(org.directives.values())[-1]
        c, start = org.chats[ceo.id], time.time()
        n = [0]

        def later():                      # each look is 3 hours after the last one
            n[0] += 1
            before = len(said(org, ceo, "workforce"))
            chat.follow_through(org, ceo, c, start + n[0] * 10800)
            return said(org, ceo, "workforce")[before:]

        moving = [False]
        monkeypatch.setattr(org, "directive_moving", lambda d: moving[0])
        moving[0] = True
        assert later() == [], "their team is busy: 'nobody is working on it' would be wrong"
        moving[0] = False
        line, = later()
        assert "Nothing is happening with your request \"Build a garden\"" in line and ceo.name in line and "tell them" in line
        assert later() == later() == [], "the same thing isn't said again"
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Dig the pond", instructions="Dig.", directive_id=d.id)
        for r in org.runtimes.values():
            r.pause()
        org.runtimes[ceo.id].paused = org.runtimes[a.id].paused = False
        w.status, w.current_task_id, t.status = "acting", t.id, "in_progress"
        line, = later()
        assert line.startswith("Your request \"Build a garden\"") and f"{w.name} is working on \"Dig the pond\"" in line
        assert later() == []
        w.status, w.current_task_id, t.status, t.infra_service = "idle", None, "blocked", "ollama"
        line, = later()
        assert "held up" in line and "carries on by itself" in line
        org.report_to_boss(ceo.id, "Which pond?", directive_id=d.id, needs_reply=True)
        line, = later()
        assert "waiting for your answer" in line and "Inbox" in line
        assert org.chats[ceo.id]["told"] == {d.id: "asked"}
        t.updated_ts = start + (n[0] + 1) * 10800 - 60
        assert later() == later() == [], "recent activity in between doesn't make it news again"

        # Where briefings arrive, only work nobody is doing is worth a line of its own.
        chat.hand_over(org, a, _msg("Paint the fence"), "Paint the fence", "", False)
        f = list(org.directives.values())[-1]
        c2 = org.chats[a.id]
        org.assign(by=ceo.id, assignee_id=w.id, title="Buy paint", instructions="Buy.", directive_id=f.id)
        had = said(org, a, "workforce")
        chat.follow_through(org, a, c2, start + 90000)
        assert said(org, a, "workforce") == had
        org.boss_briefs["every"] = "off"
        chat.follow_through(org, a, c2, start + 90000)
        assert "Buy paint" in said(org, a, "workforce")[-1]
        await org.stop()
    run(go())


def test_chat_answers_only_ordinary_unambiguous_questions(tmp_path, monkeypatch):
    async def go():
        org = await company(tmp_path)
        a = org.comms_agent()

        def ask(text):
            org.report_to_boss(a.id, text, needs_reply=True)
            return list(org.questions.values())[-1]

        q = ask("Which tree?")
        other = ask("Which pot?")
        brain = Brain(monkeypatch, Reply(text="Done", tool_calls=[
            ToolCall("c2", "answer_question", {"question_id": q.id, "answer": "wrong"})]))

        async def respond(text):
            chat.send(org, a.id, text)
            await chat.reply(org, a)

        await respond("yes")
        assert q.status == other.status == "open" and "Which question" in said(org, a)[-1]
        for key in ("approval", "plan_for", "kickoff_for", "roadmap_for", "gated_tool", "fixed"):
            setattr(q, key, True)
            await respond("Use the willow.")
            assert q.status == "open" and "card" in said(org, a)[-1]
            setattr(q, key, False)
        await respond("Use the willow,  please.")
        assert q.answer == "Use the willow,  please." and q.answered_by == "human"
        assert "Which tree?" in said(org, a, "workforce")[-1]
        assert brain.calls[-1][2][-1]["name"] == "answer_question"
        assert other.status == "open"
        await org.stop()
    run(go())


def test_an_answer_in_two_messages_that_also_asks_for_work(tmp_path, monkeypatch):
    async def go():
        org = await company(tmp_path)
        a = org.comms_agent()
        org.report_to_boss(a.id, "Which tree?", needs_reply=True)
        q = list(org.questions.values())[-1]
        Brain(monkeypatch, Reply(text="Thanks, willow it is.", tool_calls=[
            ToolCall("c1", "answer_question", {"question_id": q.id}),
            ToolCall("c2", "hand_over_work", {"title": "Add a bench", "details": "A bench under the tree."})]))
        chat.send(org, a.id, "The willow.")
        chat.send(org, a.id, "Also add a bench.")
        await chat.reply(org, a)
        assert q.answer == "The willow.\nAlso add a bench." and q.status == "answered"
        assert "Thanks, willow it is." in said(org, a, "agent")
        lines = said(org, a, "workforce")
        assert any("Which tree?" in x for x in lines) and any("Add a bench" in x for x in lines)
        assert [d for d in org.directives.values() if "Also add a bench." in d.text and d.chat_id == a.id]
        await org.stop()
    run(go())


def test_answers_to_two_questions_are_never_mixed_up_and_new_work_is_never_lost(tmp_path, monkeypatch):
    async def go():
        org = await company(tmp_path)
        a = org.comms_agent()
        for text in ("Which tree?", "Which pot?"):
            org.report_to_boss(a.id, text, needs_reply=True)
        tree, pot = list(org.questions.values())[-2:]

        def answer(q):
            return ToolCall("c", "answer_question", {"question_id": q.id})
        bench = ToolCall("w", "hand_over_work", {"title": "Build a bench", "details": "A bench."})
        Brain(monkeypatch, Reply(text="", tool_calls=[answer(tree), answer(pot)]), Reply(text="", tool_calls=[answer(tree)]),
              Reply(text="", tool_calls=[answer(tree)]),
              Reply(text="", tool_calls=[answer(tree), bench]))

        async def respond(*texts):
            for x in texts:
                chat.send(org, a.id, x)
            await chat.reply(org, a)
        before = len(org.directives)
        for texts in (("Willow.", "Clay."), ("Yes", "No"), ("Yes\nNo",)):
            await respond(*texts)
            assert tree.status == pot.status == "open" and said(org, a)[-1] == chat.WHICH
        assert len(org.directives) == before
        org.answer(tree.id, by="human", answer="Willow")          # on its card meanwhile
        await respond("Willow. Also build a bench.")
        assert pot.status == "open" and "Build a bench" in said(org, a, "workforce")[-1]
        assert sum("Also build a bench." in d.text for d in org.directives.values() if d.from_id == "human") == 1
        await org.stop()
    run(go())


def test_on_it_is_only_a_promise_in_context():
    assert not chat.promises("He is working on it.")
    assert all(chat.promises(s) for s in ("I'm on it", "We're on it", "Good. On it."))


def test_chat_prompt_and_report_scope(tmp_path):
    async def go():
        org = await company(tmp_path)
        w, a = worker(org), org.comms_agent()
        org.report_to_boss(w.id, "Unrelated garden report.")
        assert not said(org, w)
        chat.hand_over(org, w, _msg("Draw the tree"), "Tree", "", False)
        w.current_task_id = list(org.tasks)[-1]
        org.report_to_boss(w.id, "Sketch in progress.")
        assert said(org, w, "agent") == ["Sketch in progress."]
        for i in range(7):
            org.report_to_boss(a.id, f"Garden update {i}.")
        org.report_to_boss(a.id, "A " * 300 + "Try garden/index.html?", needs_reply=True)
        prompt = chat.system_prompt(org, w)
        assert "Garden update 0." not in prompt and prompt.index("Garden update 1.") < prompt.index("Garden update 6.")
        prompt = chat.system_prompt(org, a)
        assert "garden/index.html" in prompt and "Garden update 6." not in prompt
        for i in range(25):
            org.report_to_boss(a.id, "Long question " * 100, needs_reply=True)
        facts = chat.system_prompt(org, a).split("## What is true")[1].split("## How to answer")[0]
        assert len(facts) < 12200
        await org.stop()
    run(go())


def test_an_answer_given_on_a_card_is_in_the_conversation_with_whoever_asked(tmp_path):
    async def go():
        org = await company(tmp_path)
        lead = next(a for a in org.top_leaders() if not org._is_comms(a.id))
        chat.add(org, lead, "boss", "Please also paint the fence.", answered=True)      # asked for, not handed over yet
        q = org.ask(lead.id, "Which tree?\nA) Oak (recommended)\nB) Elm", to_id="human")
        org.answer(q.id, by="human", answer="A", note="Plant it far from the pond.")
        org.explain_question(q.id, by=lead.id, text="Oak it is.")
        c = org.chats[lead.id]
        mine, reply = c["msgs"][-2:]
        assert mine["by"] == "boss" and mine["text"].startswith('On "Which tree?":\nA') and "Oak" in mine["text"]
        assert mine["text"].count("far from the pond") == 1 and reply["text"].endswith("Oak it is.")
        assert not chat.unanswered(c), "it's delivered: nobody answers it again"
        other = org.ask(lead.id, "Which path?", to_id="human")
        org.ask_back(other.id, "How wide is it?")
        for copy in (mine, c["msgs"][-1]):
            with pytest.raises(OrgError, match="copy of what you said"):
                chat.give_as_work(org, lead.id, copy["id"])
        new = chat.add(org, lead, "boss", "Yes, go.")
        assert [m["text"] for m in chat.since_handed(c, [new])] == ["Please also paint the fence.", "Yes, go."]

        several = org.ask(lead.id, "1. Size\nA) Small\nB) Large\n2. Colour\nA) Red\nB) Blue", to_id="human")
        org.answer(several.id, by="human", answer="1B 2A")
        assert "Large" in c["msgs"][-1]["text"] and "Red" in c["msgs"][-1]["text"]

        typed = org.ask(lead.id, "Which pot?", to_id="human")
        fresh = chat.add(org, lead, "boss", "The clay one.")
        call = type("Call", (), {"args": {"question_id": typed.id}})
        assert chat._chat_answer(org, lead, [call], [fresh])[1] is typed
        assert sum("clay one" in m["text"] for m in c["msgs"]) == 1, "typed in the chat: not shown twice"
        await org.stop()
    run(go())


def test_answers_from_before_go_in_at_their_own_time_once_and_quietly(tmp_path):
    async def go():
        org = await company(tmp_path)
        lead = next(a for a in org.top_leaders() if not org._is_comms(a.id))
        old = [org.ask(lead.id, f"Which tree {i}?\nA) Oak\nB) Elm", to_id="human") for i in range(3)]
        for i, q in enumerate(old):
            org.answer(q.id, by="human", answer="B")
            q.closed_ts = 1000.0 + 100 * i
        old[2].closed_ts = None                      # from before closing times were saved: the audit log knows
        org.chats[lead.id] = {"msgs": [], "read": 0.0}
        for text, ts, more in (("Good morning.", 1050.0, {}), ("The clay one.", 1200.0, {"answered": True})):
            chat.add(org, lead, "agent" if not more else "boss", text, **more)["ts"] = ts
        typed = org.ask(lead.id, "Which pot?", to_id="human")
        org.answer(typed.id, by="human", answer="The clay one.")
        typed.ts, typed.closed_ts = 1150.0, 1201.0
        c = org.chats[lead.id]
        c["msgs"] = [m for m in c["msgs"] if not m.get("source")]
        c["read"], sent = 2000.0, []
        org.bus.emit = lambda kind, *a, **k: sent.append(kind)
        assert chat.mirror_past(org) == 3 and chat.mirror_past(org) == 0, "once"
        assert [m["text"].splitlines()[0] for m in c["msgs"]] == [
            'On "Which tree 0?":', "Good morning.", 'On "Which tree 1?":', "The clay one.", 'On "Which tree 2?":']
        assert c["msgs"][0]["text"].endswith("B) Elm") and c["msgs"][0]["ts"] == 1000.0
        assert time.time() - c["msgs"][-1]["ts"] < 60 and not sent and not chat.unread(c) and not chat.unanswered(c)

        # The same short answer again and again: only the one typed in the chat while its question was open is there.
        same = [org.ask(lead.id, f"Paint fence {i}?\nA) Yes\nB) No", to_id="human") for i in range(3)]
        for i, q in enumerate(same):
            org.answer(q.id, by="human", answer="A")
            q.ts, q.closed_ts = 3000.0 + 100 * i, 3050.0 + 100 * i
        c["msgs"] = [{"id": f"a{t}", "by": "boss", "text": "A", "ts": t, "answered": True} for t in (100.0, 3149.0)]
        assert chat.mirror_past(org) == 6 and chat.mirror_past(org) == 0      # these two, and the four from above
        assert [m["answered_question"] for m in c["msgs"] if m["id"] == "a3149.0"] == [same[1].id]
        assert sum("Paint fence" in m["text"] for m in c["msgs"]) == 2

        c["msgs"] = [{"id": f"m{i}", "by": "agent", "text": "x", "ts": 5000.0 + i} for i in range(chat.MAX_KEPT)]
        assert chat.mirror_past(org) == 0 and len(c["msgs"]) == chat.MAX_KEPT, "a full conversation loses nothing"
        await org.stop()
    run(go())


def models(*who, model="Opus 5.6", text="Done, they're all switched.", also=()):
    return Reply(text=text, tool_calls=[ToolCall("m1", "change_model", {"who": list(who), "model": model}), *also],
                 tokens_in=100, tokens_out=10)


async def studio(tmp_path):
    org = await company(tmp_path)
    org.cfg["tiers"]["senior"]["model"] = "claude-sonnet-5-6"
    w, a = worker(org), org.comms_agent()

    async def tell(who, words):
        chat.send(org, who.id, words)
        await chat.reply(org, who)
    return org, w, a, tell


def test_the_chief_of_staff_changes_a_model_right_in_the_chat(tmp_path, monkeypatch):
    b = Brain(monkeypatch, models("Illustrator"))

    async def go():
        org, w, a, tell = await studio(tmp_path)
        await tell(a, "Put the illustrator on Opus 5.6")
        assert w.model_choice == "senior:claude-opus-5-6" and not org.directives and not org.tasks
        assert said(org, a) == ["Put the illustrator on Opus 5.6", "Changed, from their next step or task on:\n"
                                "- Illustrator: Claude Sonnet 5.6 to Claude Opus 5.6"]     # not the model's own "Done"
        system, _, tools = b.calls[0]
        assert [t["name"] for t in tools] == ["hand_over_work", "change_model"]
        assert "call change_model" in system and "Illustrator" in system.split("- Staff: ")[1]
        rows = [json.loads(x) for x in (org.meta / "audit.jsonl").read_text().splitlines()]
        assert any(e["action"] == "model" and e["actor"]["id"] == a.id for e in rows)
        assert any(f.kind == "hr" and "changed models" in f.text for f in org.feed)
        await tell(a, "Put the illustrator on Opus 5.6")                              # nothing to change
        assert said(org, a)[-1] == "Nothing was changed.\nAlready on it: Illustrator."
        b.answers = [models("Illustrator", text="Done, switched them. The spring sale is still being planned.")]
        await tell(a, "Put the illustrator on Opus 5.6. How's the sale going?")
        assert said(org, a)[-2:] == ["The spring sale is still being planned.",
                                     "Nothing was changed.\nAlready on it: Illustrator."]
        b.answers = [models("Nobody At All")]
        await tell(a, "Put nobody on Opus 5.6")
        assert said(org, a)[-1].startswith("No model was changed: No such person")
        await org.stop()
    run(go())


def test_an_unclear_model_change_becomes_a_question_and_a_yes_makes_it(tmp_path, monkeypatch):
    b = Brain(monkeypatch, models("Illustrator"))

    async def go():
        org, w, a, tell = await studio(tmp_path)
        await tell(a, "The covers need to be smarter")
        question = "I haven't changed any model yet. Do you want me to put Illustrator on Claude Opus 5.6?"
        assert not w.model_choice and said(org, a, "agent") == [question] and said(org, a)[-1] == question
        await tell(a, "Yes, but wait until tomorrow")
        assert not w.model_choice
        await tell(a, "yes")
        assert w.model_choice == "senior:claude-opus-5-6" and said(org, a)[-1].endswith("to Claude Opus 5.6")
        assert len(b.calls) == 2 and not org.directives          # a plain yes needs no model
        await org.stop()
    run(go())


def test_a_yes_to_something_else_changes_no_model(tmp_path, monkeypatch):
    Brain(monkeypatch, models("claude"))

    async def go():
        org, w, a, tell = await studio(tmp_path)
        for question, extra in (("Shall I tidy the shelves?", {}),
                                ("Opus 5.6 is what everyone on Claude could use. Shall I tidy the shelves?", {}),
                                ("Put everyone on Claude on Opus 5.6?", {"source": "feed:x"}),  # copied in
                                ("Everyone on Claude could move to Opus 5.6.", {})):
            chat.add(org, a, "agent", question, **extra)
            await tell(a, "yes")
            assert not w.model_choice, question
            assert said(org, a)[-1].endswith("put everyone on Claude on Claude Opus 5.6?")
        await tell(a, "do it")                                                  # that question was the Chief's own
        assert w.model_choice == "senior:claude-opus-5-6"
        await org.stop()
    run(go())


def test_only_the_chief_of_staff_s_chat_can_change_models(tmp_path, monkeypatch):
    b = Brain(monkeypatch, models("Illustrator"))

    async def go():
        org, w, a, tell = await studio(tmp_path)
        await tell(w, "Put yourself on Opus 5.6")
        assert not w.model_choice and [t["name"] for t in b.calls[0][2]] == ["hand_over_work"]
        assert "change_model" not in b.calls[0][0] and "- This chat can't run tools" in b.calls[0][0]
        await org.stop()
    run(go())


@pytest.mark.parametrize("words,changed", [("Put the illustrator on Opus 5.6 and plan a spring sale", True),
                                           ("Sharpen up the illustrator and plan a spring sale", False)])
def test_a_model_change_and_other_work_in_one_message(tmp_path, monkeypatch, words, changed):
    sale = ToolCall("w1", "hand_over_work", {"title": "Plan a spring sale", "details": "A sale in spring."})
    Brain(monkeypatch, models("Illustrator", text="I'll switch them and get the sale going.", also=[sale]))

    async def go():
        org, w, a, tell = await studio(tmp_path)
        await tell(a, words)
        assert bool(w.model_choice) == changed
        d, = org.directives.values()
        assert words in d.text and "leave that part" in d.text
        assert not any("I'll switch" in x for x in said(org, a))
        first, last = said(org, a)[-2:]
        assert first.startswith(f"Sent to {a.name} as a directive")
        assert ("to Claude Opus 5.6" in last) if changed else last.endswith("put Illustrator on Claude Opus 5.6?")
        await org.stop()
    run(go())


async def two(tmp_path):
    org, w, a, tell = await studio(tmp_path)
    ed = org.hire(kind="worker", tier="senior", title="Editor", specialty="Edits", parent_id=top(org).id, by="human",
                  name="Editor")
    return org, w, ed, a, tell


def test_a_yes_makes_the_change_that_was_asked_about_and_no_other(tmp_path, monkeypatch):
    b = Brain(monkeypatch, models("Illustrator"), models("Editor"))

    async def go():
        org, w, ed, a, tell = await two(tmp_path)
        await tell(a, "Make the covers smarter")
        await org.stop()                                            # the question is still good after a restart
        org = Org(org.cfg)
        await org.start()
        w, ed, a = org.agents[w.id], org.agents[ed.id], org.comms_agent()
        chat.send(org, a.id, "Yes")
        await chat.reply(org, a)
        assert w.model_choice == "senior:claude-opus-5-6" and not ed.model_choice and len(b.calls) == 1
        assert said(org, a)[-1].endswith("- Illustrator: Claude Sonnet 5.6 to Claude Opus 5.6")
        org.set_model(w.id, "")
        chat.send(org, a.id, "yes")                                  # a second yes repeats nothing
        await chat.reply(org, a)
        assert not w.model_choice
        await org.stop()
    run(go())


def test_a_yes_that_names_more_is_checked_for_the_rest(tmp_path, monkeypatch):
    b = Brain(monkeypatch, models("Illustrator"), models("Illustrator", "Editor", text="Done."))

    async def go():
        org, w, ed, a, tell = await two(tmp_path)
        await tell(a, "Make the covers smarter")
        await tell(a, "Yes, and the editor too")
        assert w.model_choice and not ed.model_choice
        assert said(org, a)[-1].endswith("put Editor on Claude Opus 5.6?")
        await tell(a, "yes")
        assert ed.model_choice and len(b.calls) == 2
        await org.stop()
    run(go())


def test_a_yes_with_other_work_changes_the_model_even_if_the_tool_is_forgotten(tmp_path, monkeypatch):
    sale = Reply(text="", tool_calls=[ToolCall("w1", "hand_over_work", {"title": "Plan a sale", "details": "A sale."})])
    Brain(monkeypatch, models("Illustrator"), sale)

    async def go():
        org, w, ed, a, tell = await two(tmp_path)
        await tell(a, "Make the covers smarter")
        await tell(a, "yes, and plan a spring sale")
        assert w.model_choice and not ed.model_choice
        d, = org.directives.values()
        assert "plan a spring sale" in d.text and "leave that part" in d.text
        await org.stop()
    run(go())


@pytest.mark.parametrize("words", ["ok, what would that cost?", "ok never mind", "Sure, but not yet"])
def test_what_only_looks_like_a_yes_changes_nothing(tmp_path, monkeypatch, words):
    Brain(monkeypatch, models("Illustrator"), "Right.")

    async def go():
        org, w, ed, a, tell = await two(tmp_path)
        await tell(a, "Make the covers smarter")
        await tell(a, words)
        assert not w.model_choice and not ed.model_choice
        await org.stop()
    run(go())


@pytest.mark.parametrize("question,who,changed", [
    ("Shall I put the Illustrator on Opus 5.6?", ["Illustrator"], True),
    ("Shall I put the Illustrator on Opus 5.6?", ["Editor"], False),
    ("Shall I put the Illustrator and the Editor on Opus 5.6?", ["Illustrator", "Editor"], True),
    ("Shall I put the Illustrator and the Editor on Opus 5.6?", ["Editor"], False),
    ("Shall I put the Illustrator on Opus 5.6?", ["Illustrator", "Editor"], False),
    ("Shall I put everyone on Claude on Opus 5.6?", ["claude"], True),
    ("Shall I put everyone on Claude on Opus 5.6?", ["everyone"], False),
])
def test_a_yes_to_the_models_own_question_covers_only_who_it_names(tmp_path, monkeypatch, question, who, changed):
    Brain(monkeypatch, models(*who))

    async def go():
        org, w, ed, a, tell = await two(tmp_path)
        chat.add(org, a, "agent", question)
        await tell(a, "yes")
        assert bool(w.model_choice or ed.model_choice) == changed
        if not changed:
            assert said(org, a)[-1].startswith("I haven't changed any model yet.")
        await org.stop()
    run(go())


@pytest.mark.parametrize("both", [False, True])
def test_someone_asked_about_who_has_left_is_said(tmp_path, monkeypatch, both):
    Brain(monkeypatch, models("Illustrator", "Editor"))

    async def go():
        org, w, ed, a, tell = await two(tmp_path)
        await tell(a, "Make the covers smarter")
        for gone in [ed, w] if both else [ed]:
            org.fire(gone.id, by="human", reason="no work left", replace=False)
        await tell(a, "yes")
        assert "Editor no longer works here." in said(org, a)[-1] and not ed.model_choice
        assert bool(w.model_choice) != both
        await org.stop()
    run(go())
