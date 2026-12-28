"""Web research: a refused search isn't "no results", and pages that need scripts are read in a real browser."""
import asyncio
import json
import sys
import textwrap
import time

import httpx
import pytest

from conftest import make_cfg, run
from workforce import crawl_page
from workforce.tools import web
from workforce.tools.base import ToolError

HIT = '<a rel="nofollow" class="result__a" href="https://example.com/ferns">Ferns</a>'
NONE = '<div class="result result--no-result"><span class="no-results">No results found</span></div>'
SHELL = "<html><head><title>Fern shop</title><script src='app.js'></script></head><body><div id='app'></div></body></html>"


@pytest.fixture
def net(monkeypatch):
    """web.py's requests answered by `net.answer`, no waiting between searches, nothing kept from another test."""
    class Net:
        asked, answer, slept = [], None, []
    n = Net()
    n.asked, n.slept = [], []
    real = httpx.AsyncClient

    def handler(request):
        n.asked.append(request)
        return n.answer(request)
    monkeypatch.setattr(web.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(web, "_check_public", lambda url, allow: None)

    async def sleep(s):
        n.slept.append(s)
    monkeypatch.setattr(web.asyncio, "sleep", sleep)
    for name, value in (("_ddg_next", 0.0), ("_ddg_blocked_until", 0.0), ("_ddg_rest", web.DDG_REST_S), ("_browser_pages", {})):
        monkeypatch.setattr(web, name, value)
    return n


@pytest.fixture
def rt(tmp_path):
    class RT:
        cfg = make_cfg(tmp_path)

        def note_activity(self, *a):
            pass
        touch = note_activity
    return RT()


def html(text, status=200):
    return httpx.Response(status, text=text, headers={"content-type": "text/html"})


def test_a_refused_search_is_not_no_results(net, rt):
    net.answer = lambda r: html("<div class='anomaly-modal'>Select all the ducks</div>", 202)

    async def go():
        with pytest.raises(ToolError, match="NOT mean there are no results"):
            await web.web_search(rt, {"query": "ferns"})
        with pytest.raises(ToolError, match="Search again in about 1 min"):       # and it isn't asked again meanwhile
            await web.web_search(rt, {"query": "tree ferns"})
        assert len(net.asked) == 1
        web._ddg_blocked_until = 0.0
        with pytest.raises(ToolError, match="about 2 min"):
            await web.web_search(rt, {"query": "ferns"})
        web._ddg_blocked_until = 0.0
        net.answer = lambda r: html(HIT)
        assert "example.com/ferns" in await web.web_search(rt, {"query": "ferns"})
        assert web._ddg_rest == web.DDG_REST_S
    run(go())


def test_a_real_empty_search_and_an_unknown_page(net, rt):
    async def go():
        net.answer = lambda r: html(NONE)
        assert "No results" in await web.web_search(rt, {"query": "zqxjkv"})
        net.answer = lambda r: html("<p>We redesigned this page</p>")
        with pytest.raises(ToolError, match="no result list"):
            await web.web_search(rt, {"query": "ferns"})
    run(go())


def test_searches_are_spaced_out(net, rt):
    net.answer = lambda r: html(HIT)

    async def go():
        await asyncio.gather(*(web.web_search(rt, {"query": f"fern {i}"}) for i in range(3)))
    run(go())
    waits = sorted(s for s in net.slept if s > 1)
    assert len(waits) == 2 and waits[0] == pytest.approx(web.DDG_GAP_S, abs=1) and waits[1] == pytest.approx(2 * web.DDG_GAP_S, abs=1)


def test_a_site_that_refuses_is_left_alone(net, rt, monkeypatch):
    net.answer = lambda r: html("no", 403)
    monkeypatch.setattr(web, "browser_python", lambda: 1 / 0 if net.asked else "python")

    async def go():
        with pytest.raises(ToolError, match="HTTP 403 for https://example.com/x. This site refuses"):
            await web.fetch_url(rt, {"url": "https://example.com/x"})
    run(go())
    assert net.asked[0].headers["user-agent"].startswith("Mozilla/5.0 (compatible; Workforce/")


def test_only_wikipedia_gets_the_contact_address(net, rt):
    net.answer = lambda r: html("<p>Ferns are plants.</p>")
    rt.cfg["web"]["contact"] = "https://fern-shop.example/about\r\nX: (y)"

    async def go():
        for url in ("https://en.wikipedia.org/wiki/Fern", "https://notwikipedia.org/x", "https://example.com/?u=wikipedia.org"):
            await web.fetch_url(rt, {"url": url})
        rt.cfg["web"]["contact"] = ""
        await web.fetch_url(rt, {"url": "https://en.wikipedia.org/wiki/Fern"})
    run(go())
    names = [r.headers["user-agent"] for r in net.asked]
    assert "(https://fern-shop.example/aboutX:y)" in names[0]
    assert names[1:] == [web.UA] * 3


def test_a_redirect_is_checked_first_and_the_contact_stays_behind(net, rt, monkeypatch):
    rt.cfg["web"]["contact"] = "https://fern-shop.example/about"
    checked = []

    def check(url, allow):
        checked.append(url)
        if "127.0.0.1" in url:
            raise ToolError("private")
    monkeypatch.setattr(web, "_check_public", check)
    to = {"https://en.wikipedia.org/wiki/A": "/wiki/B", "https://en.wikipedia.org/wiki/B": "https://example.com/b",
          "https://example.com/in": "http://127.0.0.1:8765/api/state", "https://example.com/round": "/round"}
    net.answer = lambda r: (httpx.Response(302, headers={"location": to[str(r.url)]}) if str(r.url) in to
                            else html("<p>Ferns are plants.</p>"))

    async def go():
        assert "Source: https://example.com/b" in await web.fetch_url(rt, {"url": "https://en.wikipedia.org/wiki/A"})
        assert ["fern-shop" in r.headers["user-agent"] for r in net.asked] == [True, True, False]
        with pytest.raises(ToolError, match="private"):
            await web.fetch_url(rt, {"url": "https://example.com/in"})
        assert str(net.asked[-1].url) == "https://example.com/in"        # the private address was never asked
        with pytest.raises(ToolError, match="keeps sending"):
            await web.fetch_url(rt, {"url": "https://example.com/round"})
    run(go())


def test_words_in_the_question_are_not_an_answer(net, rt):
    async def go():
        net.answer = lambda r: html(NONE + "<input value='anomaly-modal in ferns'>")
        assert "No results" in await web.web_search(rt, {"query": "anomaly-modal in ferns"})
        net.answer = lambda r: html("<p>We redesigned this page</p><input value='no-results'>")
        with pytest.raises(ToolError, match="no result list"):
            await web.web_search(rt, {"query": "no-results"})
    run(go())


def test_searches_refused_together_rest_once(net, rt):
    async def go():
        together = asyncio.Barrier(4)

        async def refuse():
            await together.wait()          # all four are on their way before the first is refused
            return html("", 202)
        net.answer = lambda r: refuse()
        got = await asyncio.gather(*(web.web_search(rt, {"query": q}) for q in "abcd"), return_exceptions=True)
        assert all(isinstance(e, ToolError) and "about 1 min" in str(e) for e in got), got
    run(go())
    assert web._ddg_rest == 2 * web.DDG_REST_S


def test_a_short_rate_limit_is_waited_out_once(net, rt, monkeypatch):
    slept, real, clock = [], asyncio.sleep, [1000.0]

    async def sleep(s):
        slept.append(s)
        clock[0] += s
        await real(0)
    monkeypatch.setattr(web.asyncio, "sleep", sleep)
    monkeypatch.setattr(web.time, "monotonic", lambda: clock[0])
    asked = []

    def answer(r):
        asked.append(r)
        return httpx.Response(200, json={"total_count": 0, "items": []}) if len(asked) > 1 else \
            httpx.Response(403, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(time.time()) + 30)})
    net.answer = answer

    async def go():
        url = {"url": "https://api.github.com/search/repositories?q=fern"}
        assert "0 found" in await web.fetch_url(rt, url)
        assert len(asked) == 2 and 28 <= sum(slept) <= 37
        net.answer = lambda r: asked.append(r) or httpx.Response(429, headers={"retry-after": "900"})
        with pytest.raises(ToolError, match="in 900 seconds"):       # too long: say so at once
            await web.fetch_url(rt, url)
        assert len(asked) == 3
    run(go())


def test_a_rate_limit_is_not_a_refusal(net, rt, monkeypatch):
    monkeypatch.setattr(web, "WAIT_FOR_SITE_S", 0)

    async def go():
        for headers, says in (({"retry-after": "40"}, "in 40 seconds"), ({"x-ratelimit-remaining": "0"}, "in a few minutes")):
            net.answer = lambda r: httpx.Response(403, headers=headers)
            with pytest.raises(ToolError, match=f"the site itself is fine. Try again {says}"):
                await web.fetch_url(rt, {"url": "https://api.github.com/search/repositories?q=fern"})
    run(go())


def test_githubs_search_fits_in_one_answer(net, rt):
    one = {"full_name": "fern/engine", "html_url": "https://github.com/fern/engine", "license": None, "pushed_at": "2026-05-01T00:00:00Z",
           "stargazers_count": 7, "archived": True, "description": "Grows ferns", "keys_url": "x" * 9000}
    net.answer = lambda r: httpx.Response(200, json={"total_count": 5, "items": [one] * 5})

    async def go():
        got = await web.fetch_url(rt, {"url": "https://api.github.com/search/repositories?q=fern&per_page=5"})
        assert got.count("licence NONE STATED, last change 2026-05-01, 7 stars, ARCHIVED") == 5 and "more chars" not in got
    run(go())


def reader(tmp_path, monkeypatch, body):
    """Stands in for the Python with Crawl4AI: runs `body` instead of crawl_page.py."""
    (tmp_path / "workforce" / "tools").mkdir(parents=True)
    (tmp_path / "workforce" / "crawl_page.py").write_text(textwrap.dedent(body), encoding="utf-8")
    monkeypatch.setattr(web, "__file__", str(tmp_path / "workforce" / "tools" / "web.py"))
    from pathlib import Path
    monkeypatch.setattr(web, "browser_python", lambda: Path(sys.executable))


def test_an_empty_page_is_opened_in_the_browser_once(net, rt, tmp_path, monkeypatch):
    net.answer = lambda r: html(SHELL)
    reader(tmp_path, monkeypatch, """
        import json, os, sys
        open(os.path.join(os.path.dirname(__file__), "runs"), "a").write("x")
        assert "ANTHROPIC_API_KEY" not in os.environ and os.environ["CRAWL4AI_CHROMIUM_SANDBOX"] == "true"
        print("noise")
        print(json.dumps({"ok": True, "status": 200, "url": sys.argv[1], "title": "Fern shop", "text": "Boston fern $12 é " * 100}))
        """)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-key")

    async def go():
        first = await web.fetch_url(rt, {"url": "https://example.com/shop", "max_chars": 500})
        assert "Boston fern $12 é" in first and "start_char=500 and browser=true" in first and "Almost no text" not in first
        assert "Boston fern" in await web.fetch_url(rt, {"url": "https://example.com/shop", "start_char": 500})
    run(go())
    assert (tmp_path / "workforce" / "runs").read_text() == "x"


def test_without_the_browser_the_reader_is_told(net, rt, monkeypatch):
    net.answer = lambda r: html(SHELL)
    monkeypatch.setattr(web, "browser_python", lambda: None)

    async def go():
        assert "probably needs a real browser" in await web.fetch_url(rt, {"url": "https://example.com/shop"})
        assert "isn't available here" in await web.fetch_url(rt, {"url": "https://example.com/shop", "browser": True})
    run(go())


def test_a_browser_that_fails_or_hangs(net, rt, tmp_path, monkeypatch):
    net.answer = lambda r: html(SHELL)
    reader(tmp_path, monkeypatch, "import time; time.sleep(60)")
    monkeypatch.setattr(web, "BROWSER_S", 1)
    killed = []
    monkeypatch.setattr(web, "kill_tree", lambda p, group=False: (killed.append(p.returncode), p.returncode is None and p.kill()))

    async def go():
        assert "took too long" in await web.fetch_url(rt, {"url": "https://example.com/shop"})
        (tmp_path / "workforce" / "crawl_page.py").write_text(f"print({json.dumps(json.dumps({'ok': False, 'status': 403}))})")
        monkeypatch.setattr(web, "BROWSER_S", 30)
        with pytest.raises(ToolError, match="HTTP 403"):
            await web.fetch_url(rt, {"url": "https://example.com/shop", "browser": "true"})
        short = json.dumps({"ok": False, "status": 200, "url": "https://example.com/shop", "title": "", "text": "Closed today", "error": "x"})
        (tmp_path / "workforce" / "crawl_page.py").write_text(f"print({json.dumps(short)})")
        got = await web.fetch_url(rt, {"url": "https://example.com/shop", "browser": True})
        assert "Closed today" in got and "Very little text" in got
    run(go())
    assert len(killed) == 3 and killed[0] is None


def test_which_addresses_the_browser_may_reach():
    for ip in ("127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.1.1", "0.0.0.0", "::1", "fe80::1%4", "::ffff:127.0.0.1", "224.0.0.1",
               "64:ff9b::7f00:1", "::127.0.0.1", "::ffff:0:127.0.0.1", "fec0::1"):
        assert not crawl_page.public(ip), ip
    assert crawl_page.public("93.184.215.14") and crawl_page.public("2606:4700::1111")


def test_video_calls_cannot_go_around_the_proxy():
    """Chromium ignores a flag it doesn't know, so the name matters: with "force-" in front it did nothing."""
    assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in crawl_page.BROWSER_ARGS


def test_one_request_per_connection_whatever_the_site_says():
    async def go():
        seen = []

        async def site(r, w):          # says keep-alive and stays open
            seen.append(await r.readuntil(b"\r\n\r\n") + await r.readexactly(2))
            w.write(b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 200 OK\r\nConnection: keep-alive\r\nContent-Length: 2\r\n\r\nok")
            await w.drain()
            seen.append(await r.read(100))
            w.close()
        server = await asyncio.start_server(site, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        r, w = await asyncio.open_connection("127.0.0.1", await crawl_page.Proxy(allow_private=True).start())
        w.write(f"POST http://127.0.0.1:{port}/a HTTP/1.1\r\nContent-Length: 2\r\n\r\nhiGET http://other.example/ HTTP/1.1\r\n\r\n".encode())
        got = await asyncio.wait_for(r.readuntil(b"ok"), 10)
        assert b" 200 " in got and b"Connection: close" in got and b"keep-alive" not in got and b"103" not in got
        w.close()
        await asyncio.sleep(0.3)
        assert seen[0].endswith(b"hi") and seen[1:] == [b""]
        server.close()
    run(go())


def test_the_browsers_proxy_refuses_this_computer():
    async def go():
        reached = []

        async def local(r, w):
            reached.append(await r.readline())
            w.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi")
            await w.drain()
            w.close()
        server = await asyncio.start_server(local, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        async def ask(proxy, line):
            r, w = await asyncio.open_connection("127.0.0.1", proxy)
            w.write(f"{line} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            answer = await asyncio.wait_for(r.read(300), 10)
            w.close()
            return answer
        shut, opened = await crawl_page.Proxy().start(), await crawl_page.Proxy(allow_private=True).start()
        for line in (f"GET http://127.0.0.1:{port}/a", f"CONNECT 127.0.0.1:{port}", f"GET http://localhost:{port}/a", "GET file:///etc/passwd"):
            assert b" 403 " in await ask(shut, line), line
        assert not reached
        assert b" 200 " in await ask(opened, f"GET http://127.0.0.1:{port}/a?b=1") and reached == [b"GET /a?b=1 HTTP/1.1\r\n"]
        server.close()
    run(go())


@pytest.mark.parametrize("value", ["", "-1", "+2", "1_0", "2,2", "2 2", "1.0"])
def test_invalid_request_length(value):
    with pytest.raises(ValueError):
        crawl_page.Proxy._body_length(["Content-Length: " + value])


def test_request_length_must_be_unambiguous():
    length = crawl_page.Proxy._body_length
    assert length([]) == 0
    assert length(["Host: example.com", "content-length: 012\t"]) == 12
    for headers in (["Content-Length: 2", "CONTENT-LENGTH: 2"], ["Content-Length : 3"],
                    ["Transfer-Encoding: chunked"], ["Content-Length: 3", " 4"]):
        with pytest.raises(ValueError):
            length(headers)


def test_browser_needs_sandbox_support(monkeypatch):
    from types import SimpleNamespace
    manager = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "crawl4ai", SimpleNamespace(browser_manager=manager))
    with pytest.raises(RuntimeError, match="isolation"):
        crawl_page._require_sandbox()
    manager.chromium_sandbox_requested = lambda: False
    with pytest.raises(RuntimeError, match="isolation"):
        crawl_page._require_sandbox()
    manager.chromium_sandbox_requested = lambda: True
    crawl_page._require_sandbox()
