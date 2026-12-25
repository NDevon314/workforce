"""Definition-of-done checks: simple file checks that must pass before a task counts as done.

A task can carry `done_checks`, for example:
    {"exists": "site/index.html"}
    {"glob": "art/batch3/*.png", "min": 18}
    {"image_min": "art/batch3/*.png", "w": 2400, "h": 3000}
    {"pdf_pages_min": "book/book.pdf", "n": 30}
    {"text_contains": "README.md", "text": "## Install"}

When the assignee reports success, Org.complete runs them. A failed check sends the task back (see Org.complete).
Checks may also be written one per line, for people and local models:
    exists site/index.html
    glob art/batch3/*.png 18
    image_min art/batch3/*.png 2400x3000
    pdf_pages_min book/book.pdf 30
    text_contains README.md ## Install
"""
from __future__ import annotations

import json
import re
import struct
from pathlib import Path

from . import errorlog
from .tools.base import ToolError, safe_path

KINDS = ("exists", "glob", "image_min", "pdf_pages_min", "text_contains")
MAX_CHECKS = 12


class CheckError(ValueError):
    """A check that can't be understood."""


def _int(v, name: str) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise CheckError(f"'{name}' must be a whole number, got {v!r}.")
    if n < 0:
        raise CheckError(f"'{name}' can't be negative.")
    return n


def _from_line(line: str) -> dict:
    kind, _, rest = line.strip().partition(" ")
    rest = rest.strip()
    if kind not in KINDS or not rest:
        raise CheckError(f"Can't read check '{line.strip()}'. Use one of: {', '.join(KINDS)}, then a path.")
    if kind == "exists":
        return {"exists": rest}
    path, _, arg = rest.partition(" ")
    arg = arg.strip()
    if kind == "glob":
        return {"glob": path, "min": arg or 1}
    if kind == "image_min":
        m = re.fullmatch(r"(\d+)\s*[x×]\s*(\d+)", arg)
        if not m:
            raise CheckError(f"image_min needs a size like 2400x3000: '{line.strip()}'.")
        return {"image_min": path, "w": m.group(1), "h": m.group(2)}
    if kind == "pdf_pages_min":
        return {"pdf_pages_min": path, "n": arg}
    return {"text_contains": path, "text": arg}


def normalize(raw) -> list[dict]:
    """Validate checks from a leader's tool call or the boss's form. Accepts a list of dicts or lines, a JSON string,
    or text with one check per line. Raises CheckError with a readable reason."""
    if raw is None or raw == "" or raw == []:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if s.startswith("[") or s.startswith("{"):
            try:
                raw = json.loads(s)
            except ValueError as e:
                raise CheckError(f"done_checks isn't valid JSON: {e}")
            if isinstance(raw, dict):
                raw = [raw]
        else:
            raw = [ln for ln in s.splitlines() if ln.strip()]
    if not isinstance(raw, list):
        raise CheckError("done_checks must be a list of checks.")
    if len(raw) > MAX_CHECKS:
        raise CheckError(f"At most {MAX_CHECKS} done_checks per task.")
    out = []
    for c in raw:
        if isinstance(c, str):
            c = _from_line(c)
        if not isinstance(c, dict):
            raise CheckError(f"Each check must be an object like {{\"exists\": \"path\"}}, got {c!r}.")
        kinds = [k for k in KINDS if k in c]
        if len(kinds) != 1:
            raise CheckError(f"Each check needs exactly one of {', '.join(KINDS)}: {c!r}.")
        kind = kinds[0]
        val = c[kind]
        if isinstance(val, dict):   # {"text_contains": {"path": "x", "text": "y"}}: models nest the fields; unwrap them
            c = {**{k: v for k, v in val.items() if k not in ("path", "file")}, **{k: v for k, v in c.items() if k != kind}}
            val = val.get("path") or val.get("file") or ""
        if not isinstance(val, str):
            raise CheckError(f"Check '{kind}' needs a path as text, got {val!r}.")
        path = val.strip()
        if not path:
            raise CheckError(f"Check '{kind}' needs a path.")
        if Path(path).is_absolute() or ".." in Path(path.replace("\\", "/")).parts:
            raise CheckError(f"Check paths are relative to the workspace, without '..': {path!r}.")
        if kind == "exists":
            out.append({"exists": path})
        elif kind == "glob":
            out.append({"glob": path, "min": max(1, _int(c.get("min", 1), "min"))})
        elif kind == "image_min":
            out.append({"image_min": path, "w": _int(c.get("w", 0), "w"), "h": _int(c.get("h", 0), "h")})
        elif kind == "pdf_pages_min":
            out.append({"pdf_pages_min": path, "n": max(1, _int(c.get("n", 1), "n"))})
        else:
            text = str(c.get("text") or "")
            if not text.strip():
                raise CheckError(f"text_contains needs 'text' to look for in {path}.")
            out.append({"text_contains": path, "text": text[:500]})
    return out


def describe(c: dict) -> str:
    if "exists" in c:
        return f"{c['exists']} exists"
    if "glob" in c:
        return f"at least {c['min']} file(s) match {c['glob']}"
    if "image_min" in c:
        return f"image(s) {c['image_min']} are at least {c['w']}x{c['h']}"
    if "pdf_pages_min" in c:
        return f"{c['pdf_pages_min']} has at least {c['n']} pages"
    if "text_contains" in c:
        return f"{c['text_contains']} contains \"{c['text'][:80]}\""
    return json.dumps(c)


# --------------------------------------------------------------------------- running checks
def _matches(root: Path, pattern: str) -> list[Path]:
    """Workspace files matching a glob (or the one path, when it has no wildcard), never outside the workspace."""
    if not any(ch in pattern for ch in "*?["):
        p = safe_path(root, pattern)
        return [p] if p.exists() else []
    out = []
    for p in sorted(root.glob(pattern.replace("\\", "/").lstrip("/"))):
        if ".git" in p.relative_to(root).parts:
            continue   # the folder's history is no one's work
        try:
            out.append(safe_path(root, str(p.relative_to(root))))
        except (ToolError, ValueError):
            continue   # outside the workspace (a link) or in .workforce
    return [p for p in out if p.is_file()]


def _png_size(p: Path) -> tuple[int, int] | None:
    with open(p, "rb") as f:
        head = f.read(24)
    if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        return struct.unpack(">II", head[16:24])
    return None


def image_size(p: Path) -> tuple[int, int] | None:
    """(width, height): Pillow when it's installed, else the PNG header. None when unknown."""
    try:
        from PIL import Image   # optional
    except ImportError:
        return _png_size(p)
    try:
        with Image.open(p) as im:
            return im.size
    except Exception as e:
        errorlog.note("reading an image", e)
        return None


def have_pillow() -> bool:
    try:
        import PIL  # noqa: F401
        return True
    except ImportError:
        return False


def pdf_pages(p: Path) -> int:
    try:
        from pypdf import PdfReader   # optional
    except ImportError:
        PdfReader = None
    if PdfReader is not None:
        try:
            return len(PdfReader(str(p)).pages)
        except Exception as e:
            errorlog.note("reading a PDF", e)
    return len(re.findall(rb"/Type\s*/Page(?![a-zA-Z])", p.read_bytes()))


def run_check(root: Path, c: dict) -> dict:
    """{"check", "label", "ok", "detail", "skipped"}. A check that can't run on this machine passes as skipped."""
    res = {"check": c, "label": describe(c), "ok": False, "detail": "", "skipped": False}
    try:
        if "exists" in c:
            res["ok"] = safe_path(root, c["exists"]).exists()
            res["detail"] = "" if res["ok"] else f"{c['exists']} does not exist"
        elif "glob" in c:
            n = len(_matches(root, c["glob"]))
            res["ok"] = n >= c["min"]
            res["detail"] = f"{n} file(s) match {c['glob']}, need {c['min']}"
        elif "image_min" in c:
            files = _matches(root, c["image_min"])
            if not files:
                res["detail"] = f"no image matches {c['image_min']}"
                return res
            small, unknown = [], []
            for p in files:
                size = image_size(p)
                if size is None:
                    unknown.append(p)
                elif size[0] < c["w"] or size[1] < c["h"]:
                    small.append(f"{p.relative_to(root.resolve()).as_posix()} is {size[0]}x{size[1]}")
            if unknown and not have_pillow():
                res.update(ok=not small, skipped=not small,
                           detail="; ".join(small) or f"Pillow isn't installed, so {len(unknown)} non-PNG image(s) weren't measured")
                return res
            small += [f"{p.relative_to(root.resolve()).as_posix()} isn't a readable image" for p in unknown]
            res["ok"] = not small
            res["detail"] = "; ".join(small[:5]) + (f" (+{len(small) - 5} more)" if len(small) > 5 else "") if small \
                else f"{len(files)} image(s) at least {c['w']}x{c['h']}"
        elif "pdf_pages_min" in c:
            p = safe_path(root, c["pdf_pages_min"])
            if not p.is_file():
                res["detail"] = f"{c['pdf_pages_min']} does not exist"
                return res
            n = pdf_pages(p)
            res["ok"] = n >= c["n"]
            res["detail"] = f"{n} page(s), need {c['n']}"
        elif "text_contains" in c:
            p = safe_path(root, c["text_contains"])
            if not p.is_file():
                res["detail"] = f"{c['text_contains']} does not exist"
                return res
            res["ok"] = c["text"] in p.read_text(encoding="utf-8", errors="replace")
            res["detail"] = "" if res["ok"] else f"{c['text_contains']} doesn't contain \"{c['text'][:80]}\""
    except ToolError as e:
        res["detail"] = str(e)
    except OSError as e:
        res["detail"] = f"couldn't read it: {e}"
    return res


def run_all(root: Path, checks: list[dict]) -> list[dict]:
    return [run_check(Path(root), c) for c in checks]


def sent_back(t) -> int:
    """Times the task was sent back: done-check send-backs plus the one-time guardrail send-back."""
    return int(getattr(t, "bounces", 0) or 0) + (1 if getattr(t, "guard_bounced", False) else 0)


def _capped(lines: list[str], n: int = 5) -> list[str]:
    return lines[:n] + ([f"- +{len(lines) - n} more"] if len(lines) > n else [])


def task_note(t) -> str:
    """What the assignee is told: the checks that decide 'done', and why it was sent back, if it was (failed done
    checks, or blocked words it added to customer-facing files)."""
    failed = [r for r in (t.check_results or []) if not r["ok"]]
    n = sent_back(t)
    if not getattr(t, "done_checks", None) and not (n and failed):
        return ""
    lines = []
    if t.done_checks:
        lines = ["## Definition of done (checked automatically when you finish)"]
        lines += [f"- {describe(c)}" for c in t.done_checks]
    if n and failed:
        lines.append(f"\nSENT BACK ({n}x): you reported success but these checks failed:")
        lines += _capped([f"- {r['label']}: {r['detail']}" for r in failed])
        if t.result:
            from .models import quoted
            lines.append("Your report was:\n" + quoted(t.result, 600))
        if any(r.get("guardrail") for r in failed):
            lines.append("Guardrail findings: you added words the boss blocks in customer-facing files. Rewrite that "
                         "text. If one is a false alarm or the boss allowed it, say so in your report and finish again.")
        lines.append("Fix them (the files must really exist in the workspace), then finish again.")
    return "\n".join(lines).strip()
