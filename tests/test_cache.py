"""Claude reads what it has seen before at a twentieth of the price, so what is sent again and again must not change."""
import asyncio
import json

import pytest

from conftest import make_cfg, run
from workforce import prompts
from workforce.org import Org
from workforce.providers import ProviderError, claude_login
from workforce.providers.anthropic import to_anthropic


def test_the_same_words_come_first_every_time(tmp_path, monkeypatch):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False, halted=True)
        try:
            chief, ceo = org.comms_agent(), next(a for a in org.top_leaders() if a.role_tag != "comms")
            w = org.hire(kind="worker", tier="senior", title="Writer", specialty="Copy", parent_id=ceo.id, by="human")
            org.record_lesson("human", "kites", "Kites need tails.", triggers=["kite"])
            org.record_lesson("human", "boats", "Boats need sails.", triggers=["boat"])
            org.directive("Open a toy shop", to_id=ceo.id)
            org.report_to_boss(ceo.id, "Which toys?", needs_reply=True)
            q = list(org.questions.values())[-1]
            org.answer(q.id, by="human", answer="Wooden ones.")
            systems, starts = set(), {ceo.id: set(), chief.id: set()}
            for n, word in enumerate(("kite", "boat")):
                now = 1_800_000_000 + n * 7200
                monkeypatch.setattr("time.time", lambda now=now: now)
                ev = [{"kind": "task_done", "text": f"The {word} is painted"}]
                for a, brief, system in ((ceo, prompts.briefing, prompts.leader_system),
                                         (chief, prompts.comms_briefing, prompts.comms_system)):
                    text = brief(org, a, ev)
                    starts[a.id].add(text[:text.index(prompts.NOW)])
                    systems.add((a.id, system(org, a)))
                    assert ("Kites need" in text, "Boats need" in text) == (word == "kite", word == "boat")
                org.assign(by=ceo.id, assignee_id=w.id, title=f"Write about a {word}", instructions="One page.")
                w.current_task_id = list(org.tasks)[-1]
                assert f"{word.title()}s need" in prompts.worker_lessons(org, w)
                systems.add((w.id, prompts.worker_system(org, w)))
            assert len(systems) == 3 and all(len(x) == 1 for x in starts.values())
            assert "Open a toy shop" in str(starts[ceo.id]) and "Wooden ones." in str(starts[chief.id])
        finally:
            await org.stop()
    run(go())


def test_the_steady_part_is_marked_and_given_up_when_refused(monkeypatch):
    text = "What stays." + prompts.NOW + "What changes."
    m = [{"role": "user", "content": text, "steady": text.index(prompts.NOW)}]
    assert claude_login.to_blocks(m) == [{"type": "text", "text": "[Message]\n" + text}], "GPT gets it whole"
    a, b = claude_login.to_blocks(m, mark=True)
    assert a["text"] == "[Message]\nWhat stays." and a["cache_control"]["type"] == "ephemeral" and "cache_control" not in b
    assert (a["text"] + b["text"]).endswith(text)
    a, b = to_anthropic(m)[0]["content"]
    assert a["text"] + b["text"] == text and "cache_control" in a and "cache_control" not in b
    assert len(claude_login.to_blocks([{"role": "user", "content": text, "steady": 0}], mark=True)) == 1

    monkeypatch.setattr(claude_login, "_steady_ok", True)
    monkeypatch.setattr(claude_login, "claude_path", lambda cfg: "claude")
    p, sent = claude_login.ClaudeLoginProvider({"model": "claude-haiku-5-5"}, {}), []

    async def fake(cmd, stdin, cwd):
        sent.append(marked := "cache_control" in stdin)
        await asyncio.sleep(0.01)
        bad = {"type": "result", "is_error": True, "result": "400 a ttl='1h' cache_control block must not come after a ttl='5m' one"}
        ok = {"type": "result", "subtype": "success", "result": "Hi", "usage": {"input_tokens": 5, "cache_read_input_tokens": 90}}
        return json.dumps(bad if marked else ok), "", 0
    monkeypatch.setattr(p, "_run", fake)
    r = asyncio.run(p.chat("s", m, []))
    assert r.text == "Hi" and (r.tokens_in, r.cached_input_tokens) == (95, 90) and sent == [True, False]
    asyncio.run(p.chat("s", m, []))
    assert sent == [True, False, False], "not tried again"

    async def two():                   # both were sent marked before either was refused
        return await asyncio.gather(p.chat("s", m, []), p.chat("s", m, []))
    monkeypatch.setattr(claude_login, "_steady_ok", True)
    sent.clear()
    assert [r.text for r in asyncio.run(two())] == ["Hi", "Hi"] and sent == [True, True, False, False]

    async def broken(cmd, stdin, cwd):
        return json.dumps({"type": "result", "is_error": True, "result": "Overloaded"}), "", 0
    monkeypatch.setattr(claude_login, "_steady_ok", True)
    monkeypatch.setattr(p, "_run", broken)
    with pytest.raises(ProviderError, match="Overloaded"):
        asyncio.run(p.chat("s", m, []))


def test_a_notebook_a_little_over_the_limit_is_saved(tmp_path):
    from types import SimpleNamespace
    from workforce.tools.base import ToolError
    from workforce.tools.leadership import LEADER_TOOLS

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False, halted=True)
        try:
            ceo = org.top_leaders()[0]
            tool = next(t for t in LEADER_TOOLS if t.name == "update_notebook")
            rt = SimpleNamespace(org=org, agent=ceo, cfg=org.cfg)
            cap = org.cfg["limits"]["notebook_max_chars"]
            assert await tool.handler(rt, {"content": "a" * cap}) == "Notebook saved."
            assert "shorten it the next time" in await tool.handler(rt, {"content": "b" * (cap + 300)})
            assert ceo.notebook[0] == "b"
            with pytest.raises(ToolError, match="the limit is"):
                await tool.handler(rt, {"content": "c" * (cap * 2)})
            assert ceo.notebook[0] == "b"
        finally:
            await org.stop()
    run(go())


def test_daily_usage_survives_restart(tmp_path):
    cfg = make_cfg(tmp_path)
    org = Org(cfg)
    org.add_claude_usage(100, 10, paid=True, cost=0.12, cached=80)
    org.add_claude_usage(900, 50, gpt=True, cached=800)
    org.save_state()
    restored = Org(cfg)
    restored.load_state()
    assert restored.ledger.gpt_usage == org.ledger.gpt_usage
    assert restored.ledger.usage == org.ledger.usage


def test_shared_daily_usage_does_not_double_count_or_roll_back():
    from workforce.org import ClaudeLedger

    ledger = ClaudeLedger()
    today = ledger.usage["day"]
    for gpt in (True, False):
        for day, total, hits in [(today, 150, 90), (today, 150, 90), (today, 70, 40), ("2000-01-01", 999, 900)]:
            ledger.merge_saved({"day": day, "tokens": total, "cached_input_tokens": hits}, gpt=gpt)
        usage = ledger.gpt_usage if gpt else ledger.usage
        assert (usage["tokens"], usage["cached_input_tokens"]) == (150, 90)
