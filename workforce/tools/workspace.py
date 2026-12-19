from __future__ import annotations

import asyncio
import os
import re

from ..artifacts import record_from_tool
from ..decisions import is_record, record_id, record_text
from ..secrets import redact, scrubbed_env
from .base import B, I, S, ToolError, make_registry, refuse_boss_answers, safe_path

READ_TOOLS, tool = make_registry()
WRITE_TOOLS, wtool = make_registry()
SHELL_TOOLS, stool = make_registry()

SKIP_DIRS = {".git", ".workforce", "node_modules", "__pycache__", ".venv", "venv"}


@tool("list_files", "List files and folders in the shared company workspace.",
      {"path": S("Folder relative to the workspace root. Default '.'"), "depth": I("How many levels deep (1-4). Default 2.")})
async def list_files(rt, args):
    root = rt.org.root
    base = safe_path(root, args.get("path", "."))
    if not base.exists():
        raise ToolError(f"{args.get('path')} does not exist.")
    depth = max(1, min(int(args.get("depth", 2)), 4))
    lines: list[str] = []
    for dirpath, dirnames, filenames in os.walk(base):
        rel_depth = len(os.path.relpath(dirpath, base).split(os.sep)) if dirpath != str(base) else 0
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        if rel_depth >= depth:
            dirnames[:] = []
        indent = "  " * rel_depth
        if dirpath != str(base):
            lines.append(f"{indent[:-2]}{os.path.basename(dirpath)}/")
        for f in sorted(filenames):
            size = os.path.getsize(os.path.join(dirpath, f))
            lines.append(f"{indent}{f}  ({size} bytes)")
        if len(lines) > 400:
            lines.append("... (truncated)")
            break
    return "\n".join(lines) or "(empty)"


@tool("read_file", "Read a text file from the workspace (with line numbers).",
      {"path": S("File path relative to the workspace root."), "start_line": I("First line (1-based). Default 1."),
       "max_lines": I("Max lines to return. Default 400.")}, ["path"])
async def read_file(rt, args):
    text = record_text(rt.org, args["path"])      # a saved answer of the boss reads as they gave it, whatever the file says
    note = ""
    if text is None and record_id(rt.org, args["path"]):
        note = "(Not the boss's answer: there's no question with this id.)\n"
    p = safe_path(rt.org.root, args["path"]) if text is None else None
    if p is not None and not p.is_file():
        raise ToolError(f"{args['path']} is not a file.")
    if p is not None and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return f"{args['path']} is an image ({p.stat().st_size} bytes); it can't be read as text."
    if p is not None:
        text = p.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    start = max(1, int(args.get("start_line", 1)))
    n = max(1, int(args.get("max_lines", 400)))
    chunk = lines[start - 1:start - 1 + n]
    body = "\n".join(f"{i:5d}  {l}" for i, l in enumerate(chunk, start))
    more = f"\n... ({len(lines) - (start - 1 + n)} more lines)" if len(lines) > start - 1 + n else ""
    return note + (body + more if body else "(empty file)")


@tool("search_files", "Search workspace files for a regex (like grep).",
      {"pattern": S("Regular expression."), "path": S("Folder or file to search. Default '.'")}, ["pattern"])
async def search_files(rt, args):
    base = safe_path(rt.org.root, args.get("path", "."))
    try:
        rx = re.compile(args["pattern"])
    except re.error as e:
        raise ToolError(f"Bad regex: {e}")
    if not base.exists():
        raise ToolError(f"{args['path']} doesn't exist.")       # "No matches" would read as "it isn't in there"
    hits: list[str] = []
    for dirpath, dirnames, filenames in ([(str(base.parent), [], [base.name])] if base.is_file() else os.walk(base)):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for f in filenames:
            fp = os.path.join(dirpath, f)
            if is_record(os.path.relpath(fp, rt.org.root)):
                continue        # the boss's saved answers: read_file shows them as given
            try:
                if os.path.getsize(fp) > 2_000_000:
                    continue
                with open(fp, encoding="utf-8", errors="ignore") as fh:
                    for i, line in enumerate(fh, 1):
                        if rx.search(line):
                            hits.append(f"{os.path.relpath(fp, rt.org.root)}:{i}: {line.rstrip()[:200]}")
                            if len(hits) >= 200:
                                return "\n".join(hits) + "\n... (truncated)"
            except OSError:
                continue
    return "\n".join(hits) or "No matches."


def _refuse_claude_settings(rt, p) -> None:
    """With shell gated, no agent may write Claude Code settings in the workspace (hooks there run commands)."""
    from . import approval as gates
    try:
        rel = p.resolve().relative_to(rt.org.root.resolve())
    except ValueError:
        return
    if gates.shell_gated(rt.cfg) and rel.parts and rel.parts[0].lower() == ".claude":
        raise ToolError("Files under .claude/ can't be written while shell commands need the boss's approval.")


def _guardrails(rt, p, text: str, before: str | None = None, read_before: bool = False) -> str:
    """Output guardrails on a customer-facing file: a block finding in text this write ADDS refuses it (ToolError);
    warn findings it adds come back as a note for the tool result. Text already in the file isn't blamed again.
    The first write of a file in a task keeps the file's text before, for the check when the task finishes.
    A broken rule or any other guardrail problem never stops the write."""
    from .. import guardrails
    blocks, found = [], []
    try:
        rel = p.resolve().relative_to(rt.org.root.resolve()).as_posix()
        s = guardrails.load(rt.org)
        if not guardrails.applies(rt.org, rel, s):
            return ""
        existed = before is not None or p.is_file()
        if read_before and existed:      # write_file over an existing page: only what it adds counts
            before = p.read_text(encoding="utf-8", errors="replace")[:guardrails.MAX_TEXT]
        t = getattr(rt, "current_task", None)
        task_id = getattr(t, "id", None) or getattr(getattr(rt, "agent", None), "current_task_id", None)
        guardrails.note_pre_image(rt.org, task_id, rel, before if existed else None)
        found = guardrails.scan_text(rt.org, rel, text, s)
        if before and found:
            found = guardrails.new_findings(guardrails.scan_text(rt.org, rel, before, s), found)
        blocks = [f for f in found if f["severity"] == "block"]
    except Exception as e:   # noqa: BLE001 - guardrails are a safety net: never a reason a write fails
        try:
            rt.org._feed("alert", f"Guardrail check skipped on a write: {type(e).__name__}: {e}", from_id="system")
        except Exception:   # noqa: BLE001
            pass
        return ""
    if blocks:
        raise ToolError(guardrails.note(blocks, blocked=True))
    return ("\n\n" + guardrails.note(found)) if found else ""


@wtool("write_file", "Create or overwrite a file in the workspace. Parent folders are created.",
       {"path": S("File path relative to the workspace root."), "content": S("Full file content.")}, ["path", "content"])
async def write_file(rt, args):
    p = safe_path(rt.org.root, args["path"])
    _refuse_claude_settings(rt, p)
    refuse_boss_answers(rt, args["path"])
    content = redact(args["content"])
    guard = _guardrails(rt, p, content, read_before=True)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    record_from_tool(rt, p)
    note = " (secret values were redacted; never write credentials into files)" if content != args["content"] else ""
    return f"Wrote {len(content)} chars to {args['path']}.{note}" + guard


@wtool("edit_file", "Replace one exact occurrence of old_text with new_text in a file.",
       {"path": S("File path."), "old_text": S("Exact text to find (must be unique)."), "new_text": S("Replacement text.")},
       ["path", "old_text", "new_text"])
async def edit_file(rt, args):
    p = safe_path(rt.org.root, args["path"])
    _refuse_claude_settings(rt, p)
    refuse_boss_answers(rt, args["path"])
    if not p.is_file():
        raise ToolError(f"{args['path']} does not exist.")
    text = p.read_text(encoding="utf-8", errors="replace")
    n = text.count(args["old_text"])
    if n != 1:
        raise ToolError(f"old_text found {n} times; it must match exactly once. Include more context.")
    new_text = redact(args["new_text"])
    after = text.replace(args["old_text"], new_text)
    guard = _guardrails(rt, p, after, before=text)
    p.write_text(after, encoding="utf-8")
    record_from_tool(rt, p)
    return (f"Edited {args['path']}." + (" (secret values were redacted)" if new_text != args["new_text"] else "")
            + guard)


@stool("run_command", "Run a shell command in the workspace (or a subfolder). Returns exit code and output.",
       {"command": S("Shell command."), "cwd": S("Subfolder to run in. Default '.'"), "timeout_s": I("Timeout in seconds.")},
       ["command"])
async def run_command(rt, args):
    cwd = safe_path(rt.org.root, args.get("cwd", "."))
    limit = int(rt.cfg["tools"]["shell_timeout_s"])
    timeout = min(int(args.get("timeout_s", limit)), limit)
    proc = await asyncio.create_subprocess_shell(
        args["command"], cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True, env=scrubbed_env())
    rt.attach_process(proc)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        rt.kill_process()
        raise ToolError(f"Command timed out after {timeout}s.")
    finally:
        rt.attach_process(None)
    text = out.decode(errors="replace")
    return f"exit code {proc.returncode}\n{text}"
