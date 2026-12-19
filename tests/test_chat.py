"""Messages: the boss and one member of staff, back and forth (chat.py)."""
import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run, wait_for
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
        chat.send(org, boss.id, "Build me a web shop")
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
        assert key not in (org.meta / "events.jsonl").read_text(encoding="utf-8")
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
        org.bus.listeners.append(lambda t, d: t == "chat" and d["unread"] and reading[0] and chat.mark_read(org, w, time.time()))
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


def test_chat_is_no_way_around_a_plan_or_the_first_questions(tmp_path, monkeypatch):
    Brain(monkeypatch, work())
    steps = ["Draw one page", "Draw the rest", "Print a sample"]

    async def go():
        org = await company(tmp_path)
        boss = top(org)
        org.runtimes[boss.id].pause()
        msg = {"id": "ms_1", "by": "boss", "text": "Could you make it blue?", "ts": 1.0}
        d = org.directive("Build the shop. " * 40, to_id=boss.id)
        chat.hand_over(org, boss, [msg], "Make it blue", "Make it blue.", False, theirs=True)
        extra = list(org.directives.values())[-1]
        assert extra.id != d.id and extra.plan_state == "needed", "the plan is still to come: this needs one too"
        plans.submit(org, boss.id, d.id, steps=steps)
        with pytest.raises(OrgError, match="waiting for your answer"):
            chat.hand_over(org, boss, [msg], "Make it blue", "", False, theirs=True)
        n = len(org.directives)
        d.status = "closed"
        org.kickoff_next = True
        first = org.directive("Make games.", to_id=boss.id)
        assert first.kickoff
        with pytest.raises(OrgError, match="a few questions"):
            chat.hand_over(org, boss, [msg], "Make it blue", "", False, theirs=True)
        assert len(org.directives) == n + 1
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


def test_chat_is_no_way_around_a_brief_s_plan_or_a_roadmap(tmp_path):
    async def go():
        org = await company(tmp_path)
        boss, cos = top(org), org.comms_agent()
        for a in (boss, cos):
            org.runtimes[a.id].pause()
        msg = [{"id": "ms_1", "by": "boss", "text": "Make it blue", "ts": 1.0}]
        d = org.directive("Build the shop. " * 40)
        b = org.forward_directive(cos.id, "Objective: the shop.", origin_id=d.id)
        chat._held(org, cos)
        plans.submit(org, boss.id, b.id, steps=["Draw one page", "Draw the rest", "Print a sample"])
        with pytest.raises(OrgError, match="plan is waiting for your answer"):      # said to the Chief of Staff, not the CEO
            chat.hand_over(org, cos, msg, "Make it blue", "", False, theirs=True)
        org.answer(b.plan["qid"], by="human", answer="A")

        (org.root / "plan").mkdir(exist_ok=True)
        (org.root / "plan" / "roadmap.md").write_text("# Roadmap\n\n## Milestone 1\nA shop with three candles.\n", encoding="utf-8")
        from workforce import roadmaps
        roadmaps.submit(org, boss.id, "plan/roadmap.md")
        with pytest.raises(OrgError, match="roadmap plan/roadmap.md is waiting"):
            chat.hand_over(org, boss, msg, "Make it blue", "", False, theirs=True)
        chat.hand_over(org, boss, msg, "Make it blue", "", False)         # the boss's own button always works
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
