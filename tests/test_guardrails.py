"""Output guardrails: risky words in customer-facing files (trademarks, claims, personal data, placeholders)."""
import json

import pytest
from fastapi.testclient import TestClient

from conftest import make_cfg, run

from workforce import guardrails, prompts
from workforce.org import Org
from workforce.runtime import BaseRuntime
from workforce.server import create_app
from workforce.tools.base import ToolError
from workforce.tools.leadership import ask_boss
from workforce.tools.workspace import edit_file, write_file


@pytest.fixture(autouse=True)
def _no_runtimes(monkeypatch):
    monkeypatch.setattr(BaseRuntime, "start", lambda self: None)


def _team(tmp_path, name=""):
    org = Org(make_cfg(tmp_path), company_name=name)
    ceo = org.hire(kind="leader", tier=None, title="CEO", specialty="", parent_id=None, by="human")
    w = org.hire(kind="worker", tier=None, title="Copywriter", specialty="", parent_id=ceo.id, by="human")
    t = org.assign(by=ceo.id, assignee_id=w.id, title="Write the listing", instructions="Etsy listing for the book.")
    return org, ceo, w, t


def _rt(org, agent, task=None):
    rt = type("RT", (), {})()
    rt.org, rt.cfg, rt.agent, rt.current_task = org, org.cfg, agent, task
    return rt


def _hits(org, text, path="site/index.html"):
    return [(f["severity"], f["match"]) for f in guardrails.scan_text(org, path, text)]


# --------------------------------------------------------------------------- matching
def test_whole_words_and_case(tmp_path):
    org, *_ = _team(tmp_path)
    assert _hits(org, "A cat and a little caterpillar on a leaf.") == []
    assert _hits(org, "Disneyland-style fun, a scatter of cats") == []          # whole words only
    assert ("block", "paw patrol") in _hits(org, "Our paw patrol pups!")         # any case
    assert ("block", "Paw-Patrol") in _hits(org, "Paw-Patrol pals")
    assert ("block", "Caterpillar bulldozer") in _hits(org, "A big Caterpillar bulldozer")
    assert ("block", "CAT®") in _hits(org, "Draw a CAT® digger")
    assert _hits(org, "Kids marvel at the stars") == []
    assert ("block", "Marvel") in _hits(org, "Marvel heroes colouring")
    assert ("warn", "FDA approved") in _hits(org, "FDA approved crayons")      # the longer phrase wins
    assert ("warn", "Guaranteed") in _hits(org, "Guaranteed to delight")
    assert ("warn", "topaz") not in _hits(org, "a blue topaz gem") and ("warn", "Topaz") in _hits(org, "Faster than Topaz")


def test_personal_data_and_placeholders(tmp_path):
    org, *_ = _team(tmp_path)
    hits = _hits(org, "Call (555) 123-4567 or jo@gmail.com, 12 Oak Street.\n[PHONE NUMBER] TODO lorem ipsum XXX")
    assert {m for _, m in hits} >= {"(555) 123-4567", "jo@gmail.com", "12 Oak Street", "[PHONE NUMBER]", "TODO",
                                    "lorem ipsum", "XXX"}
    assert _hits(org, "1920x1080 at 3840 x 2160, v1.2.3, 2024-12-18, ISBN 978-0-306-40615-7, a todo list") == []
    assert _hits(org, "See the [FAQ](faq.html)") == []
    assert [m for _, m in _hits(org, "Visit 4 Elm Rd. today")] == ["4 Elm Rd."]
    assert _hits(org, "Includes 12 Lucky St Patrick's pages, 5 minutes away on the way") == []


def test_allow_list_business_name_and_own_contacts(tmp_path):
    org, *_ = _team(tmp_path, name="Topaz Upscaling")
    org.brain.append({"id": "bf1", "text": "Contact: hello@topazup.com or 555-987-6543", "status": "active"})
    assert _hits(org, "Topaz Upscaling: mail hello@topazup.com or call (555) 987-6543") == []
    assert [m for _, m in _hits(org, "or write to jo@gmail.com")] == ["jo@gmail.com"]
    guardrails.allow(org, "Paw Patrol")
    assert _hits(org, "Paw Patrol pups") == []
    assert ("block", "Bluey") in _hits(org, "Paw Patrol and Bluey")


def test_globs_and_code_files(tmp_path):
    g = guardrails.DEFAULT_GLOBS
    assert guardrails.path_matches("site/index.html", g) and guardrails.path_matches("storefront/about.md", g)
    assert guardrails.path_matches("listing.txt", g) and guardrails.path_matches("etsy/listing-2.md", g)
    assert guardrails.path_matches("anything/page.html", g)
    assert not guardrails.path_matches("README.md", g) and not guardrails.path_matches("notes/plan.md", g)
    assert not guardrails.path_matches("site/app.js", g) and not guardrails.path_matches("site/build.py", g)
    assert not guardrails.path_matches("site/node_modules/x/index.html", g)
    assert guardrails.path_matches("site/app.js", ["site/**/*.js"])            # only when a glob names it


# --------------------------------------------------------------------------- write_file / edit_file
def test_write_file_warn_note_and_block_refusal(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    rt = _rt(org, w, t)
    out = run(write_file(rt, {"path": "site/index.html", "content": "<p>Satisfaction guaranteed!</p>"}))
    assert "Guardrail notes" in out and "'Satisfaction guaranteed'" in out and (org.root / "site/index.html").exists()

    with pytest.raises(ToolError) as e:
        run(write_file(rt, {"path": "listing.md", "content": "Paw Patrol colouring book"}))
    assert "not written" in str(e.value) and "Paw Patrol" in str(e.value) and "guardrail_exception" in str(e.value)
    assert not (org.root / "listing.md").exists()

    assert "Guardrail" not in run(write_file(rt, {"path": "site/app.js", "content": "// Disney TODO"}))
    assert "Guardrail" not in run(write_file(rt, {"path": "notes/ideas.md", "content": "Paw Patrol is popular"}))

    guardrails.allow(org, "Paw Patrol")          # the boss allowed it (licensed)
    assert "Wrote" in run(write_file(rt, {"path": "listing.md", "content": "Paw Patrol colouring book"}))


def test_edit_file_only_answers_for_what_it_adds(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    rt = _rt(org, w, t)
    (org.root / "site").mkdir()
    (org.root / "site/index.html").write_text("<h1>Bluey book</h1><p>old</p>", encoding="utf-8")
    out = run(edit_file(rt, {"path": "site/index.html", "old_text": "old", "new_text": "new"}))
    assert out == "Edited site/index.html."
    with pytest.raises(ToolError):
        run(edit_file(rt, {"path": "site/index.html", "old_text": "new", "new_text": "LEGO bricks"}))
    assert "LEGO" not in (org.root / "site/index.html").read_text(encoding="utf-8")


def test_defaults_off_and_severity_change(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    rt = _rt(org, w, t)
    guardrails.set_defaults(org, False)
    assert _hits(org, "Disney TODO guaranteed") == []
    assert "Guardrail" not in run(write_file(rt, {"path": "site/a.html", "content": "Disney"}))
    guardrails.set_defaults(org, True)
    guardrails.update_rule(org, "Placeholders left in", severity="block")
    with pytest.raises(ToolError):
        run(write_file(rt, {"path": "site/b.html", "content": "Call [PHONE NUMBER]"}))
    guardrails.update_rule(org, "Placeholders left in", enabled=False)
    assert "Wrote" in run(write_file(rt, {"path": "site/b.html", "content": "Call [PHONE NUMBER]"}))
    assert ("block", "Disney") in _hits(org, "Disney")


# --------------------------------------------------------------------------- the done-check bounce
async def _started(tmp_path):
    org = Org(make_cfg(tmp_path))
    await org.start(load=False)
    ceo = org.top_leaders()[0]
    w = org.hire(kind="worker", tier="local", title="Copywriter", specialty="", parent_id=ceo.id, by="human")
    org.pause(w.id)
    return org, ceo, w


def _restart(org, w, t):
    w.queue.remove(t.id)
    org.start_task(t, w)


def test_blocked_words_it_added_send_the_task_back_once(tmp_path):
    async def go():
        org, ceo, w = await _started(tmp_path)
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Shop page", instructions="Write it",
                       done_checks=[{"exists": "storefront/about.md"}])
        org.start_task(t, w)
        await write_file(_rt(org, w, t), {"path": "storefront/about.md", "content": "Call [PHONE NUMBER] today"})
        (org.root / "storefront/about.md").write_text("Paw Patrol fans! Call [PHONE NUMBER]", encoding="utf-8")
        org.complete(t.id, by=w.id, result="Page done", ok=True)
        assert t.status == "queued" and t.guard_bounced and w.queue[0] == t.id
        assert t.bounces == 0, "the guardrail send-back doesn't use up a done-check send-back"
        rows = [r for r in t.check_results if r.get("guardrail")]
        assert [r["severity"] for r in rows] == ["block"] and "Paw Patrol" in rows[0]["detail"]
        msg = prompts.worker_task_message(org, w, t)
        assert "SENT BACK (1x)" in msg and "Paw Patrol" in msg and "Guardrail findings" in msg
        assert any("guardrails found risky text" in e["text"] for e in ceo.inbox)

        _restart(org, w, t)
        org.complete(t.id, by=w.id, result="Left it: we're licensed", ok=True)
        assert t.status == "done", "sent back only once"
        assert "Guardrail findings in text this task added" in t.result and "[PHONE NUMBER]" in t.result
        assert not (org.meta / "guard" / f"pre_{t.id}.json").exists(), "closed tasks drop their pre-images"
        await org.stop()
    run(go())


def test_warn_findings_go_to_the_leader_without_a_bounce(tmp_path):
    async def go():
        org, ceo, w = await _started(tmp_path)
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Listing", instructions="Write it")
        org.start_task(t, w)
        await write_file(_rt(org, w, t), {"path": "listing.md", "content": "Satisfaction guaranteed. TODO price"})
        org.complete(t.id, by=w.id, result="Done", ok=True)
        assert t.status == "done" and not t.guard_bounced
        assert "Guardrail notes on text this task added" in t.result
        done = next(e for e in ceo.inbox if e["kind"] == "task_done")
        assert "TODO" in done["text"]
        await org.stop()
    run(go())


def test_text_that_was_already_there_isnt_blamed(tmp_path):
    async def go():
        org, ceo, w = await _started(tmp_path)
        (org.root / "site").mkdir()
        (org.root / "site/index.html").write_text("<h1>Disney-style fun</h1>", encoding="utf-8")
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Fix typo", instructions="Fix it")
        org.start_task(t, w)
        # write_file over a page that already has a blocked word: not refused for it, and no bounce for it
        out = await write_file(_rt(org, w, t), {"path": "site/index.html", "content": "<h1>Disney-style fun!</h1>"})
        assert out.startswith("Wrote") and "Guardrail" not in out
        org.complete(t.id, by=w.id, result="Fixed", ok=True)
        assert t.status == "done" and not t.guard_bounced and "Guardrail" not in t.result
        await org.stop()
    run(go())


def test_files_written_outside_the_tools(tmp_path):
    """Claude Code workers and shell commands write files directly: compared with the snapshot from the task start."""
    async def go():
        org, ceo, w = await _started(tmp_path)
        (org.root / "site").mkdir()
        (org.root / "site/old.html").write_text("<p>LEGO compatible</p>", encoding="utf-8")
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Site", instructions="Build it")
        org.start_task(t, w)
        (org.root / "site/index.html").write_text("<p>Paw Patrol pups</p>", encoding="utf-8")
        (org.root / "site/old.html").write_text("<p>LEGO compatible, now bigger</p>", encoding="utf-8")
        org.complete(t.id, by=w.id, result="Built", ok=True)
        assert t.status == "queued" and t.guard_bounced
        labels = " ".join(r["label"] + r["detail"] for r in t.check_results)
        assert "site/index.html" in labels and "LEGO" not in labels, "only what this task added"
        await org.stop()
    run(go())


def test_another_busy_worker_means_report_not_bounce(tmp_path):
    async def go():
        org, ceo, w = await _started(tmp_path)
        w2 = org.hire(kind="worker", tier="local", title="Designer", specialty="", parent_id=ceo.id, by="human")
        org.pause(w2.id)
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Site", instructions="Build it")
        t2 = org.assign(by=ceo.id, assignee_id=w2.id, title="Art", instructions="Draw")
        org.start_task(t, w)
        org.start_task(t2, w2)        # someone else is working at the same time
        (org.root / "site").mkdir()
        (org.root / "site/index.html").write_text("<p>Paw Patrol pups</p>", encoding="utf-8")
        org.complete(t.id, by=w.id, result="Built", ok=True)
        assert t.status == "done" and not t.guard_bounced, "can't tell who wrote it: no bounce"
        assert "Paw Patrol" in t.result and "not sent back" in t.result
        await org.stop()
    run(go())


def test_lists_are_capped(tmp_path):
    async def go():
        org, ceo, w = await _started(tmp_path)
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Site", instructions="Build it")
        org.start_task(t, w)
        (org.root / "site").mkdir()
        words = ["Disney", "Pixar", "Paw Patrol", "LEGO", "Peppa Pig", "Pikachu", "Minecraft", "Nintendo"]
        (org.root / "site/index.html").write_text("\n".join(words), encoding="utf-8")
        org.complete(t.id, by=w.id, result="Built", ok=True)
        msg = prompts.worker_task_message(org, w, t)
        assert "- +3 more" in msg
        assert "+3 more" in next(e["text"] for e in ceo.inbox if "went back" in e["text"])
        await org.stop()
    run(go())


# --------------------------------------------------------------------------- exceptions from a leader
def test_leader_asks_for_an_exception(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    out = run(ask_boss(_rt(org, ceo), {"question": "We licensed Bluey from BBC Studios.", "guardrail_exception": "Bluey"}))
    q = next(q for q in org.questions.values() if q.status == "open")
    assert q.id in out and q.to_id == "human" and "A) Allow" in q.text and "B) Keep blocked" in q.text
    assert guardrails.view(org)["pending"][0]["word"] == "Bluey"
    org.answer(q.id, by="human", answer="A) Allow")
    assert "Bluey" in guardrails.load(org)["allow"] and guardrails.load(org)["pending"] == {}
    assert any("allowed \"Bluey\"" in e["text"] for e in ceo.inbox)
    assert _hits(org, "Bluey colouring pages") == []

    run(ask_boss(_rt(org, ceo), {"question": "Can we?", "guardrail_exception": "Peppa Pig"}))
    q2 = next(q for q in org.questions.values() if q.status == "open")
    org.answer(q2.id, by="human", answer="B) Keep blocked")
    assert "Peppa Pig" not in guardrails.load(org)["allow"]
    assert any("kept \"Peppa Pig\" blocked" in e["text"] for e in ceo.inbox)


# --------------------------------------------------------------------------- the API and the gallery
def test_api(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        g = c.get("/api/guardrails").json()
        assert g["defaults"] is True and len([r for r in g["rules"] if r["builtin"]]) == len(guardrails.DEFAULT_RULES)
        evil = {"Origin": "https://evil.example"}
        assert c.post("/api/guardrails/rules", json={"name": "x", "words": ["y"]}, headers=evil).status_code == 403
        assert c.post("/api/guardrails/rules", json={"name": "Nothing"}).status_code == 400
        assert c.post("/api/guardrails/rules", json={"name": "Bad", "pattern": "(("}).status_code == 400
        r = c.post("/api/guardrails/rules", json={"name": "Competitors", "words": ["Upscale Pro"], "severity": "block",
                                                  "why": "we never name competitors"})
        assert r.status_code == 200 and r.json()["severity"] == "block"
        assert c.post("/api/guardrails/rules", json={"name": "competitors", "words": ["z"]}).status_code == 400
        found = c.post("/api/guardrails/check", json={"text": "Better than upscale pro and Disney"}).json()["findings"]
        assert {f["rule"] for f in found} == {"Competitors", "Trademarked characters and toys"}

        assert c.patch("/api/guardrails/rules", json={"name": "Claims that need proof", "severity": "block"}).json()["severity"] == "block"
        assert c.patch("/api/guardrails/rules", json={"name": "Claims that need proof", "words": ["x"]}).status_code == 400
        assert c.patch("/api/guardrails/rules", json={"name": "Nope", "enabled": False}).status_code == 404
        assert c.patch("/api/guardrails", json={"defaults": False}).json()["defaults"] is False
        found = c.post("/api/guardrails/check", json={"text": "Upscale Pro and Disney"}).json()["findings"]
        assert [f["rule"] for f in found] == ["Competitors"], "defaults off: only the boss's own rules"
        c.patch("/api/guardrails", json={"defaults": True})

        assert c.post("/api/guardrails/allow", json={"word": "Disney"}).json()["allow"] == ["Disney"]
        assert c.post("/api/guardrails/check", json={"text": "Disney"}).json()["findings"] == []
        assert c.delete("/api/guardrails/allow?word=disney").json()["allow"] == []
        assert c.delete("/api/guardrails/allow?word=disney").status_code == 400
        assert c.delete("/api/guardrails/rules?name=Trademarked characters and toys").status_code == 400
        assert c.delete("/api/guardrails/rules?name=Competitors", headers=evil).status_code == 403
        assert c.delete("/api/guardrails/rules?name=Competitors").json() == {"ok": True}
        assert (org.meta / "guardrails.yaml").exists()

        actions = [json.loads(x)["action"] for x in (org.meta / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
        for a in ("guardrail_add", "guardrail_edit", "guardrail_defaults", "guardrail_allow", "guardrail_unallow",
                  "guardrail_delete"):
            assert a in actions, a


def test_gallery_shows_findings(tmp_path):
    with TestClient(create_app(make_cfg(tmp_path))) as c:
        org = c.app.state.org
        w = next(a for a in org.agents.values())
        (org.root / "site").mkdir()
        (org.root / "site/index.html").write_text("<p>Best in the world</p>", encoding="utf-8")
        (org.root / "site/about.html").write_text("<p>Hello</p>", encoding="utf-8")
        from workforce import artifacts
        artifacts.record(org, "site/index.html", w.id)
        artifacts.record(org, "site/about.html", w.id)
        rows = {a["path"]: a for a in c.get("/api/artifacts").json()["artifacts"]}
        assert [f["match"] for f in rows["site/index.html"]["findings"]] == ["Best in the world"]
        assert rows["site/about.html"]["findings"] == []


# --------------------------------------------------------------------------- review fixes
def test_ordinary_words_arent_brands(tmp_path):
    org, *_ = _team(tmp_path)
    for phrase in ("a tonka bean ice cream", "Tonka beans", "bluey-green tiles", "Bluey-green tiles",
                   "step-down transformers", "Vision Transformers for upscaling", "hello kitty, come here",
                   "a mickey mouse operation", "my little pony loves carrots", "the villain's minions",
                   "hot wheels on the road", "a sesame street food stall", "star wars of the 80s",
                   "fire up the barbie", "care bears in mind", "adobe houses", "a gigapixel panorama"):
        assert [h for h in _hits(org, phrase) if h[0] == "block"] == [], phrase
    for phrase, word in (("Tonka truck colouring", "Tonka"), ("Bluey and Bingo", "Bluey"),
                         ("Hello Kitty stickers", "Hello Kitty"), ("Hot Wheels cars", "Hot Wheels"),
                         ("Barbie dream house", "Barbie"), ("Mickey Mouse ears", "Mickey Mouse")):
        assert ("block", word) in _hits(org, phrase), phrase
    assert ("warn", "Transformers") in _hits(org, "Transformers toys")       # a note, not a block


def test_a_bad_custom_regex_never_breaks_writes(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    for bad in (["ok", "x(?i)y"], ["(?P<a>x)", "(?P<a>y)"]):          # fine alone, broken when joined
        with pytest.raises(guardrails.GuardrailError):
            guardrails.add_rule(org, name="Bad", patterns=bad)
    with pytest.raises(guardrails.GuardrailError, match="repeats a repeat"):
        guardrails.add_rule(org, name="Slow", patterns=[r"(a+)+b"])
    # A broken rule saved by hand is left out, and a rule that fails at scan time is skipped with one alert.
    (org.meta / "guardrails.yaml").write_text("rules:\n- name: Hand\n  patterns: ['x(?i)y']\n", encoding="utf-8")
    assert guardrails.load(org)["rules"] == []
    monkey = {"name": "Boom", "words": ["boom"], "patterns": [], "globs": ["site/**"], "severity": "block",
              "why": "", "enabled": True}
    real = guardrails.rules
    guardrails.rules = lambda o, s=None: [*real(o, s), {**monkey, "builtin": False, "patterns": ["(?P<a>x)|(?P<a>y)"]}]
    try:
        out = run(write_file(_rt(org, w, t), {"path": "site/a.html", "content": "<p>boom</p>"}))
        assert out.startswith("Wrote")
        run(write_file(_rt(org, w, t), {"path": "site/b.html", "content": "<p>boom</p>"}))
    finally:
        guardrails.rules = real
    alerts = [f.text for f in org.feed if "Boom" in f.text]
    assert len(alerts) == 1 and "skipped" in alerts[0]


def test_slow_regex_is_refused_when_saved(tmp_path, monkeypatch):
    org, *_ = _team(tmp_path)
    monkeypatch.setattr(guardrails, "_too_slow", lambda joined: True)
    with pytest.raises(guardrails.GuardrailError, match="too slow"):
        guardrails.add_rule(org, name="Slow", patterns=[r"(?:a|aa)*b"])
    assert guardrails.add_rule(org, name="Words only", words=["Upscale Pro"])["name"] == "Words only"


def test_write_notes_are_short_and_only_new(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    rt = _rt(org, w, t)
    text = "Guaranteed. Number one. Risk-free. FDA. Cures. TODO. lorem ipsum. XXX. jo@gmail.com"
    out = run(write_file(rt, {"path": "site/x.html", "content": text}))
    assert "- +" in out and out.count("Why [Claims that need proof]") == 1
    assert len([ln for ln in out.splitlines() if ln.startswith("- '")]) == guardrails.NOTE_ROWS
    again = run(write_file(rt, {"path": "site/x.html", "content": text + " More words."}))
    assert "Guardrail" not in again, "findings already in the file aren't repeated"


def test_exception_questions_are_deduped(tmp_path):
    org, ceo, w, t = _team(tmp_path)
    run(ask_boss(_rt(org, ceo), {"question": "Licensed", "guardrail_exception": "Bluey"}))
    run(ask_boss(_rt(org, ceo), {"question": "Licensed, again", "guardrail_exception": "bluey"}))
    assert len([q for q in org.questions.values() if q.status == "open"]) == 1


def test_full_allow_list_still_answers_the_asker(tmp_path, monkeypatch):
    org, ceo, w, t = _team(tmp_path)
    run(ask_boss(_rt(org, ceo), {"question": "Licensed", "guardrail_exception": "Bluey"}))
    q = next(q for q in org.questions.values() if q.status == "open")
    monkeypatch.setattr(guardrails, "MAX_ALLOW", 0)
    org.answer(q.id, by="human", answer="A")
    assert any("couldn't be added" in f.text for f in org.feed)
    assert any("couldn't be added" in e["text"] for e in ceo.inbox)
    assert guardrails.load(org)["pending"] == {}


def test_walk_skips_links(tmp_path):
    import os
    org, *_ = _team(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "index.html").write_text("Disney", encoding="utf-8")
    (org.root / "site").mkdir()
    (org.root / "site/real.html").write_text("Disney", encoding="utf-8")
    try:
        os.symlink(outside, org.root / "site" / "linked", target_is_directory=True)
    except (OSError, NotImplementedError):
        import subprocess
        if os.name != "nt" or subprocess.run(["cmd", "/c", "mklink", "/J", str(org.root / "site" / "linked"),
                                              str(outside)], capture_output=True).returncode:
            pytest.skip("can't make a link here")
    rels = [rel for rel, _, _ in guardrails.walk_customer_files(org, guardrails.load(org))]
    assert rels == ["site/real.html"]


def test_search_skips_credential_folders():
    from workforce import search
    assert {".ssh", ".aws", ".gnupg", ".claude", ".kube", ".docker"} <= search.SKIP_DIRS


def test_probe_catches_overlapping_alternation_on_the_patterns_own_letters():
    from workforce import guardrails
    import pytest
    with pytest.raises(guardrails.GuardrailError):
        guardrails.probe_rule([], ["(?:x|x)*y"])
    guardrails.probe_rule(["Acme"], [r"Acme\s+Pro"])          # a normal rule passes


def test_probe_is_skipped_in_the_one_file_exe(monkeypatch):
    import sys
    from workforce import guardrails
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert guardrails._too_slow("(?:x|x)*y") is False


def test_a_tool_written_file_others_may_have_touched_is_reported_not_bounced(tmp_path):
    async def go():
        org, ceo, w = await _started(tmp_path)
        w2 = org.hire(kind="worker", tier="local", title="Designer", specialty="", parent_id=ceo.id, by="human")
        org.pause(w2.id)
        t = org.assign(by=ceo.id, assignee_id=w.id, title="Shop page", instructions="Write it")
        t2 = org.assign(by=ceo.id, assignee_id=w2.id, title="Art", instructions="Draw")
        org.start_task(t, w)
        await write_file(_rt(org, w, t), {"path": "storefront/about.md", "content": "Our shop"})
        org.start_task(t2, w2)        # another worker (say, Claude Code) adds a brand to the same page meanwhile
        (org.root / "storefront/about.md").write_text("Our shop. Paw Patrol fans welcome", encoding="utf-8")
        org.complete(t.id, by=w.id, result="Page done", ok=True)
        assert t.status == "done" and not t.guard_bounced
        assert "Paw Patrol" in t.result and "not sent back" in t.result
        await org.stop()
    run(go())



@pytest.mark.parametrize("with_regex_package", [True, False])
def test_rules_compile_the_same_with_or_without_the_regex_package(monkeypatch, with_regex_package):
    """The `regex` package accepts patterns `re` refuses (a repeated group name): `re` decides, so a rule that is
    broken without the package is broken with it too, and a good rule works both ways."""
    import re as _re
    if not with_regex_package:
        monkeypatch.setattr(guardrails, "_regex", None)
    elif guardrails._regex is None:
        pytest.skip("the regex package isn't installed")
    guardrails._rx_cache.clear()
    with pytest.raises(_re.error):
        guardrails.compile_rule({"words": [], "patterns": ["(?P<a>x)|(?P<a>y)"]})
    rx = guardrails.compile_rule({"words": ["boom"], "patterns": [r"code \d+"]})
    assert [m.group(0) for m in guardrails._finditer(rx, "Boom! use CODE 20")] == ["Boom", "CODE 20"]


def test_the_walk_finds_what_the_rules_look_at(tmp_path):
    org = type("O", (), {"root": tmp_path, "meta": tmp_path / ".workforce", "company_name": "Kites"})()
    for rel in ("listing.md", "site/index.html", "site/app.js", "notes/plan.txt", "pics/a.png", "node_modules/x/index.html"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x", encoding="utf-8")
    s = guardrails.load(org)
    s["rules"] = [guardrails.clean_rule({"name": "no js", "words": ["x"], "globs": ["*.js"], "severity": "warn", "why": "y"})]
    every = [p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()]
    assert sorted(r for r, *_ in guardrails.walk_customer_files(org, s)) == sorted(r for r in every if guardrails.applies(org, r, s))
