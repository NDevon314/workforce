"""Ollama or ComfyUI stopped, or the GPU reserved for outside work: local jobs wait (and the service is started again)
instead of failing, and a leader held up by an outage is retried once it's back."""
import asyncio
import time

import pytest
from conftest import make_cfg, run

from workforce.compute import ComputePool
from workforce.models import ERROR
from workforce.org import Org


def _pool(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["mock_mode"] = False          # the pool's real waiting logic (no network: hosts are set by hand)
    return ComputePool(cfg)


def test_reservation_holds_new_jobs_until_it_ends(tmp_path):
    async def go():
        pool = _pool(tmp_path)
        for h in pool.hosts:
            h.up = True
        waits = []
        assert pool.reserve(1, "Topaz benchmark")["why"] == "Topaz benchmark"
        assert pool.status()[0]["reserved"]["until_text"]

        async def job():
            async with pool.use("ollama", on_wait=waits.append):
                return "ran"

        t = asyncio.ensure_future(job())
        await asyncio.sleep(0.2)
        assert not t.done() and any("reserved (Topaz benchmark)" in w for w in waits)
        pool.reserve(0)                                  # end it
        assert pool.reserved() is None
        assert await asyncio.wait_for(t, 7) == "ran"
    run(go())


def test_down_service_is_started_again_and_waited_for(tmp_path):
    async def go():
        pool = _pool(tmp_path)
        host = next(h for h in pool.hosts if h.kind == "ollama")
        host.up = False
        started = []

        async def autostart(kind):
            started.append(kind)
            host.up = True                               # it comes back
            return "Ollama had stopped: started it again."

        async def no_refresh():
            pass
        pool.autostart, pool.refresh = autostart, no_refresh
        notes = []
        assert await pool.wait_until_up("ollama", 10, notes.append)
        assert started == ["ollama"] and "started it again" in pool.notes[-1]

        host.up = False                                  # down again within 10 min: not started twice, times out
        assert not await pool.wait_until_up("ollama", 0)
        assert started == ["ollama"]
    run(go())


def test_nothing_is_started_while_the_gpu_is_reserved(tmp_path):
    async def go():
        pool = _pool(tmp_path)
        for h in pool.hosts:
            h.up = False
        started = []

        async def autostart(kind):
            started.append(kind)
            return ""

        async def no_refresh():
            pass
        pool.autostart, pool.refresh = autostart, no_refresh
        pool.reserve(1, "game")
        t = asyncio.ensure_future(pool.wait_until_up("ollama", 0))
        await asyncio.sleep(0.2)
        assert not t.done() and not started              # waits for the reservation, starts nothing
        t.cancel()
    run(go())


def test_leader_held_up_by_ollama_is_retried_when_it_is_back(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        lead = next(a for a in org.agents.values() if a.kind == "leader" and a.role_tag != "comms")
        rt = org.runtimes[lead.id]
        rt.set_status(ERROR, "Brain unavailable")
        org.flag_stuck(lead, "Provider error: Ollama error: no Ollama machine reachable")
        assert lead.stuck and lead.stuck_infra
        host = next(h for h in org.compute.hosts if h.kind == "ollama")
        host.up, host.last_check = False, time.time()
        assert org.resume_held() == []                   # still down
        org.compute.reserve(5, "benchmark")
        host.up, host.last_check = True, time.time() + 1
        assert org.resume_held() == []                   # back, but the GPU is reserved
        org.compute.reserve(0)
        assert org.resume_held() == [lead.id]
        assert not lead.stuck and lead.status != ERROR
        await org.stop()
    run(go())


def test_boss_can_retire_an_out_of_date_lesson(tmp_path):
    org_cfg = make_cfg(tmp_path)

    async def go():
        org = Org(org_cfg)
        await org.start(load=False)
        l = org.record_lesson("human", "GPU scheduling", "During image batches pause other local agents.")
        keep = org.record_lesson("human", "art", "Save seeds with every image.")
        org.retire_lesson(l["id"], by="human", reason="Workforce schedules the GPU itself now")
        assert [x["id"] for x in org.lessons] == [keep["id"]]
        assert "pause other local agents" not in (org.root / "PLAYBOOK.md").read_text(encoding="utf-8")
        assert any("retired a playbook lesson" in f.text for f in org.feed)
        import pytest
        from workforce.models import OrgError
        with pytest.raises(OrgError):
            org.retire_lesson("ls_nope")
        await org.stop()
    run(go())


def test_a_stand_in_that_is_too_small_doesnt_hide_the_claude_limit(tmp_path, monkeypatch):
    """The plan's limit is over by itself; "the prompt is longer than the context" never is, so a leader stuck on that
    was never tried again after the reset."""
    import httpx
    from workforce.providers.base import ProviderError
    from workforce.providers.ollama import OllamaProvider

    class Limited:
        async def chat(self, *a):
            raise ProviderError("Claude Code (subscription) failed: You've hit your 5-hour limit · resets 8:40am (America/Vancouver)")

    said = "the prompt is longer than the context length currently available to the model"
    real, client = asyncio.sleep, httpx.AsyncClient
    monkeypatch.setattr("workforce.runtime.asyncio.sleep", lambda s: real(0))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(
        lambda r: httpx.Response(400, json={"error": said})), **kw))

    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        org.cfg["limits"]["fallback_on_error"] = True
        lead = org.top_leaders()[0]
        rt = org.runtimes[lead.id]
        small = OllamaProvider({"model": "small:4b"}, {"url": "http://127.0.0.1:11434"})
        monkeypatch.setattr("workforce.runtime.resolve_local", lambda cfg, tier: "local_lead")
        monkeypatch.setattr(rt, "provider_for", lambda tier, **kw: small if tier == "local_lead" else Limited())
        with pytest.raises(ProviderError, match="5-hour limit") as e:
            await rt.llm("system", [{"role": "user", "content": "long"}])
        assert any(said in x.text for x in lead.log), "what the stand-in said is in the log"
        org.flag_stuck(lead, f"Provider error: {e.value}")
        assert lead.stuck_infra, "so it's tried again once the limit is over"
        await org.stop()
    run(go())
