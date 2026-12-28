"""Read one web page in a real browser, for pages that are nearly empty until their scripts have run.

This file runs as its own program, with the Python that has Crawl4AI in it (`~/.workforce/crawl4ai`), and imports nothing
from Workforce: Crawl4AI brings some forty packages, and a browser that hangs or crashes must not take Workforce along.

    python -I crawl_page.py <url> <user agent> [--allow-private]      -> one line of JSON on stdout

A page's scripts can ask for any address, and the ones on this computer (Workforce itself, Ollama) need no password. So
everything the browser loads goes through the small proxy below, which connects only to public addresses. It looks a name
up once and connects to that very address, so a name that changes its answer in between gets nowhere either. Video-call
traffic (WebRTC) would go around a proxy: BROWSER_ARGS turns that off."""
import asyncio
import contextlib
import ipaddress
import json
import sys
from urllib.parse import urlsplit

PAGE_S, TOTAL_S = 30, 60
SETTLE_S = 1.5                  # after the page has loaded, for what its scripts still draw
MAX_CHARS = 400_000
BROWSER_ARGS = [
    "--proxy-bypass-list=<-loopback>",                                    # localhost goes through the proxy too
    "--webrtc-ip-handling-policy=disable_non_proxied_udp", "--disable-quic",
    "--disable-features=HttpsUpgrades,HttpsFirstBalancedMode,HttpsFirstBalancedModeAutoEnable"]      # plain http pages open
# IPv6 spellings of IPv4 addresses, and old local ones, that Python counts as public
ODD = [ipaddress.ip_network(n) for n in ("::/96", "::ffff:0:0:0/96", "64:ff9b::/96", "2002::/16", "fec0::/10")]


def public(ip: str) -> bool:
    a = ipaddress.ip_address(ip.split("%")[0])
    a = getattr(a, "ipv4_mapped", None) or a
    if a.version == 6 and any(a in n for n in ODD):
        return False
    return a.is_global and not a.is_multicast


class Proxy:
    def __init__(self, allow_private: bool = False):
        self.allow_private = allow_private
        self.server = None

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _addresses(self, host: str, port: int) -> list[str]:
        """Where this name leads, or nothing when any of it is private."""
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=1)      # SOCK_STREAM
        ips = [f[4][0] for f in found]
        if not self.allow_private and not all(public(ip) for ip in ips):
            return []
        return list(dict.fromkeys(ips))

    @staticmethod
    async def _connect(ips: list[str], port: int):
        for i, ip in enumerate(ips):          # a computer without IPv6 can still be given an IPv6 address first
            try:
                return await asyncio.wait_for(asyncio.open_connection(ip, port), 8)
            except (OSError, asyncio.TimeoutError):
                if i == len(ips) - 1:
                    raise

    async def _serve(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        up_w = None
        try:
            head = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), 20)
            lines = head.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ", 2)
            tunnel = method == "CONNECT"
            u = urlsplit("//" + target if tunnel else target)
            port = u.port or (443 if tunnel else 80)
            ips = await self._addresses(u.hostname or "", port) if tunnel or u.scheme == "http" else []
            if not ips:
                w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await w.drain()
                return
            try:
                up_r, up_w = await self._connect(ips, port)
            except (OSError, asyncio.TimeoutError):      # said outright, or the browser won't fall back from https to http
                w.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await w.drain()
                return
            if tunnel:
                w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await asyncio.gather(self._pipe(r, up_w), self._pipe(up_r, w))
            else:
                await self._one_request(lines, u, r, w, up_r, up_w)
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, IndexError):
            pass
        finally:
            for x in (w, up_w):
                if x:
                    x.close()

    async def _one_request(self, lines, u, r, w, up_r, up_w) -> None:
        """A plain http request and its answer. One per connection, whatever the site says: the next may be for another site."""
        method, _, version = lines[0].split(" ", 2)
        headers = lines[1:-2]
        length = self._body_length(headers)
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        up_w.write("\r\n".join([f"{method} {path} {version}", *self._closing(headers)]).encode("latin-1"))
        while length > 0 and (data := await r.read(min(length, 65536))):
            up_w.write(data)
            await up_w.drain()
            length -= len(data)

        async def until_gone():
            with contextlib.suppress(OSError):
                while await r.read(65536):        # anything more isn't passed on
                    pass
            up_w.close()

        async def answer():
            try:
                while True:
                    got = (await up_r.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
                    if not got[0].split(" ")[1:2][0].startswith("1"):      # 1xx: the real answer follows
                        break
                w.write("\r\n".join([got[0], *self._closing(got[1:-2])]).encode("latin-1"))
                await self._pipe(up_r, w)
            finally:
                w.close()
        await asyncio.gather(until_gone(), answer())

    @staticmethod
    def _body_length(headers: list[str]) -> int:
        """Accept one unambiguous decimal length before forwarding any request bytes."""
        length = None
        for line in headers:
            name, sep, value = line.partition(":")
            if not sep or not name or name != name.strip() or name.lower() == "transfer-encoding":
                raise ValueError("unsupported request header")
            if name.lower() == "content-length":
                value = value.strip(" \t")
                if length is not None or not value.isascii() or not value.isdecimal():
                    raise ValueError("invalid request body length")
                length = int(value)
        return length or 0

    @staticmethod
    def _closing(headers: list[str]) -> list[str]:
        return [*(x for x in headers if not x.lower().startswith(("connection:", "proxy-connection:", "keep-alive:"))),
                "Connection: close", "", ""]

    @staticmethod
    async def _pipe(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError):
            while data := await r.read(65536):
                w.write(data)
                await w.drain()
        w.close()


def _require_sandbox() -> None:
    # An older install can silently ignore CRAWL4AI_CHROMIUM_SANDBOX.
    from crawl4ai import browser_manager
    requested = getattr(browser_manager, "chromium_sandbox_requested", None)
    if not callable(requested) or not requested():
        raise RuntimeError("Browser isolation unavailable. Check the Crawl4AI installation against the setup guide.")


async def read(url: str, agent: str, allow_private: bool) -> dict:
    from crawl4ai import AsyncWebCrawler, BrowserConfig, CacheMode, CrawlerRunConfig
    _require_sandbox()
    port = await Proxy(allow_private).start()
    browser = BrowserConfig(
        headless=True, verbose=False, user_agent=agent, ignore_https_errors=False,      # it gives its own name
        extra_args=[f"--proxy-server=http://127.0.0.1:{port}", *BROWSER_ARGS])
    run = CrawlerRunConfig(cache_mode=CacheMode.BYPASS, verbose=False, wait_until="load", page_timeout=PAGE_S * 1000,
                           delay_before_return_html=SETTLE_S, excluded_tags=["nav", "footer", "header", "form"])
    async with AsyncWebCrawler(config=browser) as crawler:
        got = await crawler.arun(url, config=run)
    text = str(getattr(got.markdown, "raw_markdown", None) or got.markdown or "")
    return {"ok": bool(got.success), "status": got.status_code, "url": got.redirected_url or got.url,
            "title": (got.metadata or {}).get("title") or "", "text": text[:MAX_CHARS],
            "error": "" if got.success else str(got.error_message or "")[:500]}


def main() -> None:
    out, sys.stdout = sys.stdout, sys.stderr        # Crawl4AI's own messages must not land in the answer
    try:
        res = asyncio.run(asyncio.wait_for(read(sys.argv[1], sys.argv[2], "--allow-private" in sys.argv[3:]), TOTAL_S))
    except Exception as e:
        res = {"ok": False, "status": None, "error": f"{type(e).__name__}: {e}"[:500]}
    out.write(json.dumps(res) + "\n")
    out.flush()


if __name__ == "__main__":
    main()
