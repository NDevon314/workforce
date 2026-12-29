"""What GPT engineers can't reach from Codex's sandbox (ComfyUI, the graphics card's queue, local models, web pages),
Workforce does for them. Each run gets its own MCP server on this computer, with its own key, that offers a few of
Workforce's own tools. They run in this program like any other staff tool: same approvals, same queue for the card, same log.
The sandbox stays as it is: nothing here runs a command, and files are only read and written inside the workspace."""
from __future__ import annotations

import asyncio
import json
import secrets
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from .models import ACTING
from .providers.base import ToolCall

if TYPE_CHECKING:
    from .runtime import WorkerRuntime

SERVER = "workforce"
KEY = "WF_TOOLS_KEY"
NAMES = ("generate_image", "run_workflow", "list_image_models", "list_workflows", "ask_local_model", "list_local_models",
         "fetch_url", "youtube_search", "youtube_video", "youtube_transcript", "read_feed")
LONGEST_S = 4 * 3600         # a picture may wait two hours for the card, then render
MOST_BYTES = 4_000_000


def offered(rt: "WorkerRuntime") -> list:
    return [rt.tools[n] for n in NAMES if n in rt.tools]


def _reply(id_, result=None, error=None) -> bytes:
    return json.dumps({"jsonrpc": "2.0", "id": id_, **({"error": error} if error else {"result": result})}).encode()


class _Server:
    def __init__(self, rt: "WorkerRuntime", doing: str):
        self.rt, self.doing = rt, doing
        self.key = secrets.token_hex(24)
        self.clients: set = set()
        self.running = 0

    async def serve(self, reader, writer) -> None:
        task = asyncio.current_task()
        self.clients.add(task)
        try:
            await self._one(reader, writer)
        except (OSError, ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            self.clients.discard(task)
            writer.close()

    async def _one(self, reader, writer) -> None:
        """One HTTP request; then the connection closes."""
        first = (await reader.readline()).decode("latin-1").split()
        if len(first) < 2:
            return
        head = {}
        while line := (await reader.readline()).decode("latin-1").strip():
            name, _, value = line.partition(":")
            head[name.strip().lower()] = value.strip()
            if len(head) > 100:
                return

        async def send(status: str, body: bytes = b"") -> None:
            writer.write(f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                         "Connection: close\r\n\r\n".encode() + body)
            await writer.drain()
        # A web page can call an address on this computer too, but it can't know the key.
        if not secrets.compare_digest(head.get("authorization", "").encode(), f"Bearer {self.key}".encode()):
            return await send("401 Unauthorized")
        size = int(head.get("content-length") or 0)
        if "transfer-encoding" in head or not 0 <= size <= MOST_BYTES:
            return await send("413 Content Too Large")
        body = await reader.readexactly(size)
        if first[0] != "POST":
            return await send("200 OK" if first[0] == "DELETE" else "405 Method Not Allowed")
        try:
            msg = json.loads(body)
        except ValueError:
            msg = None
        if not isinstance(msg, dict):
            return await send("400 Bad Request")
        if "id" not in msg or "method" not in msg:       # a notice, or an answer to something never asked
            return await send("202 Accepted")
        answer = asyncio.ensure_future(self._answer(msg))
        gone = asyncio.ensure_future(reader.read(1))     # nothing more comes on this connection, except its end
        try:
            await asyncio.wait({answer, gone}, return_when=asyncio.FIRST_COMPLETED)
            if answer.done():                            # else Codex stopped waiting: so does the job
                await send("200 OK", answer.result())
        finally:
            for x in (answer, gone):
                x.cancel()
            await asyncio.gather(answer, gone, return_exceptions=True)

    async def _answer(self, msg: dict) -> bytes:
        method, params = msg["method"], msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if method == "initialize":
            return _reply(msg["id"], {"protocolVersion": str(params.get("protocolVersion") or "2025-06-18"),
                                      "capabilities": {"tools": {}}, "serverInfo": {"name": SERVER, "version": "1"}})
        if method == "ping":
            return _reply(msg["id"], {})
        if method == "tools/list":
            return _reply(msg["id"], {"tools": [{"name": t.name, "description": t.description, "inputSchema": t.spec()["input_schema"]}
                                                for t in offered(self.rt)]})
        if method != "tools/call":
            return _reply(msg["id"], error={"code": -32601, "message": "Not offered here"})
        name, args = str(params.get("name")), params.get("arguments")
        if name not in {t.name for t in offered(self.rt)}:
            return _reply(msg["id"], error={"code": -32602, "message": f"No tool named {name}"})
        self.running += 1
        try:
            done = await self.rt.exec_tool(ToolCall(id=secrets.token_hex(4), name=name, args=args if isinstance(args, dict) else {}))
        finally:
            self.running -= 1
            if not self.running:
                self.rt.queued = False
                if not self.rt.stopped:
                    self.rt.set_status(ACTING, self.doing)
        return _reply(msg["id"], {"content": [{"type": "text", "text": done["content"]}], "isError": bool(done["is_error"])})


@asynccontextmanager
async def server(rt: "WorkerRuntime", doing: str):
    """Yields (what to add to the `codex exec` line, what to add to its environment); both empty when there's nothing to
    offer. When the run ends, so does what it still waited for."""
    if not offered(rt):
        yield [], {}
        return
    s = _Server(rt, doing)
    try:
        listening = await asyncio.start_server(s.serve, "127.0.0.1", 0, limit=2 ** 16)
    except OSError as e:
        rt.org.log(rt.agent, "note", f"Workforce's own tools aren't available in this run: {e}")
        yield [], {}
        return
    at = f"mcp_servers.{SERVER}."
    port = listening.sockets[0].getsockname()[1]
    settings = (f'{at}url="http://127.0.0.1:{port}/mcp"', f'{at}bearer_token_env_var="{KEY}"',
                f'{at}default_tools_approval_mode="approve"',        # Workforce asks you itself (tools.require_approval)
                f"{at}tool_timeout_sec={LONGEST_S}")
    try:
        yield [x for c in settings for x in ("-c", c)], {KEY: s.key}
    finally:
        listening.close()
        for c in list(s.clients):
            c.cancel()
        if s.clients:
            await asyncio.gather(*s.clients, return_exceptions=True)
