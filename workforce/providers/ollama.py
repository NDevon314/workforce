from __future__ import annotations

import asyncio
import json
import re
import time
import uuid

import httpx

from .. import net
from ..local_models import is_off
from .base import Provider, ProviderError, Reply, ToolCall


def to_ollama(system: str, messages: list[dict]) -> list[dict]:
    out = [{"role": "system", "content": system}]
    for m in messages:
        if m["role"] == "user":
            out.append({"role": "user", "content": m["content"]})
        elif m["role"] == "assistant":
            msg = {"role": "assistant", "content": m.get("text", "")}
            if m.get("tool_calls"):
                msg["tool_calls"] = [{"function": {"name": c["name"], "arguments": c["args"]}} for c in m["tool_calls"]]
            out.append(msg)
        elif m["role"] == "tool":
            for r in m["results"]:
                out.append({"role": "tool", "content": r["content"], "tool_name": r["name"]})
    return out


def parse_text_tool_calls(text: str, tool_names: set[str]) -> list[ToolCall]:
    """Fallback for local models that write tool calls as JSON in their reply instead of using the tools API."""
    calls: list[ToolCall] = []
    candidates = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.S) or [text.strip()]
    for raw in candidates:
        found = _json_values(raw)
        if not found:
            continue
        several = len(found) > 1     # written one after another: take them only when every one is a call
        mine: list[ToolCall] = []
        items = [i for obj in found for i in (obj if isinstance(obj, list) else [obj])]
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("tool") or (item.get("function") or {}).get("name")
            args = item.get("arguments") or item.get("parameters") or item.get("args") or (item.get("function") or {}).get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            if name in tool_names and isinstance(args, dict):
                mine.append(ToolCall(f"call_{uuid.uuid4().hex[:8]}", name, args))
        if not several or len(mine) == len(items):
            calls += mine
    return calls


def _json_values(text: str) -> list:
    """The JSON values that make up the whole text, one after another; [] when anything else is in it."""
    out, i, decoder = [], 0, json.JSONDecoder()
    text = text.strip()
    while i < len(text):
        try:
            value, i = decoder.raw_decode(text, i)
        except (json.JSONDecodeError, TypeError):
            return []
        out.append(value)
        i = re.compile(r"[\s,;]*").match(text, i).end()
    return out


class OllamaProvider(Provider):
    name = "ollama"
    supports_tools_well = False
    how_to_call = ("Use a real tool call. If you can only write text, write just the call as JSON and nothing else: "
                   '{"name": "finish", "arguments": {"result": "what you did"}}')

    def __init__(self, tier_cfg: dict, ollama_cfg: dict, runtime=None):
        super().__init__(tier_cfg)
        self.url = tier_cfg.get("url") or ollama_cfg["url"]
        self.pin = tier_cfg.get("host") or tier_cfg.get("url")   # optionally pin this tier to one machine
        self.num_ctx = int(tier_cfg.get("num_ctx") or ollama_cfg.get("num_ctx", 16384))
        self.rt = runtime
        self.ollama_cfg = ollama_cfg

    def _on_wait(self, text: str) -> None:
        if self.rt:
            self.rt.agent.activity = text
            self.rt.touch()

    async def _with_heartbeat(self, request, where: str, every: float = 15.0):
        """A local model can take minutes on a long prompt. While the request is open, tell the watchdog the agent is
        busy (not stuck); a request that truly hangs still ends at the client timeout."""
        task = asyncio.ensure_future(request)
        t0 = time.monotonic()
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=every)
                if done:
                    return task.result()
                if self.rt:
                    self.rt.agent.activity = f"Thinking, {int(time.monotonic() - t0)} seconds so far (a model on {where})"
                    self.rt.touch()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _post(self, payload: dict) -> dict:
        pool = getattr(getattr(self.rt, "org", None), "compute", None)
        if pool is None:
            async with net.client(timeout=httpx.Timeout(900, connect=10)) as client:
                r = await client.post(f"{self.url}/api/chat", json=payload)
                r.raise_for_status()
                return r.json()
        tried: set[str] = set()
        last: Exception | None = None
        waited = False
        for _ in range(2 * max(1, len(pool.hosts)) + 2):   # each host once, one wait for a restart, each host again
            try:
                who = getattr(getattr(self.rt, "agent", None), "name", "") or ""
                async with pool.use("ollama", self.model, pin=self.pin, on_wait=self._on_wait, exclude=tried, who=who,
                                    ctx=self.num_ctx) as host:
                    if self.rt:
                        self.rt.queued = False
                    started = getattr(self.rt, "model_started", None)
                    if started:          # an eval run times the model call apart from the wait for the GPU
                        started()
                    if self.rt:
                        self.rt.agent.activity = f"Thinking on {host.name}"
                    try:
                        async with net.client(timeout=httpx.Timeout(900, connect=10)) as client:
                            r = await self._with_heartbeat(client.post(f"{host.url}/api/chat", json=payload), host.name)
                            r.raise_for_status()
                            return r.json()
                    except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                        pool.mark_down(host, str(e))
                        tried.add(host.name)
                        last = e
            except RuntimeError as e:  # no machines left to try
                last = e
                # Ollama stopped (or was stopped): start it if it's installed and wait for it, once, before failing.
                wait_s = float(pool.cfg.get("limits", {}).get("local_outage_wait_s", 120) or 0)
                if not waited and wait_s and await pool.wait_until_up("ollama", wait_s, self._on_wait, pin=self.pin):
                    waited = True
                    tried.clear()
                    continue
                break
        raise httpx.ConnectError(f"no Ollama machine reachable: {last}")

    async def _find_stand_in(self) -> None:
        """The tier's model is turned off. What runs instead is only known once Ollama answers (discover.adapt), so after a
        restart look first, and start Ollama or wait for it like any other call does."""
        pool = getattr(getattr(self.rt, "org", None), "compute", None)
        if pool is None:
            return
        await pool.refresh()
        self.model = self.tier_cfg.get("model") or self.model
        if is_off(self.ollama_cfg, self.model):
            wait_s = float(pool.cfg.get("limits", {}).get("local_outage_wait_s", 120) or 0)
            up = (await pool.wait_until_up("ollama", wait_s, self._on_wait, pin=self.pin) if wait_s else
                  any(h.up for h in pool.hosts if h.kind == "ollama"))
            if not up:
                raise ProviderError(f"Ollama error ({self.url}): no Ollama machine reachable, and {self.model} is turned off "
                                    "on the Settings page.")
            self.model = self.tier_cfg.get("model") or self.model

    async def _not_installed(self) -> bool:
        """Ollama doesn't have the model (a 404). Just after a start the tier may still name one that was never downloaded:
        look at what is installed, as at any check, and say whether the tier now uses something else."""
        pool, before = getattr(getattr(self.rt, "org", None), "compute", None), self.model
        if pool is None:
            return False
        await pool.refresh()
        self.model = self.tier_cfg.get("model") or self.model
        return self.model != before

    async def chat(self, system: str, messages: list[dict], tools: list[dict]) -> Reply:
        # Follow the tier's model when Workforce switches it to one that is actually installed (discover.adapt).
        self.model = self.tier_cfg.get("model") or self.model
        if is_off(self.ollama_cfg, self.model):
            await self._find_stand_in()
        if is_off(self.ollama_cfg, self.model):
            raise ProviderError(f"The local model {self.model} is turned off on the Settings page and there is no other to use.")
        payload = {
            "model": self.model,
            "messages": to_ollama(system, messages),
            "stream": False,
            "options": {"num_ctx": self.num_ctx},
        }
        if tools:
            payload["tools"] = [
                {"type": "function", "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
                for t in tools
            ]
        try:
            try:
                data = await self._post(payload)
            except httpx.HTTPStatusError as e:
                if e.response.status_code != 404 or not await self._not_installed():
                    raise
                payload["model"] = self.model
                data = await self._post(payload)
        except httpx.HTTPStatusError as e:      # what Ollama says, not only the number
            try:
                said = str(e.response.json()["error"])[:300]
            except (ValueError, KeyError, TypeError):
                said = str(e)
            raise ProviderError(f"Ollama error ({self.url}, model {self.model}): {e.response.status_code}: {said}") from e
        except httpx.HTTPError as e:
            raise ProviderError(f"Ollama error ({self.url}, model {self.model}): {e}") from e
        msg = data.get("message") or {}
        reply = Reply(text=(msg.get("content") or "").strip(),
                      tokens_in=int(data.get("prompt_eval_count") or 0),
                      tokens_out=int(data.get("eval_count") or 0))
        for c in msg.get("tool_calls") or []:
            fn = c.get("function") or {}
            args = fn.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            reply.tool_calls.append(ToolCall(f"call_{uuid.uuid4().hex[:8]}", fn.get("name", ""), args))
        if not reply.tool_calls and reply.text and tools:
            reply.tool_calls = parse_text_tool_calls(reply.text, {t["name"] for t in tools})
            if reply.tool_calls:
                reply.text = ""
        return reply
