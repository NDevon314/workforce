"""Read a Nimbalyst share link (https://share.nimbalyst.com/share/<id>#key=<key>).

Nimbalyst encrypts a shared session or file on the sharer's computer with AES-256-GCM and uploads only the
ciphertext. The key travels in the link's #fragment, which browsers never send to a server. Workforce does
the same as Nimbalyst's own viewer: it downloads the encrypted bytes from <origin>/share/<id>/content and
decrypts them here, on the computer running Workforce. The key and the full link are never logged, stored or
sent anywhere; only the share id is kept.

Layout of the encrypted bytes: IV (12 bytes) || ciphertext || GCM tag (16 bytes), no associated data.
The plaintext of a shared session is the HTML page Nimbalyst's session exporter writes; a shared file is
either HTML or the file's raw text.
"""
from __future__ import annotations

import base64
import binascii
import re
import time
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from . import net
from .secrets import redact

MAX_BYTES = 50 * 1024 ** 2
MAX_TEXT = 20000           # per message kept
MAX_MESSAGES = 3000
SHARE_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
TIMEOUT = httpx.Timeout(30.0, connect=10.0)


class ShareError(Exception):
    """A friendly message for the person, and the HTTP status the API should answer with."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- the link
def allowed_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host == "nimbalyst.com" or host.endswith(".nimbalyst.com")


def parse_share_url(url: str) -> tuple[str, str, bytes]:
    """(origin, share_id, key) from a share link. Raises ShareError for anything that isn't one."""
    url = (url or "").strip()
    if not url:
        raise ShareError("Paste a Nimbalyst share link.")
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ShareError("That isn't a valid link.")
    if parts.scheme != "https":
        raise ShareError("Nimbalyst share links start with https://.")
    if not host or not allowed_host(host) or parts.username or parts.password or port not in (None, 443):
        raise ShareError("That isn't a Nimbalyst share link. It should look like https://share.nimbalyst.com/share/…#key=…")
    m = re.fullmatch(r"/share/([^/]+)/?", parts.path or "")
    if not m or not SHARE_ID.match(m.group(1)):
        raise ShareError("That link doesn't point to a share. It should look like https://share.nimbalyst.com/share/…#key=…")
    key_text = ""
    for piece in (parts.fragment or "").split("&"):
        if piece.startswith("key="):
            key_text = piece[4:]
    if not key_text:
        raise ShareError("The link is missing its #key=… part. Copy the whole link from Nimbalyst.")
    try:
        key = base64.urlsafe_b64decode(key_text + "=" * (-len(key_text) % 4))
    except (binascii.Error, ValueError):
        key = b""
    if len(key) != 32 or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", key_text):
        raise ShareError("The #key=… part of the link is cut off or damaged. Copy the whole link from Nimbalyst again.")
    return f"https://{host.lower().rstrip('.')}", m.group(1), key


# --------------------------------------------------------------------------- download and decrypt
def decrypt(blob: bytes, key: bytes) -> str:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    if len(blob) < 12 + 16:
        raise ShareError("The share Nimbalyst sent back is empty or damaged.", 502)
    try:
        plain = AESGCM(key).decrypt(blob[:12], blob[12:], None)
    except InvalidTag:
        raise ShareError("The key in the link doesn't open this share. Copy the whole link from Nimbalyst again; "
                         "if the share was updated since, ask for a new link.")
    return plain.decode("utf-8", errors="replace")


async def download(origin: str, share_id: str, client: httpx.AsyncClient | None = None) -> bytes:
    """The encrypted bytes, following redirects only to other Nimbalyst hosts."""
    own = client is None
    client = client or net.client(timeout=TIMEOUT, follow_redirects=False)
    url = f"{origin}/share/{share_id}/content"
    try:
        for _ in range(4):
            async with client.stream("GET", url, headers={"Accept": "application/octet-stream"}) as r:
                if r.status_code in (301, 302, 303, 307, 308):
                    nxt = httpx.URL(url).join(r.headers.get("location", ""))
                    if nxt.scheme != "https" or not allowed_host(nxt.host):
                        raise ShareError("Nimbalyst redirected the download somewhere unexpected, so Workforce stopped.", 502)
                    url = str(nxt)
                    continue
                if r.status_code in (404, 410):
                    raise ShareError("That share was deleted or has expired. Ask for a new link.")
                if r.status_code in (401, 403):
                    raise ShareError("Nimbalyst wouldn't hand out that share. It may be private or revoked.")
                if r.status_code >= 400:
                    raise ShareError(f"Nimbalyst's share server answered with an error ({r.status_code}). Try again in a minute.", 502)
                size = int(r.headers.get("content-length") or 0)
                if size > MAX_BYTES:
                    raise ShareError("That share is over 50 MB, too large to import.", 413)
                chunks, total = [], 0
                async for chunk in r.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise ShareError("That share is over 50 MB, too large to import.", 413)
                    chunks.append(chunk)
                return b"".join(chunks)
        raise ShareError("Nimbalyst redirected the download too many times.", 502)
    except httpx.TimeoutException:
        raise ShareError("Nimbalyst's share server didn't answer in time. Check the internet connection and try again.", 502)
    except httpx.HTTPError:
        raise ShareError("Couldn't reach Nimbalyst's share server. Check the internet connection and try again.", 502)
    finally:
        if own:
            await client.aclose()


async def fetch_share(url: str, client: httpx.AsyncClient | None = None) -> dict:
    """Download, decrypt and read a share link. The result holds the share id, never the key."""
    origin, share_id, key = parse_share_url(url)
    blob = await download(origin, share_id, client)
    share = parse_session_html(decrypt(blob, key))
    share["share_id"] = share_id
    share["host"] = origin.split("://", 1)[1]
    share["fetched"] = time.strftime("%Y-%m-%d")
    return share


# --------------------------------------------------------------------------- the decrypted page
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
SKIP = {"script", "style", "head", "svg", "button", "noscript", "template"}
BLOCK = {"p", "div", "section", "article", "main", "header", "footer", "ul", "ol", "table", "tr", "blockquote",
         "details", "summary", "h1", "h2", "h3", "h4", "h5", "h6", "dl", "dt", "dd", "figure", "hr", "nav"}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag: str, attrs: dict | None = None, parent: "Node | None" = None):
        self.tag, self.attrs, self.children, self.parent = tag, attrs or {}, [], parent

    @property
    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").split())

    def find_all(self, pred) -> list["Node"]:
        out, stack = [], list(reversed(self.children))
        while stack:
            n = stack.pop()
            if isinstance(n, Node):
                if pred(n):
                    out.append(n)
                stack.extend(reversed(n.children))
        return out

    def find(self, pred) -> "Node | None":
        found = self.find_all(pred)
        return found[0] if found else None


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        node = Node(tag, {k: (v or "") for k, v in attrs}, self.cur)
        self.cur.children.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        self.cur.children.append(Node(tag, {k: (v or "") for k, v in attrs}, self.cur))

    def handle_endtag(self, tag):
        n = self.cur
        while n is not None and n.tag != tag:
            n = n.parent
        if n is not None and n.parent is not None:
            self.cur = n.parent

    def handle_data(self, data):
        self.cur.children.append(data)


def _raw(node) -> str:
    if isinstance(node, str):
        return node
    if node.tag == "br":
        return "\n"
    return "".join(_raw(c) for c in node.children)


def _flat(node) -> str:
    return " ".join(_raw(node).split())


def to_text(node: Node) -> str:
    """Readable plain text with Markdown touches: fenced code, list bullets and heading marks."""
    out: list[str] = []

    def walk(n, list_kind: str | None = None):
        if isinstance(n, str):
            out.append(re.sub(r"\s+", " ", n))
            return
        tag = n.tag
        if tag in SKIP:
            return
        if tag == "br":
            out.append("\n")
            return
        if tag == "pre":
            code = n.find(lambda c: c.tag == "code")
            lang = next((c[9:] for c in (code.classes if code else set()) if c.startswith("language-")), "")
            out.append(f"\n\n```{lang}\n{_raw(n).strip(chr(10))}\n```\n\n")
            return
        if tag == "code":
            out.append("`" + _raw(n) + "`")
            return
        if tag == "img":
            alt = n.attrs.get("alt", "").strip()
            if alt:
                out.append(f"[image: {alt}]")
            return
        if tag == "li":
            out.append("\n" + ("1. " if list_kind == "ol" else "- "))
            for c in n.children:
                walk(c, list_kind)
            return
        if tag in ("td", "th"):
            out.append(" | ")
        if tag in BLOCK:
            out.append("\n\n")
            if tag[0] == "h" and tag[1:].isdigit():
                out.append("#" * int(tag[1:]) + " ")
            if tag == "blockquote":
                out.append("> ")
        kind = tag if tag in ("ul", "ol") else list_kind
        for c in n.children:
            walk(c, kind)
        if tag in BLOCK:
            out.append("\n\n")

    walk(node)
    text = "".join(out)
    lines, fenced, bullet = [], False, ""
    for line in text.split("\n"):
        if line.strip().startswith("```"):
            fenced = not fenced
            lines.append(line.strip())
        elif fenced:
            lines.append(line)
        else:
            line = re.sub(r" {2,}", " ", line).strip()
            if line in ("-", "1."):   # a loose list item (<li><p>…) leaves its bullet alone: join it to the text
                bullet = line + " "
            elif line or not bullet:
                lines.append(bullet + line)
                bullet = ""
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _is_message(n: Node) -> bool:
    c = n.classes
    return "message" in c and bool(c & {"user", "assistant"})


def _message(node: Node) -> dict:
    role = "user" if "user" in node.classes else "assistant"
    parts = []
    content = node.find(lambda n: "message-content" in n.classes)
    if content is not None:
        parts.append(to_text(content))
    err = node.find(lambda n: "message-error" in n.classes)
    if err is not None and _flat(err):
        parts.append("Error: " + _flat(err))
    tools = []
    for card in node.find_all(lambda n: n.tag == "details" and "tool-card" in n.classes):
        if any(isinstance(p, Node) and "tool-card" in p.classes for p in _ancestors(card, node)):
            continue   # a sub-agent's nested tools: the top card is enough
        name = card.find(lambda n: "tool-name" in n.classes)
        if name is not None and _flat(name):
            tools.append(f"[used tool: {_flat(name)}]")
    for e in node.find_all(lambda n: "edit-file" in n.classes):
        if _flat(e):
            tools.append(f"[edited: {_flat(e)}]")
    text = "\n\n".join(p for p in parts if p)
    if not text and tools:
        return {"role": "tool", "text": "; ".join(t.strip("[]") for t in tools)[:MAX_TEXT]}
    if tools:
        text = (text + "\n\n" + "\n".join(tools)).strip()
    return {"role": role, "text": text[:MAX_TEXT]}


def _ancestors(node: Node, stop: Node):
    p = node.parent
    while p is not None and p is not stop:
        yield p
        p = p.parent


def _looks_like_html(text: str) -> bool:
    head = text.lstrip()[:2000].lower()
    return head.startswith("<!doctype html") or "<html" in head or "<body" in head


def parse_session_html(text: str) -> dict:
    """{kind: session|file, title, provider, messages[{role, text}], text} from a share's plaintext."""
    if not _looks_like_html(text):
        body = text.strip()
        first = next((l.strip("# ").strip() for l in body.splitlines() if l.strip()), "")
        return {"kind": "file", "title": redact(first[:140]) or "Shared file", "provider": "",
                "messages": [], "text": redact(body)}
    p = _Tree()
    p.feed(text)
    p.close()
    root = p.root
    header = root.find(lambda n: n.tag == "header" and "session-header" in n.classes)
    h1 = (header or root).find(lambda n: n.tag == "h1")
    title = _flat(h1) if h1 is not None else ""
    if not title:
        t = root.find(lambda n: n.tag == "title")
        title = re.sub(r"\s*[\u2013-]\s*Nimbalyst Export\s*$", "", _flat(t)) if t is not None else ""
    provider = ""
    for item in root.find_all(lambda n: "meta-item" in n.classes):
        s = _flat(item)
        if s.lower().startswith("provider:"):
            provider = s.split(":", 1)[1].strip()
    messages = [m for m in (_message(n) for n in root.find_all(_is_message)) if m["text"]][:MAX_MESSAGES]
    if messages:
        for m in messages:
            m["text"] = redact(m["text"])
        return {"kind": "session", "title": redact(title[:140]) or "Shared Nimbalyst session",
                "provider": provider[:120], "messages": messages, "text": ""}
    body = root.find(lambda n: n.tag == "body") or root
    return {"kind": "file", "title": redact(title[:140]) or "Shared file", "provider": "",
            "messages": [], "text": redact(to_text(body))}


# --------------------------------------------------------------------------- using it
def events(share: dict) -> list[dict]:
    """The share as importer events (role/text), so the importer's helpers work on it."""
    if share["messages"]:
        return share["messages"]
    return [{"role": "user", "text": share["text"][:MAX_TEXT]}] if share.get("text") else []


def message_count(share: dict) -> int:
    return sum(1 for m in share["messages"] if m["role"] in ("user", "assistant"))


def share_markdown(share: dict) -> str:
    from .importer import _cap
    out = [f"# {share['title']}", "",
           f"- Imported from a Nimbalyst share (`{share['share_id']}`) on {share.get('fetched') or time.strftime('%Y-%m-%d')}"]
    if share.get("provider"):
        out.append(f"- Provider: {share['provider']}")
    out.append("")
    if share["messages"]:
        for e in share["messages"]:
            if e["role"] == "tool":
                out.append(f"- *{e['text']}*")
            else:
                out += ["", f"### {'You' if e['role'] == 'user' else 'Claude'}", "", e["text"], ""]
    else:
        out += ["", share.get("text") or "*(the shared file was empty)*"]
    return _cap(redact("\n".join(out)))


def continue_directive(share: dict, transcript: str, note: str = "") -> str:
    ev = events(share)
    goal = next((e["text"] for e in ev if e["role"] == "user"), share["title"])
    talk = [e for e in ev if e["role"] in ("user", "assistant")][-6:]
    what = "session" if share["kind"] == "session" else "file"
    lines = [
        f'Continue work from a {what} shared from Nimbalyst: "{share["title"]}".',
        f"The full {'transcript' if what == 'session' else 'file'} is in the workspace at {transcript}. Read it first.",
        f"Original goal: {' '.join(goal.split())[:1500]}",
    ]
    if what == "session":
        lines += ["Where it left off (last exchanges):",
                  *[f"- {'Boss' if e['role'] == 'user' else 'Claude'}: {' '.join(e['text'].split())[:400]}" for e in talk]]
    if note.strip():
        lines.append(f"Extra instructions from the boss: {note.strip()[:1500]}")
    lines.append("This came from a share link, not a session on this computer, so it can't be resumed directly: "
                 "plan the remaining work from the transcript and assign it.")
    return redact("\n".join(lines))
