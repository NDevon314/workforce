from __future__ import annotations

import re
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


WHY_CLAUDE = S("Why this needs a Claude engineer. Only while your briefing sends new code to GPT engineers.")
REPLACES = A("Ids of your own earlier open questions that this one replaces; they're withdrawn in the same step. "
             "If you attach no images, theirs (and approval_of_images) carry over.")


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


IMAGE_NAME = re.compile(r"[\w./\\-]+\.(?:png|jpe?g|webp|gif|bmp)\b", re.I)
NO_PICTURES = (" WARNING: No pictures attached; the boss can't see what you mean. Ask again with images=[workspace "
               "paths] (and replaces=[this question's id]).")


def carry_pictures(rt, args: dict, text: str) -> tuple[Any, Any, bool, bool]:
    """Pictures for a question that replaces older ones. With no images/pairs of its own it keeps the pictures (and the
    approval flag) of the questions it replaces, so the boss doesn't lose them. Returns (images, pairs, approval,
    visual): visual says the question is about pictures (it names an image file, or what it replaces had some)."""
    from ..org import OrgError
    images, pairs = args.get("images"), args.get("pairs")
    approval = bool(args.get("approval_of_images"))
    old = [q for q in (rt.org.questions.get(x) for x in id_list(args.get("replaces")))
           if q and q.from_id == rt.agent.id and q.status == "open"]
    had = [q for q in old if q.images or q.pairs]
    visual = bool(had) or bool(IMAGE_NAME.search(text or ""))

    def ok(path: str) -> bool:   # a carried file may have been moved or deleted since
        try:
            return bool(rt.org.check_images("", [path])[0])
        except OrgError:
            return False
    if not images and not pairs and had:
        pairs = [list(p) for q in had for p in q.pairs if all(ok(x) for x in p)]
        images = [x for q in had for x in q.images if ok(x)]
    if not approval and any(q.approval for q in old) and (images or pairs):
        approval = True
    return images, pairs, approval, visual


def picture_warning(visual: bool, images) -> str:
    return NO_PICTURES if visual and not images else ""


def refuse_boss_answers(rt, path: str) -> None:
    """docs/boss-decisions/q_*.md are the boss's saved answers (decisions.py): agents read them, never write them."""
    from ..decisions import record_id
    if record_id(rt.org, path):
        raise ToolError("That file is the boss's own saved answer, so it's read-only. Write your notes in another file, and "
                        "ask the boss if a decision needs to change.")


def safe_path(root: Path, rel: str) -> Path:
    rel = (rel or ".").strip()
    p = (root / rel.lstrip("/")).resolve() if not Path(rel).is_absolute() else Path(rel).resolve()
    root = root.resolve()
    if p != root and root not in p.parents:
        raise ToolError(f"Path '{rel}' is outside the company workspace.")
    # Any capitals: a Mac opens the same folder for ".Workforce", and resolve() keeps the name as it was typed.
    if ".workforce" in (x.lower() for x in p.relative_to(root).parts):
        raise ToolError("The .workforce folder is reserved for the system.")
    return p
