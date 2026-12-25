"""Internet access for research: web_search and fetch_url.

Search backends: duckduckgo (free, no key; default), searxng (self-hosted, free, private), brave (API key).
Fetches return readable text, and refuse private/LAN addresses unless allowed."""
from __future__ import annotations

import ipaddress
import os
import re
import socket
from html import unescape
from html.parser import HTMLParser
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from .. import errorlog
from .base import I, S, ToolError, make_registry

WEB_TOOLS, tool = make_registry()
UA = "Mozilla/5.0 (compatible; WorkforceResearch/0.1)"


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


async def _ddg(c: httpx.AsyncClient, q: str, n: int) -> list[dict]:
    r = await c.post("https://html.duckduckgo.com/html/", data={"q": q}, headers={"User-Agent": UA})
    r.raise_for_status()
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
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as c:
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


@tool("fetch_url", "Fetch a web page and return its readable text (scripts/menus removed). Long pages are truncated; "
      "use start_char to read further.",
      {"url": S("http(s) URL."), "start_char": I("Offset into the text. Default 0."), "max_chars": I("Default 12000.")}, ["url"])
async def fetch_url(rt, args):
    w = rt.cfg.get("web", {})
    url = args["url"].strip()
    _check_public(url, bool(w.get("allow_private")))
    rt.note_activity(f"Reading {url[:90]}")
    try:
        async with httpx.AsyncClient(timeout=25, follow_redirects=True, headers={"User-Agent": UA}) as c:
            r = await c.get(url)
    except httpx.HTTPError as e:
        raise ToolError(f"Fetch failed: {e}")
    _check_public(str(r.url), bool(w.get("allow_private")))   # redirects too
    ctype = r.headers.get("content-type", "")
    if r.status_code >= 400:
        raise ToolError(f"HTTP {r.status_code} for {url}")
    if "html" in ctype:
        title, text = html_to_text(r.text)
    elif ctype.startswith("text/") or "json" in ctype or "xml" in ctype:
        title, text = "", r.text
    else:
        return f"{url} is {ctype or 'binary'} ({len(r.content)} bytes); not readable as text."
    start = max(0, int(args.get("start_char", 0)))
    n = max(500, min(int(args.get("max_chars", w.get("max_fetch_chars", 12000))), 40000))
    chunk = text[start:start + n]
    more = f"\n…[{len(text) - start - n} more chars; use start_char={start + n}]" if len(text) > start + n else ""
    return f"# {title or url}\nSource: {r.url}\n\n{chunk}{more}"
