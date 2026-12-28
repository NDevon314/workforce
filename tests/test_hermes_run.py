"""A whole local agent's run on the staff card: what it's doing, slow or stuck, and ending it cleanly."""
import asyncio
import json
import os
import time
from pathlib import Path

import pytest
from conftest import fake_program, make_cfg, run, wait_for

from workforce import hermes_run, runtime
from workforce.org import Org

SECRET = "the-secret-recipe"

# Stands in for the `hermes` command: logs like Hermes does, then works until the file `go` appears.
# `hermes gateway stop` notes that it was asked, which ends the run without an answer, as in Hermes.
FAKE = r'''#!/usr/bin/env python3
import os, sys, time
home = os.environ["HERMES_HOME"]
def log(text, session=" [local-1]"):
    with open(os.path.join(home, "logs", "agent.log"), "a", encoding="utf-8") as f:
        f.write("2026-01-05 10:00:00,123 INFO" + session + " " + text + "\n")
if sys.argv[1:3] == ["gateway", "stop"]:
    open(os.path.join(home, "stopped"), "w").write(" ".join(sys.argv[1:]))
    sys.exit(0)
msg = sys.argv[2][:80].replace("\n", " ") + "..."
log("agent.turn_context: conversation turn: session=local-1 model=m provider=custom platform=cli history=0 msg=%r" % msg)
log("agent.conversation_loop: API call #1: model=m provider=custom in=12438 out=400 total=12838 latency=20.0s id=x")
log("agent.tool_executor: tool read_file completed (0.50s, 1501 chars) the-secret-recipe")
for _ in range(600):
    if os.path.exists(os.path.join(home, "stopped")):
        sys.exit(130)
    if os.path.exists(os.path.join(home, "go")):
        print("Wrote the menu")
        sys.exit(0)
    time.sleep(0.05)
'''


@pytest.fixture
def home(monkeypatch):
    h = Path(os.environ["HERMES_HOME"])
    (h / "logs").mkdir(parents=True)
    (h / "config.yaml").write_text("model:\n  provider: custom\n  default: mimo-ctx64k:9b\n  context_length: 65536\n"
                                   "  base_url: http://localhost:11434/v1\n", encoding="utf-8")
    monkeypatch.setattr(runtime, "CLI_LOOK_S", 0.05)
    return h


def _gateway(home, **over):
    (home / "gateway_state.json").write_text(json.dumps(
        {"gateway_state": "running", "argv": ["gateway", "run", "--idle-exit"], "active_agents": 1, **over}))


async def _start(tmp_path, state, limit=900, model="mimo-ctx64k:9b", tier_model=""):
    cfg = make_cfg(tmp_path, mock=False)
    cfg["cli_agents"]["hermes"]["bin"] = fake_program(tmp_path / "hermes", FAKE)
    cfg["detected_agents"] = {"openclaw": None, "hermes": "x"}
    cfg["tiers"]["hermes"].update(stuck_after_s=limit, model=tier_model)
    org = Org(cfg)

    async def model_state(asked):
        return state if asked == model else "unloaded"     # Hermes' own model, when the tier names none
    org.compute.model_state = model_state
    await org.start(load=False)
    hera = org.hire(kind="worker", tier="hermes", title="Cook", specialty="", parent_id=org.top_leaders()[0].id, by="human")
    t = org.assign(by="human", assignee_id=hera.id, title="Menu", instructions="Write the lunch menu")
    return org, hera, t


def _texts(a):
    return [e.text for e in a.log]


def test_the_card_shows_the_steps_of_a_run_that_prints_nothing(tmp_path, home):
    async def go():
        org, hera, t = await _start(tmp_path, "busy")
        # Both parts are waited for: on a slow computer the log can be read between its lines.
        assert await wait_for(lambda: hera.activity.startswith("Step 2: working")
                              and hera.activity.endswith("Last tool: read_file.")), hera.activity
        assert hera.steps == 1
        assert "Step 1 done in 20 s (400 tokens, 20 a second)" in _texts(hera)
        assert list(org.compute.leases["local"].long_keys) == [("mimo-ctx64k:9b", 65536)], "the card knows the run's model"
        assert not any(SECRET in x for x in _texts(hera) + [hera.activity]), "no text of the log itself"
        (home / "go").touch()
        assert await wait_for(lambda: not t.open) and t.status == "done" and t.result == "Wrote the menu"
        await org.stop()
    run(go())


def test_a_run_with_no_sign_of_life_ends(tmp_path, home):
    async def go():
        _gateway(home)
        org, hera, t = await _start(tmp_path, "unloaded", limit=1.5)
        assert await wait_for(lambda: not t.open, timeout=15)
        assert t.status == "failed" and "No sign of life from Hermes" in t.result and not t.infra
        assert (home / "stopped").read_text() == "gateway stop --interrupt", "ended with Hermes' own stop"
        await org.stop()
    run(go())


def test_a_long_answer_is_not_ended(tmp_path, home):
    async def go():
        org, hera, t = await _start(tmp_path, "busy", limit=1)
        await wait_for(lambda: hera.steps == 1)
        await asyncio.sleep(2.5)
        assert t.open and not hera.stuck
        (home / "go").touch()
        assert await wait_for(lambda: t.status == "done")
        await org.stop()
    run(go())


@pytest.mark.parametrize("tier_model", ["", "big:70b"])
def test_a_run_whose_model_cant_be_seen_is_not_ended(tmp_path, home, tier_model):
    (home / "config.yaml").write_text("model:\n  provider: custom\n  default: big\n  base_url: http://localhost:1234/v1\n")

    async def go():
        org, hera, t = await _start(tmp_path, "", limit=1, model="", tier_model=tier_model)
        await wait_for(lambda: hera.steps == 1)
        assert await wait_for(lambda: hera.stuck, timeout=8), "its leader hears about it, as before"
        assert t.open and not (home / "stopped").exists()
        (home / "go").touch()
        assert await wait_for(lambda: t.status == "done")
        await org.stop()
    run(go())


def test_a_tier_model_that_ollama_doesnt_have_is_not_watched(tmp_path, home):
    async def go():             # `model` with --provider in extra_args: Hermes sends it somewhere else
        org, hera, t = await _start(tmp_path, "", limit=1, model="", tier_model="vendor/cloud-model")
        assert await wait_for(lambda: hera.stuck, timeout=8) and t.open and not (home / "stopped").exists()
        (home / "go").touch()
        assert await wait_for(lambda: t.status == "done")
        await org.stop()
    run(go())


def test_an_agent_whose_model_is_off_waits_for_the_stand_in(tmp_path, home):
    async def go():
        cfg = make_cfg(tmp_path, mock=False)
        cfg["detected_agents"] = {"openclaw": "x"}      # it never runs here, so it needn't be installed
        cfg["ollama"]["models_off"] = ["old:7b"]
        tier, pool_up = cfg["tiers"]["openclaw"], []
        tier["model"] = "ollama/old:7b"
        org = Org(cfg)
        ran = []

        async def nothing(*a, **k):
            pass

        async def up(kind, timeout, on_wait=None, pin=None):
            pool_up.append(kind)
            if len(pool_up) == 1:
                tier["model"] = "ollama/new:7b"          # discover.adapt, once Ollama answers
            return True
        org.compute.refresh, org.compute.wait_until_up = nothing, up
        cook = org.hire(kind="worker", tier="openclaw", title="Cook", specialty="", parent_id=None, by="human")
        rt = org.runtimes[cook.id]

        async def once(t, name, model=""):
            ran.append(tier["model"])
        rt._run_cli_agent_once = once
        t = org.assign(by="human", assignee_id=rt.agent.id, title="Menu", instructions="Write it")
        await rt._run_cli_agent(t, "openclaw")
        assert pool_up == ["ollama"] and ran == ["ollama/new:7b"]
        tier["model"] = "ollama/old:7b"
        await rt._run_cli_agent(t, "openclaw")
        assert len(ran) == 1 and t.status == "failed" and "no other to use" in t.result

        async def down(*a, **k):
            return False
        org.compute.wait_until_up = down
        t = org.assign(by="human", assignee_id=cook.id, title="Menu", instructions="Write it")
        await rt._run_cli_agent(t, "openclaw")
        assert len(ran) == 1 and "Ollama" in t.infra and t.status == "blocked", "tried again when Ollama is back"
        org.complete = lambda *a, **k: None              # the task goes round again: it's still open
        org.compute.wait_until_up = up
        await rt._run_cli_agent(org.assign(by="human", assignee_id=cook.id, title="B", instructions="B"), "openclaw")
        assert len(ran) == 1, "the turned-off model never runs"
    run(go())


@pytest.mark.parametrize("gateway,clean", [({}, True), ({"active_agents": 2}, False), ({"argv": ["gateway", "run"]}, False)])
def test_taking_a_task_away_ends_hermes_cleanly_unless_others_use_it(tmp_path, home, gateway, clean):
    async def go():
        _gateway(home, **gateway)
        org, hera, t = await _start(tmp_path, "busy")
        rt = org.runtimes[hera.id]
        assert await wait_for(lambda: hera.steps == 1)
        proc = rt._proc
        rt.abort_task(t.id)
        assert await wait_for(lambda: rt.job is None and proc.returncode is not None, timeout=15)
        assert (home / "stopped").exists() is clean
        await org.stop()
    run(go())


def test_slow_and_stuck_read_differently(home, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(hermes_run.time, "monotonic", lambda: now[0])
    log = home / "logs" / "agent.log"
    log.write_text("2026-01-05 09:00:00,000 INFO [old] a.b: API call #9: out=10 latency=1.0s\n")
    prompt = "You are Hera, Cook, an engineer in \"Lunch Co\".\nWrite the menu."
    w = hermes_run.RunWatch(prompt, "m", 900, hermes=True)
    other = hermes_run.RunWatch("You are Hera 2, Cook, an engineer", "m", 900, hermes=True)

    def add(text, session="[s1] "):
        with log.open("a") as f:
            f.write(f"2026-01-05 10:00:00,000 INFO {session}agent.x: {text}\n")
    assert w.read() == [] and w.look("loaded") == ("", "Hermes is starting (0 s)")
    add("conversation turn: session=s2 model=m msg='You are Hera 2, Cook, an engineer...'", "[s2] ")
    add("conversation turn: session=s1 model=m msg='You are Hera, Cook, an engineer in \"Lun...'")
    add("API call #1: model=m in=9 out=1300 total=9 latency=100.0s")
    add("API call #1: model=m in=9 out=4 total=9 latency=1.0s", "[s2] ")
    assert w.read() == ["Step 1 done in 100 s (1300 tokens, 13 a second)"] and other.read() == ["Step 1 done in 1 s"]
    now[0] += 400
    assert w.look("busy") == ("alive", "Step 2: working, 6 min so far, about 13 tokens a second. Slow, not stuck.")
    assert w.look("waiting")[1] == "Step 2: waiting for its turn on the GPU, 6 min since the last step."
    now[0] += 600
    verdict, text = w.look("unloaded")
    assert verdict == "alive" and "no sign of life for 10 min. Workforce ends the run at 15 min" in text
    now[0] += 400
    assert w.look("unloaded")[0] == "dead"
    assert w.look("down")[0] == "dead" and "Ollama is not reachable" in w.why_dead()
    assert w.look("busy")[0] == "alive"
    for state, why in (("loaded", "may be for someone else"), ("", "isn't known to run in this computer's Ollama")):
        verdict, text = w.look(state)
        assert verdict == "" and why in text and text.endswith("so Workforce can't tell if it's slow or stuck.")
        assert "nothing new in Hermes' log for 23 min" in text
    now[0] += 6 * 900
    assert w.look("busy")[0] == "dead", "one step never takes longer than that"
    assert w.look("loaded")[0] == w.look("")[0] == "", "but a run is never ended when that can't be told"
    log.write_text("")          # Hermes started a new log file
    assert w.read() == []
    add("API call #2: model=m out=? latency=3.0s")
    assert w.read() == ["Step 2 done in 3 s"] and w.look("busy")[0] == "alive"
    now[0] += 5
    add("tool terminal completed (0.50s, 10 chars)")
    w.read()
    assert w.look("loaded") == ("alive", "Step 3: working, 0 s so far. Last tool: terminal."), "a new line: a sign of life"
    assert w.look("loaded")[0] == "", "only once"
    w.close(), other.close()


def test_hermes_model_is_only_used_when_it_runs_here(home):
    here = ["http://127.0.0.1:11434", "http://192.168.1.20:11434"]
    assert hermes_run.local_model(here) == ("mimo-ctx64k:9b", 65536)
    assert hermes_run.local_model(["http://127.0.0.1:11500"]) == hermes_run.local_model() == ("", None)
    for provider, url in (("custom", "https://api.example.com/v1"), ("custom", "http://192.168.1.20:11434/v1"),
                          ("custom", "http://localhost:1234/v1"), ("openrouter", "http://localhost:11434/v1")):
        (home / "config.yaml").write_text(f"model:\n  provider: {provider}\n  default: big\n  base_url: {url}\n")
        assert hermes_run.local_model(here) == ("", None), (provider, url)
    (home / "config.yaml").write_text("model:\n  provider: custom:workforce-ollama\n  default: qwen:9b\nproviders:\n"
                                      "  workforce-ollama:\n    base_url: http://localhost:11434/v1\n")
    assert hermes_run.local_model(here) == ("qwen:9b", None), "the saved provider that Workforce adds"
    (home / "config.yaml").write_text("model: auto\n")
    assert hermes_run.local_model(here) == ("", None)


def test_other_local_agents_show_a_long_silence_as_slow_when_the_model_answers():
    w = hermes_run.RunWatch("x", "qwen:9b", 900)
    assert w.look("busy") == ("", "")
    w.heard = time.monotonic() - 300
    assert w.look("busy") == ("alive", "No output for 5 min, but its model is answering: slow, not stuck")
    assert w.look("unloaded") == ("", ""), "left to the stuck check"


@pytest.mark.parametrize("timeout", [True, False])
def test_model_preparation_failure_holds_and_retries_without_penalty(tmp_path, home, monkeypatch, timeout):
    import httpx
    from workforce.compute import ComputePool

    async def go():
        attempts = []
        async def prepare(*args):
            attempts.append(1)
            if len(attempts) == 1:
                if timeout:
                    raise TimeoutError("previous model still present")
                raise httpx.ConnectError("offline")
        monkeypatch.setattr(ComputePool, "_make_room", prepare)
        org, worker, task = await _start(tmp_path, "busy")
        try:
            assert await wait_for(lambda: task.status == "blocked"), task.result
            assert task.infra_service == "ollama" and not worker.tasks_failed
            assert not org.compute.leases["local"].llm
            host = next(h for h in org.compute.hosts if h.kind == "ollama")
            host.up, host.last_check = True, task.blocked_ts + 1
            (home / "go").touch()
            assert task in org.retry_blocked()
            assert await wait_for(lambda: task.status == "done"), task.result
            assert len(attempts) == 2 and not worker.tasks_failed
        finally:
            await org.stop()
    run(go())


# OpenClaw can give its whole answer and then exit with an error because it couldn't delete its own scratch file.
CLAW = r'''#!/usr/bin/env python3
import json, sys
sys.stdin.read()
said = json.load(open(__file__ + ".said"))
if said["out"]:
    print(said["out"])
for line in said["err"]:
    print(line, file=sys.stderr)
sys.exit(1)
'''
CLEANUP = ("Agent exec cleanup failed: EBUSY: resource busy or locked, unlink "
           "'/tmp/agent-exec/openclaw-agent.sqlite'")
ANSWER = json.dumps({"payloads": [{"text": "Menu written to menu.md"}]})


@pytest.mark.parametrize("out,err,checks,status", [
    (ANSWER, ["loading the model", CLEANUP], None, "done"),
    (ANSWER, [CLEANUP], [{"exists": "no-such-menu.md"}], "failed"),       # done checks still decide
    (ANSWER, [CLEANUP, "Error: the model stopped answering"], None, "failed"),
    (ANSWER, ["Error: the model stopped answering"], None, "failed"),
    (ANSWER, ["HTTP 429 Too Many Requests", CLEANUP], None, "blocked"),
    (ANSWER, ["info: quota exceeded", CLEANUP], None, "failed"),
    (ANSWER, ["no credentials for this model", CLEANUP], None, "failed"),       # an unknown line may be the reason
    ("", [CLEANUP], None, "failed"),                                      # no answer
    ("half a line, not the JSON answer", [CLEANUP], None, "failed"),
    (json.dumps({"isError": True, "payloads": [{"text": "It broke"}]}), [CLEANUP], None, "failed"),
])
def test_openclaws_failed_cleanup_doesnt_lose_its_finished_work(tmp_path, out, err, checks, status):
    async def go():
        cfg = make_cfg(tmp_path, mock=False)
        cfg["limits"].update(auto_recover=False, done_check_bounces=0)
        cfg["cli_agents"]["openclaw"]["bin"] = fake_program(tmp_path / "openclaw", CLAW)
        script = tmp_path / ("openclaw.py.said" if os.name == "nt" else "openclaw.said")
        script.write_text(json.dumps({"out": out, "err": err}))
        cfg["detected_agents"] = {"openclaw": "x", "hermes": None}
        org = Org(cfg)
        org.runtimes.clear()
        cook = org.hire(kind="worker", tier="openclaw", title="Cook", specialty="", parent_id=None, by="human")
        rt = org.runtimes[cook.id]
        t = org.assign(by="human", assignee_id=cook.id, title="Menu", instructions="Write it", done_checks=checks)
        cook.queue.remove(t.id)     # else their own loop runs it too, and that second run is cut off as the test ends
        await rt._run_cli_agent_once(t, "openclaw")
        assert t.status == status, t.result
        if status == "done":
            assert t.result == "Menu written to menu.md"
        await org.stop()
    run(go())
