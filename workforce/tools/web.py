"""Internet access for research: web_search and fetch_url.

Search backends: duckduckgo (free, no key; default), searxng (self-hosted, free, private), brave (API key).
Fetches return readable text, and refuse private/LAN addresses unless allowed. A page that is nearly empty until its scripts
have run is read again in a real browser when Crawl4AI is installed (crawl_page.py). A site that refuses programs is left
alone: we say who we are, and look for the answer elsewhere."""
from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
import random
import re
import socket
import subprocess
import time
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from .. import net
from .. import __version__, errorlog, winjob
from ..secrets import scrubbed_env
from .base import B, I, S, ToolError, make_registry
from .improve import said_yes
from .workspace import kill_tree

WEB_TOOLS, tool = make_registry()
UA = f"Mozilla/5.0 (compatible; Workforce/{__version__})"
# These ask programs for a way to reach whoever runs them, and refuse those without one:
# https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy
WIKIMEDIA = ("wikipedia.org", "wikimedia.org", "wiktionary.org", "wikidata.org", "wikivoyage.org", "wikibooks.org",
             "wikisource.org", "wikiquote.org", "wikiversity.org", "mediawiki.org")
WAIT_FOR_SITE_S = 90
REFUSED = (401, 403, 429, 451)

DDG_GAP_S = 4.0                       # between searches, for everyone on this computer together
DDG_REST_S, DDG_REST_MAX_S = 60, 900  # after DuckDuckGo says "too many", doubling while it goes on
_ddg_next = _ddg_blocked_until = 0.0
_ddg_rest = DDG_REST_S

FEW_CHARS = 300                       # a page with scripts and less text than this gets a second look in the browser
BROWSER_S = 90                        # crawl_page.py gives up by itself before this
BROWSER_KEEP_S = 600                  # reading on (start_char) uses the same copy of the page
_browser_pages: dict[tuple, tuple[float, dict]] = {}
THIN = ("\n(Very little text: the page may be incomplete. If it asks visitors to prove they're human, leave this site alone.)")
_browser_turn: tuple | None = None    # (loop, semaphore): one browser at a time, they are heavy


class _Text(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "header", "form", "iframe"}
    BLOCK = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article", "table", "ul", "ol"}

    def __init__(self):
        super().__init__()
        self.out: list[str] = []
        self.skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        if tag == "title":
            self._in_title = True
        if tag in self.BLOCK:
            self.out.append("\n")
        if tag in ("h1", "h2", "h3"):
            self.out.append("## ")
        if tag == "li":
            self.out.append("- ")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self.skip:
            self.out.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    p = _Text()
    try:
        p.feed(html)
    except Exception as e:
        errorlog.note("reading a web page", e)
    text = re.sub(r"[ \t\r\f\v]+", " ", "".join(p.out))
    text = re.sub(r"(?m)^ ?(?:-|#{1,6}) ?$", "", text)      # list items and headings with nothing in them: menus are full of these
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return p.title.strip(), text


def _check_public(url: str, allow_private: bool) -> None:
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ToolError("Only http(s) URLs can be fetched.")
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(u.hostname, None)
    except socket.gaierror:
        raise ToolError(f"Can't resolve {u.hostname}.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise ToolError(f"{u.hostname} is a private/local address; fetching it is disabled (web.allow_private).")


def _ddg_resting() -> None:
    left = _ddg_blocked_until - time.monotonic()
    if left > 0:
        raise ToolError(f"DuckDuckGo is refusing searches from this computer for now (too many at once). This does NOT mean "
                        f"there are no results, and other wording won't help. Search again in about {max(1, round(left / 60))} "
                        "min; until then read pages you already know with fetch_url, or go on with what you have and say what "
                        "you couldn't look up.")


async def _ddg(c: httpx.AsyncClient, q: str, n: int) -> list[dict]:
    global _ddg_next, _ddg_blocked_until, _ddg_rest
    _ddg_resting()
    now = time.monotonic()
    wait, _ddg_next = max(0.0, _ddg_next - now), max(_ddg_next, now) + DDG_GAP_S
    if wait:
        await asyncio.sleep(wait)
        _ddg_resting()                # someone ahead in the line may have been refused meanwhile
    r = await c.post("https://html.duckduckgo.com/html/", data={"q": q}, headers={"User-Agent": UA})
    hits = 'class="result__a"' in r.text        # the page repeats the query, so go by its markup, not by words in it
    none = not hits and re.search(r"""class=["'][^"']*\bno-results?\b""", r.text)
    puzzle = not hits and not none and re.search(r"""class=["'][^"']*\banomaly-modal""", r.text)
    if r.status_code in (202, 403, 429) or puzzle:      # 202: it wants a person to solve a puzzle
        now = time.monotonic()
        if now >= _ddg_blocked_until:         # searches already on their way when the first was refused don't add to the rest
            _ddg_blocked_until, _ddg_rest = now + _ddg_rest, min(_ddg_rest * 2, DDG_REST_MAX_S)
        _ddg_resting()
    r.raise_for_status()
    _ddg_rest = DDG_REST_S
    if not hits and not none:
        raise ToolError("Search failed (duckduckgo): it answered with a page that has no result list. This does NOT mean there "
                        "are no results.")
    out = []
    for m in re.finditer(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>(.*?)(?=<a[^>]+class="result__a"|$)', r.text, re.S):
        href, title, rest = m.groups()
        if "uddg=" in href:
            href = unquote(parse_qs(urlparse(href).query).get("uddg", [href])[0])
        snip = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', rest, re.S)
        out.append({"title": unescape(re.sub("<[^>]+>", "", title)).strip(), "url": href,
                    "snippet": unescape(re.sub("<[^>]+>", "", snip.group(1))).strip() if snip else ""})
        if len(out) >= n:
            break
    return out


async def _searxng(c: httpx.AsyncClient, base: str, q: str, n: int) -> list[dict]:
    r = await c.get(f"{base.rstrip('/')}/search", params={"q": q, "format": "json"}, headers={"User-Agent": UA})
    r.raise_for_status()
    return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("content", "")}
            for x in r.json().get("results", [])[:n]]


async def _brave(c: httpx.AsyncClient, key: str, q: str, n: int) -> list[dict]:
    r = await c.get("https://api.search.brave.com/res/v1/web/search", params={"q": q, "count": n},
                    headers={"X-Subscription-Token": key, "Accept": "application/json"})
    r.raise_for_status()
    return [{"title": x.get("title", ""), "url": x.get("url", ""), "snippet": x.get("description", "")}
            for x in r.json().get("web", {}).get("results", [])[:n]]


@tool("web_search", "Search the web. Returns titles, URLs and snippets. Follow up with fetch_url to read a page. "
      "Use several specific queries for research; cite URLs in your deliverables.",
      {"query": S("Search query."), "max_results": I("1-15, default 8.")}, ["query"])
async def web_search(rt, args):
    w = rt.cfg.get("web", {})
    n = max(1, min(int(args.get("max_results", 8)), 15))
    backend = w.get("search", "duckduckgo")
    rt.note_activity(f"Searching: {args['query'][:80]}")
    try:
        async with net.client(timeout=20, follow_redirects=True) as c:
            if backend == "searxng":
                res = await _searxng(c, w.get("searxng_url", "http://localhost:8080"), args["query"], n)
            elif backend == "brave":
                key = os.environ.get(w.get("brave_api_key_env", "BRAVE_API_KEY"), "")
                if not key:
                    raise ToolError("Brave search needs an API key in BRAVE_API_KEY.")
                res = await _brave(c, key, args["query"], n)
            else:
                res = await _ddg(c, args["query"], n)
    except httpx.HTTPError as e:
        raise ToolError(f"Search failed ({backend}): {e}")
    if not res:
        return "No results. Try different wording."
    return "\n".join(f"{i}. {x['title']}\n   {x['url']}\n   {x['snippet'][:300]}" for i, x in enumerate(res, 1))


def _agent(url: str, w: dict) -> str:
    """Who we say we are. The owner's contact address goes to Wikipedia and its sister sites only, and only once it's set."""
    host = (urlparse(url).hostname or "").lower()
    contact = re.sub(r"[^\x21-\x7e]|[()]", "", str(w.get("contact") or ""))[:200]
    if contact and any(host == d or host.endswith("." + d) for d in WIKIMEDIA):
        return f"Workforce/{__version__} ({contact}) httpx/{httpx.__version__}"
    return UA


async def _get(url: str, w: dict, private: bool) -> httpx.Response:
    """One page. Every redirect is checked before it is followed, and only Wikipedia's own addresses see the contact."""
    try:
        async with net.client(timeout=25, follow_redirects=False) as c:
            for _ in range(10):
                r = await c.get(url, headers={"User-Agent": _agent(url, w)})
                if not r.next_request:
                    return r
                url = str(r.next_request.url)
                _check_public(url, private)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise ToolError(f"Fetch failed: {e}")
    raise ToolError("Fetch failed: this address keeps sending visitors on to another one.")


def browser_python() -> Path | None:
    """The Python that has Crawl4AI in it: its own folder, apart from Workforce's packages. None when not installed."""
    home = Path(os.path.expanduser("~")) / ".workforce" / "crawl4ai"
    p = home / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return p if p.is_file() else None


async def _my_turn(rt, turn: asyncio.Semaphore) -> None:
    """Wait for the browser. Waiting in line isn't being stuck."""
    if turn.locked():
        rt.note_activity("Waiting for the browser: someone else is reading a page")
    while True:
        try:
            return await asyncio.wait_for(turn.acquire(), 60)
        except asyncio.TimeoutError:
            rt.touch()


async def _browse(rt, url: str, allow_private: bool) -> dict:
    """{"status", "url", "title", "text", "thin"} of a page read in a real browser (crawl_page.py). ToolError when it can't
    be, or when the site refuses."""
    global _browser_turn
    python = browser_python()
    if not python:
        raise ToolError("The browser reader isn't installed on this computer.")
    key = (url, allow_private)
    loop = asyncio.get_running_loop()
    if _browser_turn is None or _browser_turn[0] is not loop:
        _browser_turn = (loop, asyncio.Semaphore(1))
    turn = _browser_turn[1]
    await _my_turn(rt, turn)
    try:
        rt.touch()
        now = time.monotonic()
        for k in [k for k, (at, _) in _browser_pages.items() if now - at > BROWSER_KEEP_S]:
            del _browser_pages[k]
        if key in _browser_pages:
            return _browser_pages[key][1]
        env = {**scrubbed_env(), "CRAWL4_AI_BASE_DIRECTORY": str(python.parent.parent), "CRAWL4AI_NO_CLOUD_NOTICE": "1",
               "CRAWL4AI_CHROMIUM_SANDBOX": "true"}       # its default is a browser without the sandbox
        kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {"start_new_session": True}
        argv = [str(python), "-I", "-X", "utf8", str(Path(__file__).resolve().parent.parent / "crawl_page.py"), url, UA]
        proc = held = None
        try:
            proc = await asyncio.create_subprocess_exec(*argv, *(["--allow-private"] if allow_private else []), env=env,
                                                        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL, **kw)
            held = winjob.hold(proc.pid)          # the browser it starts ends with it, whoever has exited first
            out, _ = await asyncio.wait_for(proc.communicate(), BROWSER_S)
            page = json.loads(out.decode("utf-8", "replace").strip().splitlines()[-1])
        except asyncio.TimeoutError:
            raise ToolError("The browser reader took too long on this page.")
        except (OSError, ValueError, IndexError) as e:
            errorlog.note("the browser reader", e)
            raise ToolError("The browser reader didn't work on this page.")
        finally:
            if proc:
                kill_tree(proc, group=True)       # also a browser left behind by a reader that has exited
                winjob.end(held)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(proc.wait(), 5)
        _check_status(page.get("status") or 0, url)
        text = str(page.get("text") or "").strip()
        if str(page.get("url")).startswith("chrome-error:") or not (page.get("ok") or text):
            raise ToolError(f"The browser couldn't open this page: {str(page.get('error'))[:200]}")
        page["thin"] = not page.get("ok") or len(text) < FEW_CHARS        # Crawl4AI calls any short page "blocked"
        while len(_browser_pages) >= 20:
            del _browser_pages[next(iter(_browser_pages))]
        _browser_pages[key] = (time.monotonic(), page)
        return page
    finally:
        turn.release()


def _wait_s(code: int, headers) -> int:
    """How long a site asks to wait when it had too many requests: 0 when it doesn't say, -1 when it isn't about that."""
    h = headers or {}
    if code not in (403, 429) or not (h.get("retry-after") or h.get("x-ratelimit-remaining") == "0"):
        return -1
    after, reset = str(h.get("retry-after") or ""), str(h.get("x-ratelimit-reset") or "")
    return max(0, int(after) if after.isdigit() else int(reset) - int(time.time()) if reset.isdigit() else 0)


async def _get_in_turn(rt, url: str, w: dict, private: bool) -> httpx.Response:
    """GitHub allows this computer about ten searches a minute, for all staff together. When a site says how long to wait
    and it's short, wait and ask once more: staff have no way to wait themselves, and gave up."""
    r = await _get(url, w, private)
    s = _wait_s(r.status_code, r.headers)
    if not 0 < s <= WAIT_FOR_SITE_S:
        return r
    end = time.monotonic() + s + 1 + random.random() * 5         # not everyone who waited at the same moment
    while (left := end - time.monotonic()) > 0:
        rt.note_activity(f"Waiting {int(left) + 1} seconds: {urlparse(url).hostname} had too many requests")
        await asyncio.sleep(min(left, 10))
    return await _get(url, w, private)


def _check_status(code: int, url: str, headers=None) -> None:
    if (s := _wait_s(code, headers)) >= 0:
        raise ToolError(f"HTTP {code} for {url}. Too many requests for now; the site itself is fine. Try again " +
                        (f"in {s} seconds." if s > 0 else "in a few minutes."))
    if code in REFUSED:
        raise ToolError(f"HTTP {code} for {url}. This site refuses automated reading" + (" for now" if code == 429 else "") +
                        ". Don't try its other pages: find the same facts on another site, or say in your report that this one "
                        "couldn't be read.")
    if code >= 400:
        raise ToolError(f"HTTP {code} for {url}")


def _repos(text: str) -> str:
    """GitHub's repository search, without the hundred addresses it lists for each: whole, it doesn't fit in one answer."""
    try:
        d = json.loads(text)
        return "\n".join([f"{d['total_count']} found"] + [
            f"- {x['full_name']}: {x['html_url']}\n  licence {(x.get('license') or {}).get('spdx_id') or 'NONE STATED'}, last change "
            f"{str(x.get('pushed_at'))[:10]}, {x.get('stargazers_count')} stars{', ARCHIVED' if x.get('archived') else ''}\n  "
            f"{str(x.get('description') or '')[:300]}" for x in d["items"]])
    except (ValueError, KeyError, TypeError, AttributeError):
        return text


@tool("fetch_url", "Fetch a web page and return its readable text (scripts/menus removed). Long pages are truncated; "
      "use start_char to read further. A page that is almost empty without its scripts is opened in a real browser by itself.",
      {"url": S("http(s) URL."), "start_char": I("Offset into the text. Default 0."), "max_chars": I("Default 12000."),
       "browser": B("Open it in a real browser. Slower: only when an earlier read of this page lacked something it should show, "
                    "such as prices or a list.")}, ["url"])
async def fetch_url(rt, args):
    w = rt.cfg.get("web", {})
    url, private = args["url"].strip(), bool(w.get("allow_private"))
    may_browse = w.get("browser", True) and browser_python()
    _check_public(url, private)
    rt.note_activity(f"Reading {url[:90]}")
    note = ""
    page = None
    if said_yes(args.get("browser")):
        if may_browse:
            page = await _browse(rt, url, private)
        else:
            note = "\n(The browser reader isn't available here, so this is the page without its scripts.)"
    if page:
        final, title, text, note = page["url"], page["title"], page["text"], THIN if page["thin"] else ""
    else:
        r = await _get_in_turn(rt, url, w, private)
        final = str(r.url)
        _check_status(r.status_code, url, r.headers)
        ctype = r.headers.get("content-type", "")
        if "html" in ctype:
            title, text = html_to_text(r.text)
            if len(text) < FEW_CHARS and "<script" in r.text.lower() and not note:
                note = "\n(Almost no text: this page probably needs a real browser. Don't take it as an empty page.)"
                if may_browse:
                    rt.note_activity(f"Opening {url[:80]} in a browser")
                    try:
                        page = await _browse(rt, url, private)
                    except ToolError as e:
                        note = f"\n(Almost no text without the page's scripts. {e})"
                    else:
                        note = THIN if page["thin"] else ""
                        if len(page["text"]) > len(text):
                            final, title, text = page["url"], page["title"] or title, page["text"]
        elif ctype.startswith("text/") or "json" in ctype or "xml" in ctype:
            title, text = "", r.text
            if final.startswith("https://api.github.com/search/repositories"):
                text = _repos(text)
        else:
            return f"{url} is {ctype or 'binary'} ({len(r.content)} bytes); not readable as text."
    start = max(0, int(args.get("start_char", 0)))
    n = max(500, min(int(args.get("max_chars", w.get("max_fetch_chars", 12000))), 40000))
    chunk = text[start:start + n]
    more = f"\n…[{len(text) - start - n} more chars; use start_char={start + n}{' and browser=true' if page else ''}]" if len(text) > start + n else ""
    return f"# {title or url}\nSource: {final}{note}\n\n{chunk}{more}"
