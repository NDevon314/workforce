"""The ChatGPT plan meter: Codex's app server is asked for the plan's 5-hour and weekly use, with no model call.
Exercised with a fake `codex` program; no real Codex, no real sign-in. Every number here is made up."""
import asyncio
import gc
import json
import os
import shutil
import subprocess
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from conftest import fake_program, make_cfg, run, wait_for
from test_codex_login import TOOLS, _cfg as brain_cfg

from workforce import config, gpt_plan
from workforce.config import ROOT
from workforce.org import ClaudeLedger, Org
from workforce.providers import codex_login
from workforce.server import create_app

REAL_START = gpt_plan.start
T0 = 1_800_000_000
JS = (ROOT / "static" / "app.js").read_text(encoding="utf-8")

FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, queue, subprocess, sys, threading, time
args = sys.argv[1:]
mode = os.environ.get("FAKE_PLAN_MODE", "")
if args == ["login", "status"]:
    print("Logged in using ChatGPT", file=sys.stderr)
    sys.exit(0)
row = {"argv": args, "keys": [k for k in ("OPENAI_API_KEY", "CODEX_API_KEY") if k in os.environ], "asked": []}
def say(**e): print(json.dumps(e), flush=True)
def done():
    with open(os.environ["FAKE_PLAN_LOG"], "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
if mode == "exit":
    done(); sys.exit(1)
now = time.time()
asks, ended = queue.Queue(), threading.Event()
def listen():
    for line in sys.stdin:
        asks.put(line)
    ended.set(); asks.put("")
threading.Thread(target=listen, daemon=True).start()
for line in iter(asks.get, ""):
    ask = json.loads(line)
    row["asked"].append(ask.get("method"))
    if ask.get("method") == "initialize":
        say(id=ask["id"], result={"userAgent": "fake"})
    if ask.get("method") != "account/rateLimits/read":
        continue
    time.sleep(0.2)
    if ended.is_set():        # as Codex does: its input ended before it had answered, so it stops without answering
        row["cut_off"] = True
        break
    if mode == "silent":      # ...and so is a program it started, which holds the same output open
        row["kid"] = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"]).pid
        done(); time.sleep(60)
    print("not json at all", flush=True)
    say(method="skills/changed", params={})
    say(method="account/updated", params={"authMode": "chatgpt"})
    say(id=7, method="server/asks", params={})
    if mode == "refused":
        say(id=ask["id"], error={"code": -32600, "message": "no"})
        continue
    limits = {"limitId": "codex", "planType": "plus", "rateLimitReachedType": None,
              "primary": {"usedPercent": 37, "windowDurationMins": 300, "resetsAt": int(now) + 4000},
              "secondary": {"usedPercent": 12.5, "windowDurationMins": 10080, "resetsAt": int(now) + 400000}}
    say(id=ask["id"], result={"accountId": "acct-made-up", "rateLimits": limits, "rateLimitsByLimitId": {"codex": limits}})
row["closed"] = True      # its input ended only after it had answered
done()
if mode == "lingers":     # answered, but doesn't stop when its input ends
    time.sleep(60)
'''


def _cfg(tmp_path, monkeypatch, mode=""):
    monkeypatch.setenv("FAKE_PLAN_LOG", str(tmp_path / "plan.jsonl"))
    monkeypatch.setenv("FAKE_PLAN_MODE", mode)
    cfg = make_cfg(tmp_path, mock=False)
    cfg["codex"]["bin"] = fake_program(tmp_path / "codex", FAKE_CODEX)
    codex_login._status_cache.clear()
    config.detect_agents(cfg)
    return cfg


def _calls(tmp_path):
    p = tmp_path / "plan.jsonl"
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()] if p.exists() else []


def _ended(timeout=20.0):
    """Every Codex a reading started has stopped (that happens in the background, after fetch has returned)."""
    t0 = time.monotonic()
    while gpt_plan._procs and time.monotonic() - t0 < timeout:
        time.sleep(0.05)
    return not gpt_plan._procs


def _alive(pid):
    if os.name == "nt":
        return str(pid) in subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _answer(five=37, week=12.5):
    limits = {"limitId": "codex", "planType": "plus", "rateLimitReachedType": None,
              "primary": {"usedPercent": five, "windowDurationMins": 300, "resetsAt": T0 + 4000},
              "secondary": {"usedPercent": week, "windowDurationMins": 10080, "resetsAt": T0 + 400000}}
    return {"accountId": "acct-made-up", "rateLimits": limits, "rateLimitsByLimitId": {"codex": limits}}


# ------------------------------------------------------------------ reading the answer
def test_parse_takes_both_windows_and_nothing_about_the_account():
    snap = gpt_plan.parse(_answer(), now=T0)
    assert snap == {"seen_at": T0, "windows": {
        "five_hour": {"pct": 37.0, "resets_at": T0 + 4000, "minutes": 300},
        "seven_day": {"pct": 12.5, "resets_at": T0 + 400000, "minutes": 10080}}}
    assert "acct-made-up" not in json.dumps(snap) and "plus" not in json.dumps(snap)
    old = {"rateLimits": _answer(five=61)["rateLimits"]}          # the older single-bucket form
    assert gpt_plan.parse(old, now=T0)["windows"]["five_hour"]["pct"] == 61.0
    weekly = {"primary": {"usedPercent": 4, "windowDurationMins": 10080, "resetsAt": T0 + 9}, "secondary": None}
    assert list(gpt_plan.parse({"rateLimits": weekly}, now=T0)["windows"]) == ["seven_day"]   # by its length, not its place


def test_parse_makes_nothing_of_junk():
    for junk in (None, {}, [], "limits", 7, {"rateLimits": None}, {"rateLimits": "soon"}, {"rateLimitsByLimitId": []},
                 {"rateLimits": {"primary": "37%", "secondary": 12}},
                 {"rateLimits": {"primary": {"windowDurationMins": 300}}},
                 {"rateLimits": {"primary": {"usedPercent": "lots", "windowDurationMins": 300, "resetsAt": T0}}},
                 {"rateLimits": {"primary": {"usedPercent": None, "resetsAt": "later"}}}):
        assert gpt_plan.parse(junk, now=T0) == {}, junk


def test_window_names():
    assert gpt_plan.window_name(300) == "five_hour" and gpt_plan.window_name(10080) == "seven_day"
    assert gpt_plan.window_name("300") == "five_hour" and gpt_plan.window_name(60) == "60m"
    assert gpt_plan.window_name(None) == "other" and gpt_plan.window_name("soon") == "other"
    assert gpt_plan.window_name(float("inf")) == "other"


# ------------------------------------------------------------------ the ledger and the dashboard's view
def test_view_has_the_claude_shape_and_no_number_without_a_reading():
    led = ClaudeLedger()
    none = {"pct": None, "resets_at": None}
    assert led.gpt_plan_view(T0) == {"seen_at": None, "status": "", "limited_until": 0.0,
                                     "windows": {"five_hour": none, "seven_day": none}}
    assert not led.note_gpt_plan({}) and not led.note_gpt_plan(gpt_plan.parse({"rateLimits": {}}))
    assert led.note_gpt_plan(gpt_plan.parse(_answer(), now=T0))
    v = led.gpt_plan_view(T0)
    assert v["seen_at"] == T0 and set(v) == set(led.plan_view(T0)) | {"limited_until"}
    assert v["windows"] == {"five_hour": {"pct": 37.0, "resets_at": T0 + 4000},
                            "seven_day": {"pct": 12.5, "resets_at": T0 + 400000}}


def test_a_window_past_its_reset_shows_no_percentage():
    led = ClaudeLedger()
    led.note_gpt_plan(gpt_plan.parse(_answer(), now=T0 + 3900))
    later = led.gpt_plan_view(T0 + 4001)["windows"]             # the 5-hour window has reset, the weekly one hasn't
    assert later["five_hour"] == {"pct": None, "resets_at": None} and later["seven_day"]["pct"] == 12.5
    led.note_gpt_plan(gpt_plan.parse(_answer(), now=T0 + 399999))
    assert led.gpt_plan_view(T0 + 399999.5)["windows"]["seven_day"]["pct"] == 12.5
    assert led.gpt_plan_view(T0 + 400001)["windows"]["seven_day"]["pct"] is None


def test_a_reading_an_hour_old_is_not_shown_as_the_use_now():
    """Readings can keep failing for days (offline, a Codex update): the weekly number stayed up until its reset."""
    led = ClaudeLedger()
    led.note_gpt_plan(gpt_plan.parse(_answer(), now=T0))
    assert led.gpt_plan_view(T0 + 3500)["windows"]["seven_day"]["pct"] == 12.5
    v = led.gpt_plan_view(T0 + 3601)
    assert v["windows"] == {"five_hour": NONE, "seven_day": NONE} and v["seen_at"] == T0, "the meter still says from when"
    led.note_gpt_plan(gpt_plan.parse(_answer(), now=T0 + 3700))
    assert led.gpt_plan_view(T0 + 3701)["windows"]["seven_day"]["pct"] == 12.5
    undated = gpt_plan.parse({"rateLimits": {"primary": {"usedPercent": 9, "windowDurationMins": 300}}}, now=T0)
    led.note_gpt_plan(undated)                                  # no reset time: nobody can say it still holds
    assert led.gpt_plan_view(T0)["windows"]["five_hour"]["pct"] is None


def test_the_limit_shows_even_without_a_reading(monkeypatch):
    monkeypatch.setattr(codex_login, "_limited_until", time.time() + 900)
    v = ClaudeLedger().gpt_plan_view()
    assert v["status"] == "rejected" and v["limited_until"] > time.time() and v["windows"]["five_hour"]["pct"] is None


def test_the_reading_is_shared_shown_in_settings_and_survives_a_restart(tmp_path):
    async def go():
        now = time.time()
        led = ClaudeLedger()
        org = Org(make_cfg(tmp_path / "a"), ledger=led)
        other = Org(make_cfg(tmp_path / "b"), ledger=led)        # a second business on the same ChatGPT account
        await org.start(load=False)
        await other.start(load=False)
        told = []
        other.bus.listeners.append(lambda kind, data: told.append(data) if kind == "settings" else None)
        answer = _answer(five=44)
        answer["rateLimitsByLimitId"]["codex"]["primary"]["resetsAt"] = now + 600
        org.note_gpt_plan(gpt_plan.parse(answer))
        assert other.settings()["gpt_plan"]["windows"]["five_hour"] == {"pct": 44.0, "resets_at": now + 600}
        assert told and told[-1]["gpt_plan"]["windows"]["five_hour"]["pct"] == 44.0
        await org.stop()
        await other.stop()
        saved = (org.meta / "state.json").read_text(encoding="utf-8")
        assert "acct-made-up" not in saved and '"gpt_plan"' in saved
        org2 = Org(make_cfg(tmp_path / "a"))                     # a fresh ledger: the reading comes back from disk
        await org2.start()
        assert org2.settings()["gpt_plan"]["windows"]["five_hour"] == {"pct": 44.0, "resets_at": now + 600}
        org2.ledger.merge_saved_gpt_plan({"seen_at": 5, "windows": {"five_hour": {"pct": 1.0, "resets_at": now + 600}}})
        assert org2.settings()["gpt_plan"]["windows"]["five_hour"]["pct"] == 44.0, "an older saved reading doesn't win"
        await org2.stop()
    run(go())


# ------------------------------------------------------------------ damaged values: never an error, never on the meter
NONE = {"pct": None, "resets_at": None}


def _plan(**five):
    return {"seen_at": T0, "windows": {"five_hour": {"pct": 44.0, "resets_at": T0 + 600, **five},
                                       "seven_day": {"pct": 12.5, "resets_at": T0 + 9000}}}


def test_a_damaged_saved_reading_is_left_out_and_the_view_never_raises():
    good = {"pct": 44.0, "resets_at": T0 + 600}
    for bad in (None, [], "soon", 7, {"seen_at": T0}, {"seen_at": T0, "windows": [good]}, {"seen_at": T0, "windows": "all"},
                {"seen_at": T0, "windows": {"five_hour": "44%", "seven_day": [good], 5: good}}):
        led = ClaudeLedger()
        led.merge_saved_gpt_plan(bad)
        assert led.gpt_plan == {} and not led.note_gpt_plan(bad), bad
        led.gpt_plan = bad                           # however it got there: every dashboard load reads the view
        assert led.gpt_plan_view(T0)["windows"] == {"five_hour": NONE, "seven_day": NONE}, bad
    for when in ("last night", None, [T0], float("nan"), -1, True):      # a saved reading nobody can date is never the newest
        led = ClaudeLedger()
        led.merge_saved_gpt_plan({**_plan(), "seen_at": when})
        assert led.gpt_plan == {}, when
        led.gpt_plan = {**_plan(), "seen_at": when}
        assert led.gpt_plan_view(T0)["seen_at"] is None, when
        assert led.note_gpt_plan({**_plan(), "seen_at": when})               # a new reading is dated now instead
        assert abs(led.gpt_plan["seen_at"] - time.time()) < 60
    led = ClaudeLedger()
    led.merge_saved_gpt_plan({**_plan(), "seen_at": T0 * 1000})          # milliseconds, as a browser counts
    assert led.gpt_plan_view(T0)["seen_at"] == T0


def test_a_bad_percentage_or_reset_time_drops_only_its_own_window():
    takes = (ClaudeLedger.merge_saved_gpt_plan, ClaudeLedger.note_gpt_plan)
    for pct in (float("nan"), float("inf"), -float("inf"), -0.1, 100.5, 250, "44", None, True, [44], 10 ** 400):
        for take in takes:
            led = ClaudeLedger()
            take(led, _plan(pct=pct))
            v = led.gpt_plan_view(T0)
            assert v["windows"]["five_hour"] == NONE and v["windows"]["seven_day"]["pct"] == 12.5, pct
            json.dumps(v, allow_nan=False)           # nothing the browser can't read
    for pct in (0, 100, 99.96):
        led = ClaudeLedger()
        led.note_gpt_plan(_plan(pct=pct))
        assert led.gpt_plan_view(T0)["windows"]["five_hour"]["pct"] == round(pct, 1)
    for at in ("soon", float("nan"), float("inf"), -5, 0, None, True, [T0], 1e18, 10 ** 400):   # nobody can say it still holds
        for take in takes:
            led = ClaudeLedger()
            take(led, _plan(resets_at=at))
            v = led.gpt_plan_view(T0)
            assert v["windows"]["five_hour"] == NONE and v["windows"]["seven_day"]["pct"] == 12.5, at
            json.dumps(led.gpt_plan, allow_nan=False)                    # ...and it's saved without it
    for take in takes:
        led = ClaudeLedger()
        take(led, _plan(resets_at=(T0 + 600) * 1000))                    # milliseconds: the same moment, not the year 59000
        assert led.gpt_plan_view(T0)["windows"]["five_hour"] == {"pct": 44.0, "resets_at": T0 + 600}
        assert led.gpt_plan_view(T0 + 601)["windows"]["five_hour"] == NONE


def test_codex_reporting_nonsense_is_not_a_reading():
    def answer(**primary):
        got = _answer()
        got["rateLimitsByLimitId"]["codex"]["primary"].update(primary)
        return got
    for pct in (float("nan"), float("inf"), -3, 250, "37"):
        assert list(gpt_plan.parse(answer(usedPercent=pct), now=T0)["windows"]) == ["seven_day"], pct
    assert gpt_plan.parse(answer(resetsAt=(T0 + 4000) * 1000), now=T0)["windows"]["five_hour"]["resets_at"] == T0 + 4000
    undated = gpt_plan.parse(answer(resetsAt="soon"), now=T0)["windows"]["five_hour"]
    assert undated == {"pct": 37.0, "resets_at": None, "minutes": 300}
    assert gpt_plan.parse(json.loads('{"rateLimits": {"primary": {"usedPercent": NaN, "windowDurationMins": 300}}}')) == {}


def test_workforce_starts_with_a_damaged_reading_in_its_saved_state(tmp_path):
    async def go():
        org = Org(make_cfg(tmp_path))
        await org.start(load=False)
        await org.stop()
        path = org.meta / "state.json"
        half = {"five_hour": {"pct": float("nan"), "resets_at": "soon"},
                "seven_day": {"pct": 12.5, "resets_at": (time.time() + 900) * 1000}}
        for bad in ([], "soon", {"seen_at": "last night", "windows": {"five_hour": "44%"}}, {"seen_at": T0, "windows": []},
                    {"seen_at": time.time(), "windows": half}):
            state = json.loads(path.read_text(encoding="utf-8"))
            state["settings"]["gpt_plan"] = bad
            path.write_text(json.dumps(state), encoding="utf-8")
            again = Org(make_cfg(tmp_path))
            await again.start()
            shown = again.settings()["gpt_plan"]
            json.dumps(shown, allow_nan=False)
            assert shown["windows"]["five_hour"] == NONE, bad
            assert shown["windows"]["seven_day"]["pct"] == (12.5 if "seven_day" in str(bad) else None), "what is sound is kept"
            await again.stop()
    run(go())


def test_no_meter_while_gpt_is_off_in_demo_mode_or_codex_is_signed_out(tmp_path, monkeypatch, codex_login_on):
    assert Org(make_cfg(tmp_path / "demo")).settings()["gpt_plan"]["on"] is False
    cfg = _cfg(tmp_path, monkeypatch)
    org = Org(cfg)
    org.ledger.note_gpt_plan(gpt_plan.parse(_answer()))
    assert org.settings()["gpt_plan"]["on"] is True, "Codex is there and hasn't said yet whether it's signed in"
    assert codex_login.login_status(cfg)["loggedIn"] and org.settings()["gpt_plan"]["on"] is True
    monkeypatch.setattr(codex_login, "status_for", lambda *a, **k: False)
    codex_login.login_status(cfg, fresh=True)        # signed out since: a reading saved before says nothing about now
    assert org.settings()["gpt_plan"]["on"] is False
    codex_login._status_cache.clear()
    cfg["codex"]["enabled"] = False
    assert org.settings()["gpt_plan"]["on"] is False


# ------------------------------------------------------------------ when a reading is taken
def test_after_step_waits_a_few_minutes_between_readings_but_not_at_the_limit(tmp_path, monkeypatch):
    org = Org(make_cfg(tmp_path, mock=False))
    started, now = [], [T0]
    monkeypatch.setattr(gpt_plan, "start", started.append)
    monkeypatch.setattr(gpt_plan, "clock", lambda: now[0])
    gpt_plan.after_step(org)
    gpt_plan.after_step(org)
    now[0] += gpt_plan.EVERY_S - 1
    gpt_plan.after_step(org)
    assert len(started) == 1
    gpt_plan.after_step(org, limit=True)                 # the plan's limit was hit: the meter is wrong now
    gpt_plan.after_step(org, limit=True)                 # ...but each of the staff it stopped doesn't ask again
    now[0] += 29
    gpt_plan.after_step(org, limit=True)
    assert len(started) == 2
    now[0] += 1
    gpt_plan.after_step(org, limit=True)                 # half a minute on, a limit is news again
    assert len(started) == 3
    now[0] += gpt_plan.EVERY_S - 1
    gpt_plan.after_step(org)                             # a reading at the limit counts towards the few minutes too
    assert len(started) == 3
    now[0] += 1
    gpt_plan.after_step(org)
    assert len(started) == 4
    assert gpt_plan.AT_LIMIT_S < gpt_plan.EVERY_S < gpt_plan.PERIOD_S
    assert gpt_plan.TIMEOUT_S < codex_login.START_HOLD_S, "a Codex that never answers is given up on before the others start"


def test_a_reading_every_ten_minutes_while_workforce_runs_and_none_once_it_closes(tmp_path, monkeypatch):
    org = Org(make_cfg(tmp_path, mock=False))
    demo = Org(make_cfg(tmp_path / "demo"))
    started, now = [], [T0]
    monkeypatch.setattr(gpt_plan, "start", started.append)
    monkeypatch.setattr(gpt_plan, "clock", lambda: now[0])
    monkeypatch.setattr(gpt_plan, "TICK_S", 0.01)

    async def go():
        gpt_plan.after_step(org)                         # the one at start-up
        gpt_plan.keep_reading(lambda: org)
        ticker = gpt_plan._ticker
        gpt_plan.keep_reading(lambda: org)               # asked twice: still one timer
        assert gpt_plan._ticker is ticker and not ticker.done()
        now[0] += gpt_plan.PERIOD_S - 1
        await asyncio.sleep(0.2)
        assert len(started) == 1, "not before the 10 minutes are up"
        now[0] += 1
        assert await wait_for(lambda: len(started) == 2)
        await asyncio.sleep(0.2)
        assert started == [org, org], "one reading, not one each time the timer looks"
        now[0] += gpt_plan.EVERY_S
        gpt_plan.after_step(org)                         # a GPT step's reading
        now[0] += gpt_plan.PERIOD_S - 1
        await asyncio.sleep(0.2)
        assert len(started) == 3, "the 10 minutes count from the last reading, whoever asked for it"
        gpt_plan.stop()                                  # Workforce closes
        now[0] += 3 * gpt_plan.PERIOD_S
        await asyncio.sleep(0.2)
        assert len(started) == 3 and ticker.cancelled() and gpt_plan._ticker is None
        gpt_plan.keep_reading(lambda: demo)              # demo mode: the timer has nothing to do
        gpt_plan.stop()
        gpt_plan.keep_reading(lambda: 1 / 0)             # no business open just now: the timer carries on
        await asyncio.sleep(0.2)
        assert len(started) == 3 and not gpt_plan._ticker.done()
        gpt_plan.stop()
    run(go())


def test_closing_workforce_stops_the_readings(tmp_path, monkeypatch):
    stopped = []
    monkeypatch.setattr(gpt_plan, "stop", lambda: stopped.append(1))
    with TestClient(create_app(make_cfg(tmp_path))):
        assert not stopped
    assert stopped == [1]


def test_after_step_does_nothing_in_demo_mode_or_with_gpt_off_and_never_raises(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(gpt_plan, "start", started.append)
    gpt_plan.after_step(Org(make_cfg(tmp_path / "demo")))                 # demo mode
    off = make_cfg(tmp_path / "off", mock=False)
    off["codex"]["enabled"] = False
    gpt_plan.after_step(Org(off), limit=True)
    assert not started

    def boom(org):
        raise RuntimeError("no event loop here")
    monkeypatch.setattr(gpt_plan, "start", boom)
    org = Org(make_cfg(tmp_path / "on", mock=False))
    gpt_plan.after_step(org)                                              # nothing comes out of it
    monkeypatch.setattr(gpt_plan, "start", started.append)
    gpt_plan.after_step(org)                                              # and a start that failed doesn't count as one
    assert started == [org]
    monkeypatch.setattr(gpt_plan, "start", REAL_START)
    monkeypatch.setattr(gpt_plan, "_last", 0.0)
    gpt_plan.after_step(org)                                              # the real one, outside an event loop
    assert gpt_plan._last == 0.0 and not gpt_plan._tasks


def test_after_a_gpt_step_the_reading_reaches_every_dashboard(tmp_path, monkeypatch, codex_login_on):
    async def go():
        monkeypatch.setattr(gpt_plan, "start", REAL_START)
        org = Org(_cfg(tmp_path, monkeypatch))
        gpt_plan.after_step(org)                             # comes back at once: the asking happens in the background
        assert org.settings()["gpt_plan"]["windows"]["five_hour"]["pct"] is None and len(gpt_plan._tasks) == 1
        assert await wait_for(lambda: org.ledger.gpt_plan)
        st = org.settings()["gpt_plan"]
        assert st["windows"]["five_hour"]["pct"] == 37.0 and st["windows"]["seven_day"]["pct"] == 12.5
        assert st["windows"]["five_hour"]["resets_at"] > time.time() and st["seen_at"]
        assert await wait_for(lambda: not gpt_plan._tasks)
        gpt_plan.after_step(org)                             # within the few minutes: Codex isn't started again
        await asyncio.sleep(0.2)
        assert await asyncio.to_thread(_ended) and len(_calls(tmp_path)) == 1
    run(go())


def test_a_gpt_brain_step_asks_for_a_reading_and_a_hit_limit_asks_at_once(tmp_path, monkeypatch, codex_login_on):
    cfg = brain_cfg(tmp_path, monkeypatch)
    asked = []
    monkeypatch.setattr(gpt_plan, "after_step", lambda org, limit=False: asked.append((org, limit)))
    org = SimpleNamespace(local_only=False)
    rt = SimpleNamespace(org=org, agent=SimpleNamespace(activity=""), touch=lambda: None, attach_process=lambda p: None,
                         _proc=None)
    brain = codex_login.CodexLoginProvider(cfg["tiers"]["gpt_senior"], cfg, rt)
    run(brain.chat("You are Sam.", [{"role": "user", "content": "go"}], TOOLS))
    assert asked and all(a == (org, False) for a in asked)
    monkeypatch.setenv("FAKE_CODEX_MODE", "limit")
    with pytest.raises(codex_login.GPTLimit):
        run(brain.chat("You are Sam.", [{"role": "user", "content": "go"}], TOOLS))
    assert asked[-1] == (org, True)


def test_a_reading_is_taken_when_workforce_starts_but_not_in_demo_mode(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(gpt_plan, "start", started.append)

    async def go(cfg):
        app = create_app(cfg)

        async def broken():
            raise RuntimeError("no network")
        monkeypatch.setattr(app.state.companies.compute, "refresh", broken)     # the rest of start-up stops here
        app.state.on_start()
        await wait_for(lambda: started, timeout=1.0)
        return gpt_plan._ticker
    assert run(go(make_cfg(tmp_path / "demo"))) is None and not started      # no reading and no 10-minute timer
    assert run(go(make_cfg(tmp_path / "real", mock=False))) is not None
    assert len(started) == 1


def test_no_reading_while_codex_is_signed_out(tmp_path, monkeypatch):
    async def go():
        org = Org(_cfg(tmp_path, monkeypatch))               # status_for says signed out (conftest)
        told = []
        org.bus.listeners.append(lambda kind, data: told.append(data) if kind == "settings" else None)
        assert await gpt_plan.read(org) is False
        assert not _calls(tmp_path) and not org.ledger.gpt_plan
        assert told and told[-1]["gpt_plan"]["on"] is False, "the dashboards hear, so a meter that is up goes"
    run(go())


def test_a_reading_waits_off_the_event_loop_in_threads_that_closing_never_waits_for(tmp_path, monkeypatch, codex_login_on):
    async def go():
        org = Org(_cfg(tmp_path, monkeypatch))
        loop, seen = asyncio.get_running_loop(), []

        def waits(name, result):
            def call(*args):
                turned = threading.Event()
                loop.call_soon_threadsafe(turned.set)        # only happens if the event loop goes on turning meanwhile
                seen.append((name, threading.current_thread(), turned.wait(3)))
                return result
            return call
        monkeypatch.setattr(codex_login, "login_status", waits("status", {"loggedIn": True, "path": "codex"}))
        monkeypatch.setattr(gpt_plan, "fetch", waits("fetch", _answer()))
        assert await gpt_plan.read(org) is True
        assert [name for name, _, _ in seen] == ["status", "fetch"]
        for name, thread, turned in seen:
            assert turned and thread is not threading.main_thread(), f"{name} held the event loop up"
            assert thread.daemon, f"closing Workforce would wait for {name} (asyncio waits for its own threads)"
    run(go())


def test_a_reading_holds_other_codex_starts_back_until_it_is_answered(tmp_path, monkeypatch, codex_login_on):
    async def go():
        org = Org(_cfg(tmp_path, monkeypatch, mode="silent"))        # it starts, then never answers
        async with codex_login.start_turn():                         # another Codex is starting: the reading waits
            reading = asyncio.ensure_future(gpt_plan.read(org))
            await asyncio.sleep(1.0)
            assert not gpt_plan._procs and not _calls(tmp_path)
        assert await wait_for(lambda: _calls(tmp_path))              # now it's up, has said hello and looks up the limits

        async def step():
            async with codex_login.start_turn():
                pass
        with pytest.raises(asyncio.TimeoutError):                    # ...for which it may renew the sign-in: nobody else yet
            await asyncio.wait_for(step(), 1.0)
        assert not reading.done()
        gpt_plan._tasks.add(reading)
        t0 = time.monotonic()
        gpt_plan.stop()                                              # Workforce closes with the reading still out
        assert time.monotonic() - t0 < gpt_plan.STOP_S + 1.5
        assert (await asyncio.gather(reading, return_exceptions=True))[0].__class__ is asyncio.CancelledError
        assert await asyncio.to_thread(_ended, 5), "its Codex was ended, not left to its 15 seconds"
        assert not _alive(_calls(tmp_path)[0]["kid"])
        await asyncio.wait_for(step(), 2.0)                          # and with it gone, the next may start
        gpt_plan._tasks.discard(reading)
    run(go())


def test_a_reading_that_goes_wrong_is_never_an_error(tmp_path, monkeypatch):
    async def go():
        errors = []
        asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: errors.append(ctx))

        async def boom(org):
            raise RuntimeError("Codex fell over")
        monkeypatch.setattr(gpt_plan, "read", boom)
        REAL_START(Org(make_cfg(tmp_path, mock=False)))
        assert len(gpt_plan._tasks) == 1, "kept hold of until it's done: asyncio doesn't"
        assert await wait_for(lambda: not gpt_plan._tasks)
        gc.collect()
        await asyncio.sleep(0.05)
        assert not errors
    run(go())


# ------------------------------------------------------------------ asking Codex
def test_fetch_skips_other_news_and_keeps_api_keys_from_codex(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "made-up-key")
    cfg = _cfg(tmp_path, monkeypatch)
    got = gpt_plan.fetch(cfg)
    assert got["rateLimits"]["primary"]["usedPercent"] == 37
    assert set(gpt_plan.parse(got)["windows"]) == {"five_hour", "seven_day"}
    assert _ended()
    call, = _calls(tmp_path)
    assert call["argv"] == ["app-server"] and call["keys"] == []
    assert call["asked"] == ["initialize", "initialized", "account/rateLimits/read"]
    assert call["closed"] and "cut_off" not in call, "its input stayed open until the answer, then closed so it stops by itself"


def test_fetch_gives_up_on_a_codex_that_never_answers_and_ends_it(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch, mode="silent")
    killed = []
    real = gpt_plan.kill_tree
    monkeypatch.setattr(gpt_plan, "kill_tree", lambda p: (killed.append(p), real(p)))
    t0 = time.monotonic()
    assert gpt_plan.fetch(cfg, timeout=1.5) is None
    # the read only ends when everything holding the program's output is gone: far sooner than its 60 s sleep
    assert 1.4 < time.monotonic() - t0 < 20 and killed and _ended() and killed[0].poll() is not None
    call, = _calls(tmp_path)
    assert call["asked"][-1] == "account/rateLimits/read"
    assert not _alive(call["kid"]), "the program it had started is ended with it"


def test_fetch_comes_back_with_the_answer_and_a_codex_that_stays_open_is_ended_behind_it(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch, mode="lingers")
    monkeypatch.setattr(gpt_plan, "GRACE_S", 0.5)
    killed = []
    real = gpt_plan.kill_tree
    monkeypatch.setattr(gpt_plan, "kill_tree", lambda p: (killed.append(p), real(p)))
    t0 = time.monotonic()
    got = gpt_plan.fetch(cfg)
    assert got["rateLimits"]["primary"]["usedPercent"] == 37 and time.monotonic() - t0 < 10
    assert not killed, "nothing waited for it to stop: it had 60 s to go"
    assert _ended(10) and len(killed) == 1 and killed[0].poll() is not None


def test_fetch_survives_a_codex_that_stops_early_refuses_or_is_missing(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path, monkeypatch, mode="exit")
    assert gpt_plan.fetch(cfg) is None and len(_calls(tmp_path)) == 1
    monkeypatch.setenv("FAKE_PLAN_MODE", "refused")
    assert gpt_plan.fetch(cfg) is None and _ended() and len(_calls(tmp_path)) == 2
    cfg["detected_agents"]["codex"] = str(tmp_path / "gone" / "codex")
    assert gpt_plan.fetch(cfg) is None
    cfg["detected_agents"]["codex"] = None
    assert gpt_plan.fetch(cfg) is None and len(_calls(tmp_path)) == 2
    assert _ended()


# ------------------------------------------------------------------ what the dashboard shows (app.js, run in Node)
NOON = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0).timestamp()


def _meters(settings, now=NOON, extra="0"):
    """Both plan meters for these settings at `now`, drawn as the once-a-minute timer draws them: {selector: element}."""
    if not shutil.which("node"):
        pytest.skip("needs Node.js")
    start, end = JS.index("const hhmm = "), JS.index("\nfunction renderSettings(")
    fmt = next(line for line in JS.splitlines() if line.startswith("const fmtTok = "))
    src = (f"const els = {{}}, $ = (s) => (els[s] = els[s] || {{}}), S = {{ settings: {json.dumps(settings)} }};\n{fmt}\n"
           f"{JS[start:end]}\nDate.now = () => {now} * 1000;\nrenderMeters();\n"
           f"console.log(JSON.stringify({{ ...els, extra: {extra} }}))")
    r = subprocess.run(["node", "-"], input=src.encode(), capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr.decode()
    return json.loads(r.stdout)


def _win(w, now=NOON):
    return {"pct": w[0], "resets_at": now + w[1]} if w else {"pct": None, "resets_at": None}


def _gpt(five=None, week=None, extra="0", **plan):
    """The ChatGPT meter for a reading of (percent, seconds until it resets) per window."""
    plan = {"on": True, "seen_at": NOON - 60, "status": "", "limited_until": 0,
            "windows": {"five_hour": _win(five), "seven_day": _win(week)}, **plan}
    out = _meters({"gpt_plan": plan}, extra=extra)
    return {**out["#gptPlanMeter"], "extra": out["extra"]}


def test_at_the_limit_the_meter_says_so_and_when_gpt_is_back_until_the_limit_ends():
    m = _gpt(seen_at=None, status="rejected", limited_until=NOON + 900, extra=f"hhmm({NOON + 900})")
    assert not m["hidden"] and "alert" in m["className"]
    assert "limit reached" in m["innerHTML"] and f"GPT is back around {m['extra']}" in m["innerHTML"], "words, not only a colour"
    over = _gpt(five=(40, 3600), status="rejected", limited_until=NOON - 1)      # no news came, but the clock says it's over
    assert "alert" not in over["className"] and "limit reached" not in over["innerHTML"] and "<b>40%</b>" in over["innerHTML"]
    assert _gpt(seen_at=None, status="rejected", limited_until=NOON - 1)["hidden"]


def test_the_meter_turns_red_by_the_number_it_shows():
    m = _gpt(five=(89.5, 3600), week=(12, 9000))
    assert "<b>90%</b>" in m["innerHTML"] and "alert" in m["className"]
    m = _gpt(five=(89.4, 3600), week=(12, 9000))
    assert "<b>89%</b>" in m["innerHTML"] and "alert" not in m["className"]
    m = _gpt(five=(10, 3600), week=(89.6, 9000))
    assert "week 90%" in m["innerHTML"] and "alert" in m["className"]


def test_the_last_reading_has_its_day_when_that_isnt_today():
    m = _gpt(five=(40, 3600), seen_at=NOON - 60, extra=f"hhmm({NOON - 60})")
    assert f"Last reading {m['extra']}." in m["title"]
    m = _gpt(five=(40, 3600), seen_at=NOON - 2 * 86400, extra=f"[hhmm({NOON - 2 * 86400}), dayHhmm({NOON - 2 * 86400})]")
    time_only, with_day = m["extra"]
    assert with_day != time_only and f"Last reading {with_day}." in m["title"]
    assert "Updated every 10 minutes, and right after a GPT step or a hit limit." in m["title"]


def test_no_meter_with_gpt_off_or_codex_signed_out_whatever_was_saved():
    assert _gpt(five=(40, 3600), week=(12, 9000), on=False)["hidden"]
    assert _gpt(seen_at=None, status="rejected", limited_until=NOON + 900, on=False)["hidden"]
    assert not _gpt(five=(40, 3600), week=(12, 9000))["hidden"]
    assert _gpt(seen_at=None)["hidden"], "nothing to show yet"



def test_a_percentage_is_gone_once_its_reset_time_has_passed_without_news_from_the_server():
    m = _gpt(five=(40, -1), week=(12, 9000))
    assert "40%" not in m["innerHTML"] and "ChatGPT 5h <b>?</b>" in m["innerHTML"] and "week 12%" in m["innerHTML"]
    assert "40%" not in m["title"] and "5-hour window: no current reading." in m["title"]
    m = _gpt(five=(95, -1), week=(97, -1))
    assert "no current reading" in m["innerHTML"] and "%" not in m["innerHTML"] and "alert" not in m["className"]
    claude = {"seen_at": NOON - 60, "status": "", "windows": {"five_hour": _win((95, -1)), "seven_day": _win((12, 9000))}}
    m = _meters({"claude_via": "login", "claude_plan": claude})["#planMeter"]         # the Claude meter goes by the same rule
    assert "Plan 5h <b>?</b>" in m["innerHTML"] and "95%" not in m["innerHTML"] and "alert" not in m["className"]
    claude["windows"]["five_hour"] = _win((95, 600))
    m = _meters({"claude_via": "login", "claude_plan": claude})["#planMeter"]
    assert "Plan 5h <b>95%</b>" in m["innerHTML"] and "alert" in m["className"]
    assert "setInterval(renderMeters, 60000)" in JS, "drawn again every minute, or the clock is never looked at"


def test_cache_tooltip_names_the_recorded_day():
    usage = {"day": "2025-01-02", "tokens": 120, "cached_input_tokens": 80}
    title = _meters({"gpt_plan": {"on": True}, "gpt_usage": usage})["#gptPlanMeter"]["title"]
    assert "2025-01-02" in title and "80 cached" in title and "120 tokens" in title
