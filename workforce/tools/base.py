from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable


class ToolError(Exception):
    """An error the model should see and recover from."""


@dataclass
class Tool:
    name: str
    description: str
    params: dict
    required: list[str]
    handler: Callable[[Any, dict], Awaitable[str]]
    tags: set[str] = field(default_factory=set)

    def spec(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": {"type": "object", "properties": self.params, "required": self.required},
        }


def make_registry():
    registry: list[Tool] = []

    def tool(name: str, description: str, params: dict | None = None, required: list[str] | None = None, tags: set[str] | None = None):
        def deco(fn):
            registry.append(Tool(name, description.strip(), params or {}, required or [], fn, tags or set()))
            return fn
        return deco

    return registry, tool


def S(desc: str, **extra) -> dict:
    return {"type": "string", "description": desc, **extra}


def I(desc: str, **extra) -> dict:
    return {"type": "integer", "description": desc, **extra}


def B(desc: str) -> dict:
    return {"type": "boolean", "description": desc}


def A(desc: str) -> dict:
    return {"type": "array", "items": {"type": "string"}, "description": desc}


def id_list(raw) -> list[str]:
    """Question ids given as a list, or (local models) as one string: "q_1, q_2"."""
    if not raw:
        return []
    items = raw if isinstance(raw, list) else str(raw).replace(";", ",").replace(" ", ",").split(",")
    return [str(x).strip() for x in items if str(x).strip()]


REPLACES = A("Ids of your own earlier open questions that this one replaces; they're withdrawn in the same step.")


def withdraw_replaced(rt, raw, why: str) -> str:
    """Withdraw the questions a new question replaces. Returns a note for the tool result."""
    from ..org import OrgError
    done, errs = [], []
    for qid in id_list(raw):
        try:
            rt.org.withdraw_question(qid, by=rt.agent.id, reason=why)
            done.append(qid)
        except OrgError as e:
            errs.append(str(e))
    return (f" Withdrew {', '.join(done)}." if done else "") + (f" Not withdrawn: {'; '.join(errs)}" if errs else "")


def safe_path(root: Path, rel: str) -> Path:
    rel = (rel or ".").strip()
    p = (root / rel.lstrip("/")).resolve() if not Path(rel).is_absolute() else Path(rel).resolve()
    root = root.resolve()
    if p != root and root not in p.parents:
        raise ToolError(f"Path '{rel}' is outside the company workspace.")
    if ".workforce" in p.relative_to(root).parts:
        raise ToolError("The .workforce folder is reserved for the system.")
    return p
