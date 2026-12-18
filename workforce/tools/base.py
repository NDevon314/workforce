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


def safe_path(root: Path, rel: str) -> Path:
    rel = (rel or ".").strip()
    p = (root / rel.lstrip("/")).resolve() if not Path(rel).is_absolute() else Path(rel).resolve()
    root = root.resolve()
    if p != root and root not in p.parents:
        raise ToolError(f"Path '{rel}' is outside the company workspace.")
    if ".workforce" in p.relative_to(root).parts:
        raise ToolError("The .workforce folder is reserved for the system.")
    return p
