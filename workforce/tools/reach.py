"""Extra research sources, off until the owner turns them on in Setup (`reach.enabled`): YouTube and news or blog feeds.

YouTube is read with Agent Reach (https://github.com/Panniantong/Agent-Reach, MIT) and the yt-dlp that comes with it, in a
Python folder of their own (~/.workforce/agent-reach), run as a separate program. Only its YouTube channel is called. Its
own `setup` is never run (that writes skill files for other AI programs), and it gets a home folder of its own, so it finds
no saved logins, browser cookies or settings of yours. Feeds are read here: Agent Reach no longer has an RSS reader.

Nothing here signs in, posts, or gets round a site that refuses programs."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse
from xml.etree import ElementTree

import httpx

from .. import net
from .. import errorlog, winjob
from ..secrets import scrubbed_env
from .base import I, S, ToolError, make_registry
from .web import UA, _check_public, _check_status, html_to_text
from .workspace import kill_tree

REACH_TOOLS, tool = make_registry()
NAMES = ("youtube_search", "youtube_video", "youtube_transcript", "read_feed")

# The commit whose code was read before it was wired in. A newer one is read first.
SOURCE = "https://github.com/Panniantong/Agent-Reach/archive/57b2161a271a80f80e36611718e0ce4c14a08823.zip"
RUN_S = 90                            # one YouTube read, all told; Agent Reach is told to give up a little sooner
INSTALL_S = 600
FEED_S = 40
FEED_BYTES = 3 * 1024 * 1024
KEEP_S = 600                          # reading on in a transcript uses the same copy
_transcripts: dict[tuple, tuple[float, dict]] = {}
_turn: tuple | None = None            # (loop, semaphore): one YouTube read at a time, so the site isn't flooded


def on(cfg: dict) -> bool:
    """Switched on in Setup, and web access isn't off altogether."""
    return bool(cfg.get("reach", {}).get("enabled")) and bool(cfg.get("web", {}).get("enabled", True))


def offer(rt) -> None:
    """Give a worker who is already here these tools, or take them away: the switch needs no restart."""
    if rt.agent.kind != "worker" or rt.agent.role_tag == "comms":
        return
    for t in REACH_TOOLS:
        if on(rt.cfg):
            rt.tools[t.name] = t
        else:
            rt.tools.pop(t.name, None)


def folder() -> Path:
    return Path(os.path.expanduser("~")) / ".workforce" / "agent-reach"


def _venv_python() -> Path:
    return folder() / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def python() -> Path | None:
    """The Python that has Agent Reach in it. None when it isn't installed."""
    p = _venv_python()
    return p if p.is_file() and any(folder().glob("[Ll]ib/**/site-packages/agent_reach/cli.py")) else None


def install_commands() -> list[list[str]]:
    return [[sys.executable, "-m", "venv", str(folder())],
            [str(_venv_python()), "-m", "pip", "install", "--disable-pip-version-check", SOURCE]]


def _env() -> dict:
    """No secrets, and a home of its own: yt-dlp and Agent Reach look for settings and saved logins under these."""
    home = folder() / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in scrubbed_env().items() if not k.upper().startswith(("AGENT_REACH_", "YTDLP_", "XDG_"))}
    env.update(HOME=str(home), USERPROFILE=str(home), APPDATA=str(home / "AppData" / "Roaming"),
               LOCALAPPDATA=str(home / "AppData" / "Local"), XDG_CONFIG_HOME=str(home / ".config"),
               XDG_CACHE_HOME=str(home / ".cache"), AGENT_REACH_NO_CLOUD_HINT="1",
               REACH_API_SUPERVISED="1")     # its own children stay in this process group, so a timeout ends them too
    return env


def _no_window() -> dict:
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if os.name == "nt" else {"start_new_session": True}


async def _run(argv: list[str], limit: float, env: dict, note=None) -> tuple[int, str]:
    """Run a program with no window and no shell, and end it and what it started if it takes too long."""
    proc, held, home = None, None, env.get("HOME", "")
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, env=env, cwd=home if os.path.isdir(home) else None,      # whatever it writes, not in Workforce's folder
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if note else asyncio.subprocess.DEVNULL, **_no_window())
        held = winjob.hold(proc.pid)          # what it starts ends with it, whoever has exited first

        async def read() -> str:
            if note:
                async for line in proc.stdout:
                    note(line.decode("utf-8", "replace"))
                await proc.wait()
                return ""
            out, _ = await proc.communicate()
            return out.decode("utf-8", "replace")

        out = await asyncio.wait_for(read(), limit)
        return proc.returncode, out
    finally:
        if proc:
            kill_tree(proc, group=True)
            winjob.end(held)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)


async def install(job) -> None:
    """Put Agent Reach in its own folder (the Settings page's Install button)."""
    folder().parent.mkdir(parents=True, exist_ok=True)
    try:
        for argv in install_commands():
            code, _ = await _run(argv, INSTALL_S, scrubbed_env(), job.note)
            if code:
                return job.end(False, f"The installer stopped with exit code {code}.")
    except asyncio.TimeoutError:
        return job.end(False, "The installer took too long and was stopped.")
    except OSError as e:
        return job.end(False, f"Couldn't start the installer: {e}")
    job.end(bool(python()), "Finished." if python() else "It ran, but Agent Reach isn't there.")


def _why(error: dict) -> str:
    """Agent Reach's failure in our words. Its own hints tell the reader to sign in, which staff never do."""
    code, message = str(error.get("code", "")), str(error.get("message", ""))
    if code == "RATE_LIMITED":
        return "YouTube says there were too many requests. Don't try again for about an hour."
    if code == "PLATFORM_BLOCKED" or re.search(r"sign.?in|log.?in|cookie|members.only", message, re.I):
        return ("YouTube wants a sign-in or a check that a person is there. Workforce doesn't do either. Use another video "
                "or source, or say in your report that this one couldn't be read.")
    if code == "NOT_FOUND" or "is unavailable" in message:
        return f"Not found: {message[:200]}"
    if code == "TIMEOUT":
        return "YouTube took too long to answer."
    return f"The YouTube reader didn't work: {message[:200] or code or 'no reason given'}"


class _NotFound(ToolError):
    pass


async def _youtube(action: str, *args: str) -> list[dict]:
    """Agent Reach's `youtube <action>`: its items, or a ToolError."""
    global _turn
    py = python()
    if not py:
        raise ToolError("YouTube reading isn't installed on this computer. The boss can install it in Setup. Use web_search "
                        "and fetch_url instead.")
    loop = asyncio.get_running_loop()
    if _turn is None or _turn[0] is not loop:
        _turn = (loop, asyncio.Semaphore(1))
    argv = [str(py), "-I", "-X", "utf8", "-m", "agent_reach.cli", "youtube", action, *args, "--timeout", str(RUN_S - 15),
            # Named, so one broken video doesn't pause the reader for all of them. A "too many requests" pause still holds.
            "--backend", "yt-dlp"]
    async with _turn[1]:
        try:
            _, out = await _run(argv, RUN_S, _env())
            data = json.loads(out.strip().splitlines()[-1])
            if data["ok"]:
                return data["items"]
            error = data["error"]
        except asyncio.TimeoutError:
            raise ToolError("YouTube took too long to answer.")
        except (OSError, ValueError, IndexError, KeyError, TypeError) as e:
            errorlog.note("the YouTube reader", e)
            raise ToolError("The YouTube reader didn't work this time.")
    raise (_NotFound if error.get("code") == "NOT_FOUND" else ToolError)(_why(error))


def _text_arg(args: dict, key: str) -> str:
    value = str(args[key]).strip()
    if not value or value.startswith("-") or "\0" in value or len(value) > 500:
        raise ToolError(f"{key} must be 1-500 characters and not start with '-'.")
    return value


def _video_url(args: dict) -> str:
    """The one address we hand on, built from the video's id: never whatever else was in the link."""
    value = _text_arg(args, "video")
    vid = value if re.fullmatch(r"[\w-]{11}", value, re.A) else ""
    if not vid:
        u = urlparse(value if "://" in value else f"https://{value}")
        host, parts = (u.hostname or "").lower(), [p for p in u.path.split("/") if p]
        if u.scheme in ("http", "https") and host == "youtu.be":
            vid = parts[0] if parts else ""
        elif u.scheme in ("http", "https") and (host == "youtube.com" or host.endswith(".youtube.com")):
            vid = parts[1] if len(parts) > 1 and parts[0] in ("shorts", "live", "embed") else parse_qs(u.query).get("v", [""])[0]
    if not re.fullmatch(r"[\w-]{11}", vid, re.A):
        raise ToolError("video must be a YouTube video link or its 11-character id.")
    return f"https://www.youtube.com/watch?v={vid}"


def _ready(rt) -> None:
    if not on(rt.cfg):
        raise ToolError("These sources are switched off in Setup.")


def _facts(item: dict) -> str:
    raw = item.get("raw") or {}
    out = [item.get("author") or "", item.get("published_at") or ""]
    if isinstance(raw.get("duration"), (int, float)):
        m, s = divmod(int(raw["duration"]), 60)
        out.append(f"{m}:{s:02d} long")
    if isinstance(raw.get("view_count"), int):
        out.append(f"{raw['view_count']:,} views")
    return " · ".join(x for x in out if x)


@tool("youtube_search", "Search YouTube. Returns titles, links, channel, length and views. Follow up with youtube_transcript "
      "to get what is said in a video.",
      {"query": S("Search words."), "max_results": I("1-10, default 5.")}, ["query"])
async def youtube_search(rt, args):
    _ready(rt)
    query, n = _text_arg(args, "query"), max(1, min(int(args.get("max_results", 5)), 10))
    rt.note_activity(f"Searching YouTube: {query[:70]}")
    items = await _youtube("search", query, "--limit", str(n))
    if not items:
        return "No videos found. Try different words."
    return "\n".join(f"{i}. {x.get('title')}\n   {x.get('url')}\n   {_facts(x)}\n   {(x.get('text') or '')[:200]}"
                     for i, x in enumerate(items, 1))


@tool("youtube_video", "A YouTube video's title, channel, date, length, views and description.",
      {"video": S("Video link or 11-character id.")}, ["video"])
async def youtube_video(rt, args):
    _ready(rt)
    url = _video_url(args)
    _check_public(url, False)
    rt.note_activity(f"Reading {url}")
    items = await _youtube("read", url)
    if not items:
        raise ToolError("Nothing came back for that video.")
    x = items[0]
    return f"# {x.get('title')}\nSource: {url}\n{_facts(x)}\n\n{(x.get('text') or '')[:4000]}"


@tool("youtube_transcript", "What is said in a YouTube video, from its subtitles or automatic captions (which mishear names "
      "and numbers: check those). Long ones are cut; use start_char to read on.",
      {"video": S("Video link or 11-character id."), "language": S("Subtitle language such as en or es. Default: English, "
       "else the language spoken."), "start_char": I("Offset into the text. Default 0."), "max_chars": I("Default 12000.")},
      ["video"])
async def youtube_transcript(rt, args):
    _ready(rt)
    url = _video_url(args)
    lang = str(args.get("language") or "").strip()
    if lang and not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8}){0,2}", lang):
        raise ToolError("language is a code such as en, es or pt-BR.")
    _check_public(url, False)
    rt.note_activity(f"Reading the transcript of {url}")
    now = time.monotonic()
    for k in [k for k, (at, _) in _transcripts.items() if now - at > KEEP_S]:
        del _transcripts[k]
    if (url, lang) not in _transcripts:
        try:
            items = await _youtube("subtitle", url, "--lang", lang or "en")
        except _NotFound:
            if lang:
                raise
            items = await _youtube("subtitle", url)      # no English: Agent Reach's default takes the spoken language
        if not items or not items[0].get("text"):
            raise ToolError("That video has no subtitles or captions.")
        while len(_transcripts) >= 20:
            del _transcripts[next(iter(_transcripts))]
        _transcripts[url, lang] = (time.monotonic(), items[0])
    x = _transcripts[url, lang][1]
    text = re.sub(r"</?[ibu]>", "", x["text"])      # italics marks some subtitles carry
    start = max(0, int(args.get("start_char", 0)))
    n = max(500, min(int(args.get("max_chars", 12000)), 40000))
    more = f"\n…[{len(text) - start - n} more chars; use start_char={start + n}]" if len(text) > start + n else ""
    spoken = (x.get("raw") or {}).get("lang", "")
    return f"# {x.get('title')}\nSource: {url}\nSubtitles: {spoken}\n\n{text[start:start + n]}{more}"


async def _download(url: str, allow_private: bool) -> tuple[str, bytes]:
    """A feed's bytes. Every address, redirects included, is checked before it's asked for."""
    async with net.client(timeout=20, headers={"User-Agent": UA}) as c:
        for _ in range(6):
            _check_public(url, allow_private)
            async with c.stream("GET", url) as r:
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    continue
                _check_status(r.status_code, url)
                body = bytearray()
                async for chunk in r.aiter_bytes():
                    body += chunk
                    if len(body) > FEED_BYTES:
                        raise ToolError("That feed is too large to read.")
                return url, bytes(body)
    raise ToolError("Too many redirects.")


def _tag(el) -> str:
    return el.tag.rsplit("}", 1)[-1].lower() if isinstance(el.tag, str) else ""


def parse_feed(body: bytes) -> tuple[str, list[dict]]:
    """RSS, Atom and RSS 1.0: the feed's title and its entries."""
    head = body.replace(b"\0", b"")                      # UTF-16 too
    if b"<!ENTITY" in head:
        raise ToolError("That feed defines its own XML entities, so it isn't read.")
    try:
        root = ElementTree.fromstring(body)
    except (ElementTree.ParseError, ValueError, LookupError):
        raise ToolError("That address isn't an RSS or Atom feed. To read a page, use fetch_url.")
    if _tag(root) not in ("rss", "feed", "rdf"):
        raise ToolError("That address isn't an RSS or Atom feed. To read a page, use fetch_url.")
    channel = next((e for e in root if _tag(e) == "channel"), root)
    title = next(("".join(e.itertext()).strip() for e in channel if _tag(e) == "title"), "")
    entries = []
    for el in root.iter():
        if _tag(el) not in ("item", "entry"):
            continue
        row = {"title": "", "link": "", "date": "", "text": ""}
        for child in el:
            name, value = _tag(child), "".join(child.itertext()).strip()
            if name == "title":
                row["title"] = value
            elif name == "link":
                if child.get("rel", "alternate") == "alternate":
                    row["link"] = child.get("href") or value or row["link"]
            elif name in ("pubdate", "published", "date") or (name == "updated" and not row["date"]):
                row["date"] = value
            elif name in ("description", "summary", "content", "encoded") and len(value) > len(row["text"]):
                row["text"] = value
        row["text"] = html_to_text(row["text"])[1]
        entries.append(row)
    return title, entries


@tool("read_feed", "Read a news site's or blog's RSS or Atom feed: its latest entries with dates, links and summaries. Follow "
      "a link with fetch_url to read the whole piece.",
      {"url": S("Address of the feed."), "max_items": I("1-30, default 10.")}, ["url"])
async def read_feed(rt, args):
    _ready(rt)
    url = _text_arg(args, "url")
    n = max(1, min(int(args.get("max_items", 10)), 30))
    rt.note_activity(f"Reading the feed {url[:80]}")
    try:
        final, body = await asyncio.wait_for(_download(url, bool(rt.cfg.get("web", {}).get("allow_private"))), FEED_S)
    except asyncio.TimeoutError:
        raise ToolError("The feed took too long to download.")
    except httpx.HTTPError as e:
        raise ToolError(f"Fetch failed: {e}")
    title, entries = parse_feed(body)
    if not entries:
        return f"# {title or url}\nSource: {final}\n\nThe feed has no entries."
    return f"# {title or url}\nSource: {final}\n{len(entries)} entries; showing {min(n, len(entries))}.\n\n" + "\n\n".join(
        f"{i}. {x['title']}\n   {x['link']}\n   {x['date']}\n   {x['text'][:400]}" for i, x in enumerate(entries[:n], 1))
