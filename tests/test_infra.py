"""Infrastructure failures (Ollama/ComfyUI down, waiting for the GPU, the Claude rate limit) aren't the worker's fault:
they don't count against them, leaders can't fire or re-tier people for them, and blocked tasks are retried."""
import asyncio
import time

import pytest

from conftest import fake_program, make_cfg, run, wait_for

from workforce import infra
from workforce.metrics import Metrics
from workforce.org import Org, OrgError

OLLAMA_DOWN = ("Could not run: Ollama error (http://localhost:11434, model qwen2.5-coder:14b): no Ollama machine "
               "reachable: All connection attempts failed")


def test_classifies_infrastructure_failures():
    cases = {
        OLLAMA_DOWN: "ollama",
        "Error: connect ECONNREFUSED 127.0.0.1:11434": "ollama",
        "TypeError: fetch failed (http://127.0.0.1:11434/api/chat)": "ollama",
        "ComfyUI needs a restart: main (http://127.0.0.1:8188) answers with HTTP 500.": "comfyui",
        "ComfyUI unreachable: [Errno 111] Connection refused": "comfyui",
        "ComfyUI timed out after 300s.": "comfyui",
        "Waiting for the GPU: an image job is running": "gpu",
        "Provider error: anthropic 429 rate_limit_error": "claude",
        "Claude AI usage limit reached|1734567890": "claude",
        "httpx.ConnectError: [WinError 10061] connection refused": "service",
    }
    for text, service in cases.items():
        assert infra.service_of(text) == service, text
    for own in ["Ran out of steps (40) before finishing.", "Tests failed: assert 2 == 3", "I couldn't find the file",
                "Crashed: KeyError: 'title'", ""]:
        assert infra.cause(own) is None, own
    assert infra.GPU_DODGE.search("moving to junior to avoid the GPU while ComfyUI renders")
    assert not infra.GPU_DODGE.search("local model is too weak for this writing")


async def _org(tmp_path, **limits):
    cfg = make_cfg(tmp_path)
    cfg["limits"].update(limits)
    org = Org(cfg)
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    w = org.hire(kind="worker", tier="local", title="Illustrator", specialty="", parent_id=ceo.id, by="human")
    org.pause(w.id)          # the test drives its task by hand
    return org, ceo, w


def test_blocked_task_isnt_counted_cant_be_fired_for_and_is_retried(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Draw a fox", instructions="x")
        org.start_task(t, w)
        org.complete(t.id, by=w.id, result=OLLAMA_DOWN, ok=False)
        assert t.status == "blocked" and t.open and t.infra == "Ollama being unreachable"
        assert w.tasks_failed == 0 and w.tasks_blocked == 1
        assert any(e["kind"] == "task_blocked" for e in ceo.inbox)
        assert any("blocked by Ollama being unreachable" in f.text for f in org.feed)
        assert "blocked by infrastructure 1x" in org.render_subtree(ceo.id)

        # The CEO can't fire them for it...
        with pytest.raises(OrgError, match="failures were Ollama being unreachable, not"):
            org.fire(w.id, by=ceo.id, reason="Keeps failing", replace=True)
        with pytest.raises(OrgError, match="Your reason is Ollama being unreachable"):
            org.fire(w.id, by=ceo.id, reason="Ollama was unreachable", replace=True)
        assert w.alive

        # ...and the task runs again once Ollama is seen up after the failure.
        assert org.retry_blocked() == []
        host = next(h for h in org.compute.hosts if h.kind == "ollama")
        host.up, host.last_check = True, time.time() + 1
        assert org.retry_blocked() == [t]
        assert t.status == "queued" and t.retries == 1 and t.id in w.queue and "Ollama being unreachable" in t.handoff_notes

        # A real failure of their own still counts, and then firing is allowed.
        org.start_task(t, w)
        org.complete(t.id, by=w.id, result="Tests failed: the drawing script crashed", ok=False)
        assert t.status == "failed" and w.tasks_failed == 1
        fired, repl = org.fire(w.id, by=ceo.id, reason="Broke the build twice", replace=True)
        assert not fired.alive and repl
        await org.stop()
    run(go())


def test_override_reason_fires_and_is_logged(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        org.flag_stuck(w, f"Provider error: {OLLAMA_DOWN}")
        assert w.stuck and w.stuck_infra == "Ollama being unreachable" and w.times_stuck == 0
        with pytest.raises(OrgError, match="override_reason"):
            org.fire(w.id, by=ceo.id, reason="Stuck again")
        org.fire(w.id, by=ceo.id, reason="Stuck again", override_reason="Ignores the style guide in every image")
        assert not w.alive
        assert any("despite infrastructure trouble" in f.text and "style guide" in f.text for f in org.feed)
        await org.stop()
    run(go())


def test_the_boss_can_still_fire(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        org.flag_stuck(w, "ComfyUI needs a restart: main answers with HTTP 500")
        org.fire(w.id, by="human", reason="Not needed any more")
        assert not w.alive
        await org.stop()
    run(go())


def test_held_up_agents_arent_stuck_in_health_or_auto_replaced(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path, auto_replace_stuck=True)
        w.activity = "Waiting for the GPU: an image job is running"
        org.flag_stuck(w, "No activity for 200s while acting")
        assert w.stuck_infra == "waiting for the GPU" and w.times_stuck == 0
        m = Metrics(org).agent_metrics(w)
        assert m["health"] == 100 and m["held_up_by"] == "waiting for the GPU"
        await asyncio.sleep(0.1)
        assert w.alive and w.replaced_by is None, "no auto-replace for infrastructure"
        org.unflag_stuck(w)
        assert w.stuck_infra == ""
        org.flag_stuck(w, "Repeating the same call 4x: write_file")   # a real one still counts
        assert w.times_stuck == 1 and not w.stuck_infra
        await org.stop()
    run(go())


def test_leaders_cant_tier_hop_around_the_gpu(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path)
        with pytest.raises(OrgError, match="take turns on the GPU"):
            org.set_tier(ceo.id, w.id, "junior", "Move off local to avoid the GPU while ComfyUI renders")
        org.set_tier(ceo.id, w.id, "junior", "Needs better writing")
        org.set_tier(ceo.id, w.id, "local", "Save Claude usage")
        with pytest.raises(OrgError, match="2 times in the last 30 minutes"):
            org.set_tier(ceo.id, w.id, "junior", "Needs better writing again")
        assert w.tier == "local"
        org.set_tier("human", w.id, "junior", "The boss decides")   # the boss isn't limited
        assert w.tier == "junior"
        await org.stop()
    run(go())


def test_time_based_retry_for_rate_limits(tmp_path):
    async def go():
        org, ceo, w = await _org(tmp_path, infra_retry_claude_s=0.05)
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Summarize", instructions="x")
        org.start_task(t, w)
        org.complete(t.id, by=w.id, result="anthropic: 429 rate_limit_error", ok=False)
        assert t.status == "blocked" and t.infra_service == "claude"
        assert await wait_for(lambda: t.status == "queued", timeout=5), "the watchdog retries it"
        # After the retries run out, it fails, but still isn't counted against the worker.
        for _ in range(3):
            org.start_task(t, w)
            org.complete(t.id, by=w.id, result="anthropic: 429 rate_limit_error", ok=False)
            if t.status == "blocked":
                t.blocked_ts = 0
                org.retry_blocked()
        assert t.status == "failed" and t.infra and w.tasks_failed == 0
        await org.stop()
    run(go())


FAKE_CLAW_NO_OLLAMA = r'''#!/usr/bin/env python3
import sys
sys.stdin.read()
print("Error: connect ECONNREFUSED 127.0.0.1:11434", file=sys.stderr)
sys.exit(1)
'''


def test_cli_agent_exit_from_ollama_down_is_blocked_not_failed(tmp_path):
    async def go():
        cfg = make_cfg(tmp_path, mock=False)
        cfg["cli_agents"]["openclaw"]["bin"] = fake_program(tmp_path / "openclaw", FAKE_CLAW_NO_OLLAMA)
        cfg["detected_agents"] = {"openclaw": "x", "hermes": None}
        org = Org(cfg)
        await org.start(load=False)
        ceo = org.top_leaders()[0]
        ike = org.hire(kind="worker", tier="openclaw", title="Auditor", specialty="", parent_id=ceo.id, by="human")
        t = org.assign(by="human", assignee_id=ike.id, title="Audit", instructions="Audit the upscaler")
        assert await wait_for(lambda: t.status == "blocked", timeout=15), t.status
        assert "ECONNREFUSED" in t.result and ike.tasks_failed == 0
        with pytest.raises(OrgError, match="Ollama being unreachable"):
            org.fire(ike.id, by=ceo.id, reason="Audit failed", replace=True)
        await org.stop()
    run(go())


def test_claude_blocked_work_retries_right_after_the_plan_resets(tmp_path):
    import time as _t
    from conftest import make_cfg, run
    from workforce.org import Org

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        now = _t.time()
        t = type("T", (), {"infra_service": "claude", "blocked_ts": now, "retries": 5})()
        org.ledger.plan = {"seen_at": now, "status": "rejected",
                           "windows": {"five_hour": {"pct": 100, "resets_at": now + 3000, "status": "rejected"}}}
        assert not org._service_back(t, now + 2000)
        assert org._service_back(t, now + 3061)
        org.ledger.plan = {}
        assert org._service_back(t, now + 1801) and not org._service_back(t, now + 1700)   # capped at 30 min
        await org.stop()
    run(go())


def test_claude_retry_ignores_warning_windows_and_backs_off(tmp_path):
    """Only a rejected window holds work back; an 'allowed_warning' weekly window must not stall it for days."""
    import time as _t
    from conftest import make_cfg, run
    from workforce.org import Org

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        now = _t.time()
        org.ledger.plan = {"seen_at": now, "status": "allowed_warning",
                           "windows": {"seven_day": {"pct": 85, "resets_at": now + 4 * 86400, "status": "allowed_warning"}}}
        assert not org._svc_back("claude", now, 0, now + 300)
        assert org._svc_back("claude", now, 0, now + 601)        # 10 min backoff, not 4 days
        await org.stop()
    run(go())


def test_leader_retries_on_a_service_that_looks_up_back_off_then_stop(tmp_path):
    import time as _t
    from conftest import make_cfg, run
    from workforce.models import ERROR
    from workforce.org import Org

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        lead = next(a for a in org.agents.values() if a.kind == "leader" and a.role_tag != "comms")
        rt = org.runtimes[lead.id]
        host = next(h for h in org.compute.hosts if h.kind == "ollama")
        t = _t.time()
        retried = 0
        for i in range(10):                                   # Ollama is up, but every turn fails the same way
            rt.set_status(ERROR, "Brain unavailable")
            lead.stuck = False
            org.flag_stuck(lead, "Provider error: Ollama error: no Ollama machine reachable")
            org._held[lead.id] = ("ollama", t)
            host.up, host.last_check = True, t + 1
            t += 3600                                         # long after any backoff
            if org.resume_held(t):
                retried += 1
            else:
                break
        assert 3 <= retried <= 6, retried                     # capped, then left for the boss
        assert any("keeps failing" in f.text for f in org.feed)
        await org.stop()
    run(go())

