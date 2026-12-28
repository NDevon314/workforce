"""Phone notifications: Web Push subscriptions, a push on each new question to the boss, and a quiet fallback
when the optional pywebpush package isn't installed."""
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import push
from workforce.models import Question
from workforce.org import Org
from workforce.server import create_app

REPO = Path(__file__).resolve().parent.parent
PHONE = ("192.168.1.20", 50000)


def _sub(n=1):
    return {"endpoint": f"https://push.example.com/send/device-{n}", "keys": {"p256dh": "BPk-test-p256dh", "auth": "a-test"}}


def _app(tmp_path):
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")
    return create_app(cfg)


@pytest.fixture
def can_push(monkeypatch):
    monkeypatch.setattr(push, "available", lambda: True)


def _fake_sender(sent):
    """Records (subscription, payload) instead of calling a real push service."""
    def sender(subscription, data, key_file, claims, ttl, urgency):
        assert os.path.isfile(key_file) and claims["sub"]
        sent.append((subscription, json.loads(data)))
    return sender


def test_subscribe_and_unsubscribe(tmp_path, can_push):
    with TestClient(_app(tmp_path)) as c:
        st = c.get("/api/push/status", params={"device_id": "device-aaaa1111"}).json()
        assert st["available"] and st["devices"] == 0 and not st["this_device"]
        assert len(st["public_key"]) == 87                 # base64url of a 65-byte P-256 point
        r = c.post("/api/push/subscribe", json={"device_id": "device-aaaa1111", "subscription": _sub(1), "label": "Android"})
        assert r.status_code == 200 and r.json() == {"ok": True, "devices": 1}
        # The same device subscribing again replaces its old entry; a second device is kept separately.
        c.post("/api/push/subscribe", json={"device_id": "device-aaaa1111", "subscription": _sub(2)})
        c.post("/api/push/subscribe", json={"device_id": "device-bbbb2222", "subscription": _sub(3)})
        devs = push.PushStore().devices()
        assert set(devs) == {"device-aaaa1111", "device-bbbb2222"}
        assert devs["device-aaaa1111"]["subscription"]["endpoint"].endswith("device-2")
        assert devs["device-aaaa1111"]["session"] == "local"
        assert c.get("/api/push/status", params={"device_id": "device-aaaa1111"}).json()["this_device"]
        # Bad input is refused.
        assert c.post("/api/push/subscribe", json={"device_id": "x", "subscription": _sub()}).status_code == 400
        bad = {"endpoint": "http://insecure.example.com/x", "keys": {"p256dh": "k", "auth": "a"}}
        assert c.post("/api/push/subscribe", json={"device_id": "device-cccc3333", "subscription": bad}).status_code == 400
        assert c.post("/api/push/subscribe", json={"device_id": "device-cccc3333",
                                                   "subscription": {"endpoint": "https://p.example.com/1"}}).status_code == 400
        # Unsubscribe by device, or by the browser's endpoint.
        assert c.post("/api/push/unsubscribe", json={"device_id": "device-aaaa1111"}).json()["removed"]
        assert c.post("/api/push/unsubscribe", json={"endpoint": _sub(3)["endpoint"]}).json()["removed"]
        assert not c.post("/api/push/unsubscribe", json={"device_id": "device-aaaa1111"}).json()["removed"]
        assert push.PushStore().count() == 0
        # Another website open in the browser can't subscribe or unsubscribe.
        evil = {"Origin": "https://evil.example.com"}
        assert c.post("/api/push/subscribe", json={"device_id": "device-dddd4444", "subscription": _sub()},
                      headers=evil).status_code == 403


def test_subscriptions_need_sign_in_and_end_with_the_session(tmp_path, can_push):
    app = _app(tmp_path)
    with TestClient(app) as pc:
        phone = TestClient(app, client=PHONE)
        assert phone.post("/api/push/subscribe", json={"device_id": "phone-1234abcd", "subscription": _sub()}).status_code == 401
        pc.post("/api/auth/password", json={"password": "correct horse"})
        assert phone.post("/api/auth/login", json={"password": "correct horse"}).status_code == 200
        assert phone.post("/api/push/subscribe", json={"device_id": "phone-1234abcd", "subscription": _sub()}).json()["ok"]
        hub = app.state.push
        sent = []
        hub.sender, hub.inline = _fake_sender(sent), True
        assert hub.deliver({"title": "t"}) == 1
        phone.post("/api/auth/logout", json={})            # signing out stops pushes to that phone
        assert hub.deliver({"title": "t"}) == 0 and push.PushStore().count() == 0


def test_a_new_question_to_the_boss_is_pushed(tmp_path, can_push):
    async def go():
        org = Org(make_cfg(tmp_path), company_id="acme", company_name="Acme")
        await org.start(load=False)
        hub, sent = push.PushHub({}), []
        hub.sender, hub.inline = _fake_sender(sent), True
        hub.attach(org)
        hub.store.add("device-aaaa1111", _sub())
        zoe = org.comms_agent()
        org.report_to_boss(zoe.id, "Which logo?\nA) The blue one\nB) The green one (recommended)\nC) Neither", needs_reply=True)
        assert len(sent) == 1
        sub, p = sent[0]
        assert sub["endpoint"] == _sub()["endpoint"]
        q = next(q for q in org.questions.values() if q.to_id == "human")
        assert p["data"] == {"kind": "question", "company": "acme", "qid": q.id,
                             "answers": ["A: The blue one", "B: The green one (recommended)"]}   # two buttons at most
        assert [a["action"] for a in p["actions"]] == ["a0", "a1"]
        assert "Which logo?" in p["body"] and "Acme" in p["title"] and p["tag"] == f"wf-q-acme-{q.id}"
        org.answer(q.id, by="human", answer=p["data"]["answers"][0])
        assert len(sent) == 1, "answering doesn't push again"
        # Questions between agents aren't pushed; alerts are (spaced out), budget alerts always.
        org.ask(zoe.id, "Internal question", to_id=org.top_leaders()[0].id)
        assert len(sent) == 1
        org._feed("alert", "Directive d1 has been open with nothing happening", from_id="system")
        org._feed("alert", "Another alert a second later", from_id="system")
        org._feed("alert", "BUDGET: daily Claude budget reached", from_id="system")
        kinds = [p["data"]["kind"] for _, p in sent[1:]]
        assert kinds == ["alert", "alert"] and "budget" in sent[-1][1]["title"]
        await org.stop()
    run(go())


def test_a_notification_button_answers_with_the_business_header(tmp_path):
    app = _app(tmp_path)
    with TestClient(app) as c:
        org = app.state.org
        q = Question("q_push1", org.comms_agent().id, "human", "Ship?\nA) Yes\nB) No")
        org.questions[q.id] = q
        p = push.question_payload(org, q.to_dict())
        r = c.post(f"/api/questions/{q.id}/answer", json={"answer": p["data"]["answers"][0]},
                   headers={"X-Company": p["data"]["company"]})
        assert r.status_code == 200 and q.status == "answered" and q.answer == "A: Yes"
        assert c.post(f"/api/questions/{q.id}/answer", json={"answer": "B: No"}).status_code == 400   # already answered


def test_dead_subscriptions_are_dropped_and_errors_stay_quiet(tmp_path, can_push, capsys):
    hub = push.PushHub({})
    hub.store.add("device-aaaa1111", _sub(1))
    hub.store.add("device-bbbb2222", _sub(2))

    class Gone(Exception):
        response = type("R", (), {"status_code": 410})()

    def sender(subscription, *a):
        if subscription["endpoint"].endswith("1"):
            raise Gone("push service said: gone " + subscription["endpoint"])
        raise RuntimeError("network down")
    hub.sender = sender
    assert hub.deliver({"title": "t"}) == 0
    devs = hub.store.devices()
    assert set(devs) == {"device-bbbb2222"} and devs["device-bbbb2222"]["last_error"] == "RuntimeError"
    out = capsys.readouterr()
    assert "push.example.com" not in out.out + out.err


def test_no_crash_without_pywebpush(tmp_path, monkeypatch):
    monkeypatch.setattr(push, "available", lambda: False)
    app = _app(tmp_path)
    with TestClient(app) as c:
        st = c.get("/api/push/status").json()
        assert st["available"] is False and "pip install" in st["reason"] and "public_key" not in st
        r = c.post("/api/push/subscribe", json={"device_id": "device-aaaa1111", "subscription": _sub()})
        assert r.status_code == 200 and r.json()["ok"] is False
        assert c.post("/api/push/test", json={}).json()["ok"] is False
        assert c.post("/api/push/unsubscribe", json={"device_id": "device-aaaa1111"}).status_code == 200
        hub = app.state.push
        hub.store.add("device-aaaa1111", _sub())            # e.g. saved before pywebpush was uninstalled
        called = []
        hub.sender, hub.inline = (lambda *a: called.append(a)), True
        org = app.state.org
        org.report_to_boss(org.comms_agent().id, "Go ahead?", needs_reply=True)
        assert called == [] and hub.deliver({"title": "t"}) == 0
        assert not push.vapid_path().exists(), "no key is made when push can't be sent"


def test_the_real_sender_is_only_imported_when_sending(monkeypatch):
    import builtins
    real_import = builtins.__import__

    def no_pywebpush(name, *a, **k):
        if name == "pywebpush":
            raise ImportError(name)
        return real_import(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no_pywebpush)
    with pytest.raises(ImportError):
        push.send_webpush(_sub(), "{}", "k.pem", {"sub": "mailto:x@example.com"}, 60, "high")


def test_vapid_keys_live_outside_the_repo(tmp_path):
    home = Path(os.path.expanduser("~")).resolve()
    key = push.vapid_public_key()
    p = push.vapid_path().resolve()
    assert p.is_file() and p.is_relative_to(home / ".workforce")
    assert not p.is_relative_to(REPO), "the private key must never be inside the repo"
    assert push.vapid_public_key() == key, "made once, then reused"
    import base64
    raw = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
    assert len(raw) == 65 and raw[0] == 4                  # an uncompressed P-256 public key
    if os.name != "nt":
        assert (p.stat().st_mode & 0o777) == 0o600
    assert push.devices_path().resolve().is_relative_to(home / ".workforce")
    # Nothing in the repo holds a key or a subscription file.
    assert not list(REPO.glob("**/push_vapid.pem")) and not list(REPO.glob("**/push_devices.json"))


def test_multi_item_questions_get_no_one_tap_answers():
    text = ("29 open site decisions. Reply with codes, e.g. '1A 2A 3B...'.\n1) Currency: A) USD (recommended: most buyers) B) CAD\n"
            "2) Turnaround: A) 5 business days (recommended) B) 10 days\n29) Type in: legal name, contact email")
    assert push.quick_answers(text) == [], "one tap would answer one item and close all 29"
    assert len(push.quick_answers("Book ready?\nA) Approve\nB) Redo p27")) == 2


def test_quick_answers_match_the_dashboard():
    assert push.quick_answers("Pick one:\nA) Ship it\nB) Wait") == [("A: Ship it", "A · Ship it"), ("B: Wait", "B · Wait")]
    assert push.quick_answers("Only one option:\nA) this") == []
    long = push.quick_answers("1. " + "x" * 60 + "\n2. short")
    assert long[0][1].endswith("…") and len(long[0][1]) < 45


def test_dashboard_has_the_toggle_and_guards_it():
    html = (REPO / "static" / "index.html").read_text(encoding="utf-8")
    assert "data-notify" in html and "/static/notify.js" in html
    app_js = (REPO / "static" / "app.js").read_text(encoding="utf-8")
    assert "if (window.wfNotify) window.wfNotify.event(ev)" in app_js
    sw = (REPO / "static" / "sw.js").read_text(encoding="utf-8")
    assert 'addEventListener("push"' in sw and 'addEventListener("notificationclick"' in sw and "X-Company" in sw


def _at(hour, minute=0):
    return time.mktime((2030, 3, 5, hour, minute, 0, 0, 0, -1))


@pytest.mark.parametrize("start, end, quiet, loud", [
    ("22:00", "08:00", [(22, 0), (23, 59), (0, 0), (7, 59)], [(8, 0), (12, 0), (21, 59)]),     # over midnight
    ("13:00", "14:00", [(13, 0), (13, 59)], [(12, 59), (14, 0), (0, 0)]),
    ("09:00", "09:00", [], [(9, 0), (21, 0)]),
    (1320, "soon", [(23, 0), (7, 0)], [(8, 30)]),     # an unquoted 22:00 in config.yaml, and one nobody can read
])
def test_quiet_hours(start, end, quiet, loud):
    cfg = {"push": {"quiet": True, "quiet_from": start, "quiet_to": end}}
    assert all(push.quiet_now(cfg, _at(*t)) for t in quiet)
    assert not any(push.quiet_now(cfg, _at(*t)) for t in loud)
    assert not any(push.quiet_now({"push": {**cfg["push"], "quiet": False}}, _at(*t)) for t in quiet)


def test_nothing_is_pushed_in_quiet_hours_and_one_summary_after(tmp_path, can_push):
    cfg = make_cfg(tmp_path)
    cfg["push"].update(quiet=True)
    sent, now = [], [_at(23)]

    async def go():
        org = Org(cfg)
        await org.start(load=False)
        hub = push.PushHub(cfg)
        hub.sender, hub.inline, hub.clock = _fake_sender(sent), True, lambda: now[0]
        hub.orgs = lambda: [org]
        hub.store.add("device-aaaa1111", _sub())
        hub.attach(org)
        for i in (1, 2):
            q = Question(id=f"q{i}", from_id=org.top_leaders()[0].id, to_id="human", text=f"Question {i}?")
            org.questions[q.id] = q
            org.bus.emit("question", q.to_dict())
        org.bus.emit("feed", {"kind": "alert", "text": "Daily budget reached."})
        hub.tick()
        assert not sent
        now[0] = _at(8, 1)
        hub.tick()
        hub.tick()
        assert [p["body"] for _, p in sent] == ["2 cards wait for you."]
        for q in org.questions.values():
            q.status = "answered"
        now[0] = _at(22, 30)
        hub.tick()
        now[0] = _at(9)
        hub.tick()
        assert len(sent) == 1, "nothing waits, so nothing is said"
        await org.stop()

    run(go())
