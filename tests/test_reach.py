"""The extra research sources (tools/reach.py): off until switched on, arguments can't turn into options, a program that
takes too long is ended. No network and no Agent Reach: the program and the downloads are stand-ins."""
import asyncio
import json
import os
import sys
from types import SimpleNamespace

import httpx
import pytest

from conftest import make_cfg, run
from workforce.config import load_config
from workforce.org import Org
from workforce.server import create_app
from workforce.tools import reach, tools_for
from workforce.tools.base import ToolError

TOOLS = {t.name: t for t in reach.REACH_TOOLS}
VIDEO = "abcdefghijk"


def _rt(**cfg):
    return SimpleNamespace(cfg={"reach": {"enabled": True}, "web": {"enabled": True}, **cfg}, note_activity=lambda t: None)


def _call(tool, args, rt=None):
    return run(TOOLS[tool].handler(rt or _rt(), args))


@pytest.fixture
def program(monkeypatch):
    """A stand-in for Agent Reach: what it was asked, and what it answers."""
    fake = SimpleNamespace(asked=[], envs=[], answers=[])

    async def _run(argv, limit, env, note=None):
        fake.asked.append(argv)
        fake.envs.append(env)
        return 0, json.dumps(fake.answers.pop(0))

    monkeypatch.setattr(reach, "python", lambda: sys.executable)
    monkeypatch.setattr(reach, "_run", _run)
    monkeypatch.setattr(reach, "_check_public", lambda url, private: None)
    reach._transcripts.clear()
    return fake


def _ok(*items):
    return {"ok": True, "items": list(items)}


def _failed(code, message="no"):
    return {"ok": False, "items": [], "error": {"code": code, "message": message, "hint": "run agent-reach login"}}


def _offered(cfg, kind="worker", role_tag=""):
    return set(reach.NAMES) & {t.name for t in tools_for(kind, cfg, role_tag)}


def test_off_by_default_and_on_only_offers_it_to_workers(tmp_path):
    cfg = make_cfg(tmp_path)
    assert cfg["reach"] == {"enabled": False} and not _offered(cfg)
    cfg["reach"]["enabled"] = True
    assert _offered(cfg) == set(reach.NAMES)
    assert not _offered(cfg, kind="leader") and not _offered(cfg, role_tag="comms")
    cfg["web"]["enabled"] = False          # web access off altogether: these are web access too
    assert not _offered(cfg)


def test_switched_off_the_tool_refuses(program):
    with pytest.raises(ToolError, match="switched off"):
        _call("youtube_search", {"query": "plums"}, _rt(reach={"enabled": False}))
    assert not program.asked


@pytest.mark.parametrize("tool,args", [
    ("youtube_search", {"query": "--exec=calc"}),
    ("youtube_video", {"video": "--cookies-from-browser"}),
    ("youtube_video", {"video": "-bcdefghijk"}),
    ("youtube_transcript", {"video": VIDEO, "language": "--x"}),
    ("youtube_transcript", {"video": "https://example.com/watch?v=abcdefghijk"}),
    ("youtube_video", {"video": "file:///etc/passwd"}),
    ("read_feed", {"url": "-o"}),
])
def test_arguments_that_could_be_options_or_other_places_are_refused(program, tool, args):
    with pytest.raises(ToolError):
        _call(tool, args)
    assert not program.asked


def test_only_the_video_id_is_handed_on_and_the_program_gets_a_home_of_its_own(program, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "invented-value")
    program.answers = [_ok({"title": "Plums", "author": "Example", "text": "About plums", "raw": {"duration": 65}})]
    out = _call("youtube_video", {"video": f"https://youtu.be/{VIDEO}?si=x&list=y"})
    argv, env = program.asked[0], program.envs[0]
    assert argv[argv.index("read") + 1] == f"https://www.youtube.com/watch?v={VIDEO}"
    assert argv[argv.index("--backend") + 1] == "yt-dlp"
    assert "1:05 long" in out and "About plums" in out
    home = str(reach.folder() / "home")
    assert env["HOME"] == env["USERPROFILE"] == home and env["APPDATA"].startswith(home)
    assert "GH_TOKEN" not in env


def test_transcript_takes_the_spoken_language_without_english_and_reads_on_from_one_copy(program):
    program.answers = [_failed("NOT_FOUND"), _ok({"title": "Plums", "text": "a" * 500 + "b" * 100, "raw": {"lang": "fr"}})]
    first = _call("youtube_transcript", {"video": VIDEO, "max_chars": 500})
    assert "start_char=500" in first and "Subtitles: fr" in first
    assert "b" * 100 in _call("youtube_transcript", {"video": VIDEO, "start_char": 500})
    assert len(program.asked) == 2 and "--lang" in program.asked[0] and "--lang" not in program.asked[1]


@pytest.mark.parametrize("code,message,says", [
    ("PLATFORM_BLOCKED", "Sign in to confirm you're not a bot", "doesn't do either"),
    ("UPSTREAM_BROKEN", "use --cookies-from-browser", "doesn't do either"),
    ("RATE_LIMITED", "429", "about an hour"),
    ("UPSTREAM_BROKEN", "something broke", "something broke"),
])
def test_failures_are_plain_and_never_tell_staff_to_sign_in(program, code, message, says):
    program.answers = [_failed(code, message)]
    with pytest.raises(ToolError, match=says) as e:
        _call("youtube_search", {"query": "plums"})
    assert "agent-reach login" not in str(e.value) and "cookie" not in str(e.value)


def test_not_installed_says_so(monkeypatch):
    monkeypatch.setattr(reach, "python", lambda: None)
    with pytest.raises(ToolError, match="isn't installed"):
        _call("youtube_search", {"query": "plums"})


@pytest.mark.parametrize("lines", [False, True])
def test_what_a_program_prints_comes_back_and_it_runs_in_its_own_folder(tmp_path, lines):
    heard = []
    argv = [sys.executable, "-c", "import os; print(os.getcwd())"]
    env = {**reach.scrubbed_env(), "HOME": str(tmp_path)}
    code, out = run(reach._run(argv, 30, env, heard.append if lines else None))
    printed = ("".join(heard) if lines else out).strip()
    assert code == 0 and printed.endswith(tmp_path.name)


def test_a_program_that_takes_too_long_is_ended(monkeypatch):
    ended, real = [], reach.kill_tree
    monkeypatch.setattr(reach, "kill_tree", lambda p, group=False: (ended.append((p, group)), real(p, group)))

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await reach._run([sys.executable, "-c", "import time; time.sleep(60)"], 0.5, reach.scrubbed_env())
        await asyncio.wait_for(ended[0][0].wait(), 10)

    run(go())
    assert len(ended) == 1 and ended[0][1] is True


RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Orchard news</title>
<item><title>Plums are in</title><link>https://example.com/plums</link><pubDate>Mon, 01 Jun 2026 10:00:00 GMT</pubDate>
<description>&lt;p&gt;A &lt;b&gt;good&lt;/b&gt; year.&lt;/p&gt;</description></item></channel></rss>"""
ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom"><title>Orchard log</title><entry><title>Pruning</title>
<link rel="alternate" href="https://example.com/prune"/><updated>2026-02-01T00:00:00Z</updated>
<summary>Cut in winter.</summary></entry></feed>"""


def test_rss_and_atom_are_read_and_other_things_are_refused():
    assert reach.parse_feed(RSS) == ("Orchard news", [{"title": "Plums are in", "link": "https://example.com/plums",
                                     "date": "Mon, 01 Jun 2026 10:00:00 GMT", "text": "A good year."}])
    title, [entry] = reach.parse_feed(ATOM)
    assert title == "Orchard log" and entry["link"] == "https://example.com/prune" and entry["text"] == "Cut in winter."
    for bad in (b"<html><body>no</body></html>", b"not xml",
                b'<!DOCTYPE rss [<!ENTITY a "aaaa">]><rss><channel>&a;</channel></rss>'):
        with pytest.raises(ToolError):
            reach.parse_feed(bad)


CLIENT = httpx.AsyncClient


def _serve(monkeypatch, handler):
    monkeypatch.setattr(reach.httpx, "AsyncClient", lambda **kw: CLIENT(transport=httpx.MockTransport(handler), **kw))


def test_a_feed_that_redirects_to_this_computer_is_not_followed(monkeypatch):
    asked = []

    def handler(req):
        asked.append(str(req.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1:8765/"})

    _serve(monkeypatch, handler)
    with pytest.raises(ToolError, match="private/local"):
        _call("read_feed", {"url": "http://93.184.216.34/feed"})      # an address, so nothing is looked up
    assert asked == ["http://93.184.216.34/feed"]


def test_a_feed_is_listed_and_a_refusal_is_left_alone(monkeypatch):
    _serve(monkeypatch, lambda req: httpx.Response(200, content=RSS))
    out = _call("read_feed", {"url": "http://93.184.216.34/feed"})
    assert "Orchard news" in out and "Plums are in" in out and "https://example.com/plums" in out
    _serve(monkeypatch, lambda req: httpx.Response(403))
    with pytest.raises(ToolError, match="refuses automated reading"):
        _call("read_feed", {"url": "http://93.184.216.34/feed"})


def test_the_switch_applies_at_once_and_is_saved(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = make_cfg(tmp_path)
    cfg["config_path"] = str(tmp_path / "config.yaml")

    async def worker():
        org = Org(cfg)
        await org.start(load=False, halted=True)
        lead = org.top_leaders()[0]
        w = org.hire(kind="worker", tier="junior", title="Researcher", specialty="", parent_id=lead.id, by="human")
        rt = org.runtimes[w.id]
        for enabled in (True, False):
            cfg["reach"]["enabled"] = enabled
            reach.offer(rt)
            assert bool(set(reach.NAMES) & set(rt.tools)) is enabled
            assert bool(set(reach.NAMES) & {s["name"] for s in rt.tool_specs()}) is enabled
        await org.stop()

    run(worker())
    with TestClient(create_app(cfg)) as c:
        assert c.get("/api/install/catalog").json()["reach"]["enabled"] is False
        assert c.post("/api/setup/reach", json={"enabled": True}).json()["enabled"] is True
        assert cfg["reach"]["enabled"] is True
        assert load_config(path=str(tmp_path / "config.yaml"), mock=True)["reach"]["enabled"] is True
        assert c.post("/api/install/reach", json={}).status_code in (404, 405)
        assert c.post("/api/setup/reach/install").json()["job"]["target"] == "reach"


def test_a_child_left_behind_ends_with_the_time_limit(tmp_path):
    """The program exits at once; what it started holds the output open and would write a file later."""
    mark = tmp_path / "late"
    child = f"import time; time.sleep(4); open({str(mark)!r}, 'w').close()"
    parent = f"import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', {child!r}]); time.sleep(0.5)"

    async def go():
        with pytest.raises(asyncio.TimeoutError):
            await reach._run([sys.executable, "-c", parent], 2, dict(os.environ))
        await asyncio.sleep(4)
    run(go())
    assert not mark.exists()
