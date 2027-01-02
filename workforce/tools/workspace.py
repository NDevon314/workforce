from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass

from .. import errorlog, winjob
from ..artifacts import record_from_tool
from ..decisions import is_record, record_id, record_text
from ..search import _BINARY_EXT
from ..secrets import keep_start, redact, scrubbed_env
from .base import B, I, S, ToolError, make_registry, refuse_boss_answers, safe_path
from .improve import said_yes

READ_TOOLS, tool = make_registry()
WRITE_TOOLS, wtool = make_registry()
SHELL_TOOLS, stool = make_registry()

SKIP_DIRS = {".git", ".workforce", "node_modules", "__pycache__", ".venv", "venv", ".venv-win", ".venv-linux"}
IS_WINDOWS = os.name == "nt"
MAX_OUTPUT = 1_000_000      # bytes of a command's output to keep
SEARCH_MAX_S = 60
MAX_JOBS = 3                 # background commands one worker can have running
JOB_MAX_S = 2 * 3600
TREE_LOOK_S = 0.5            # how often what a launcher left running is looked at
STATUS_WAIT_S = 30           # a status check waits this long for the end, so polling costs few model steps
JOB_DIR = ".cache/jobs"      # in the workspace so read_file works; history, search and finished work skip .cache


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
            if f == ".DS_Store":       # Finder's own notes about a folder
                continue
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
        re.compile(args["pattern"])
    except re.error as e:
        raise ToolError(f"Bad regex: {e}")
    if not base.exists():
        raise ToolError(f"{args['path']} doesn't exist.")       # "No matches" would read as "it isn't in there"
    files = await asyncio.to_thread(_searchable, rt.org.root, base)
    hits, cut = await _scan_apart(args["pattern"], files, str(rt.org.root))
    if cut:
        hits.append(f"(Stopped after {SEARCH_MAX_S} s, before every file was read. Search a smaller folder, or for something "
                    "simpler.)")
    return "\n".join(hits) or "No matches."


def _searchable(root, base) -> list[str]:
    out = []
    for dirpath, dirnames, filenames in ([(str(base.parent), [], [base.name])] if base.is_file() else os.walk(base)):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)      # sorted: the file system's order differs
        for f in sorted(filenames):
            fp = os.path.join(dirpath, f)
            # Not the boss's saved answers: read_file shows them as given.
            if os.path.splitext(f)[1].lower() not in _BINARY_EXT and not is_record(os.path.relpath(fp, root)):
                out.append(fp)
    return out


def _scan(pattern, files, root):
    """The matching lines. Its source also runs as a program of its own (_scan_apart), so it imports what it needs."""
    import os
    import re
    rx, n = re.compile(pattern), 0
    for fp in files:
        try:
            if os.path.getsize(fp) > 2_000_000:
                continue
            with open(fp, encoding="utf-8", errors="ignore") as fh:
                for i, line in enumerate(fh, 1):
                    if rx.search(line):
                        yield f"{os.path.relpath(fp, root)}:{i}: {line.rstrip()[:200]}"
                        n += 1
                        if n >= 200:
                            yield "... (truncated)"
                            return
        except OSError:
            continue


async def _scan_apart(pattern: str, files: list[str], root: str) -> tuple[list[str], bool]:
    """(lines, stopped early). In a process of its own: a big folder, or a pattern that never ends, would keep everyone in
    Workforce waiting, and a thread can't be stopped."""
    if getattr(sys, "frozen", False):       # the packaged app has no Python to start
        return await asyncio.to_thread(lambda: list(_scan(pattern, files, root))), False
    code = (inspect.getsource(_scan) + "import json, sys\nfor x in _scan(**json.load(sys.stdin)): print(json.dumps(x), flush=True)")
    p = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", code, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, **({"creationflags": subprocess.CREATE_NO_WINDOW} if IS_WINDOWS else {}))
    hits: list[str] = []

    async def talk():
        p.stdin.write(json.dumps({"pattern": pattern, "files": files, "root": root}).encode())
        p.stdin.close()
        async for line in p.stdout:
            hits.append(json.loads(line))
        await p.wait()
    try:
        async with asyncio.timeout(SEARCH_MAX_S):      # not wait_for: on 3.11 it can swallow a Stop
            await talk()
    except asyncio.TimeoutError:
        return hits, True
    finally:
        if p.returncode is None:
            p.kill()
            await p.wait()
    if p.returncode:
        raise ToolError("The search didn't run. Try again, or read the files directly.")
    return hits, False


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
        errorlog.note("guardrail check on a write", e)
        try:
            rt.org._feed("alert", f"Guardrail check skipped on a write: {type(e).__name__}: {e}", from_id="system")
        except Exception as e:   # noqa: BLE001
            errorlog.note("posting a guardrail alert", e)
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


def kill_tree(p, group: bool = False) -> None:
    """End a process and what it started. group: also what's left of its group after it has exited (not on Windows)."""
    if not p or (p.returncode is not None and (IS_WINDOWS or not group)):
        return
    if IS_WINDOWS:  # kill the whole process tree (cmd.exe shims spawn children)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True, check=False)
        try:
            p.kill()
        except (ProcessLookupError, OSError):
            pass
        return
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            p.kill()
        except ProcessLookupError:
            pass


@dataclass
class Job:
    """A background command. It belongs to the task that started it (BaseRuntime.end_jobs)."""
    id: str
    proc: asyncio.subprocess.Process
    log: str
    started: float
    watcher: asyncio.Task | None = None
    ended: float = 0.0
    note: str = ""
    held: int | None = None      # Windows: the job object with everything it started

    def running(self) -> bool:
        """The command, or anything it started and left behind (a launcher script)."""
        return not self.ended

    def left(self) -> bool:
        if IS_WINDOWS:
            return winjob.active(self.held) > 0
        try:
            os.killpg(self.proc.pid, 0)
            return True
        except OSError:
            return False

    def end(self) -> None:
        kill_tree(self.proc, group=True)
        held, self.held = self.held, None
        winjob.end(held)


async def _watch(job: Job, limit=None) -> None:
    limit = JOB_MAX_S if limit is None else limit
    async def over():
        await job.proc.wait()
        while job.left():
            await asyncio.sleep(TREE_LOOK_S)
    try:
        await asyncio.wait_for(over(), limit)
    except asyncio.TimeoutError:
        job.note = f" (ended: over the {limit}s limit)"
        job.end()
        await job.proc.wait()
    job.end()       # nothing is left: this closes the job object
    job.ended = time.time()


async def _start_job(rt, command: str, cwd, *, turn=None, minutes=0, use=None) -> str:
    running = [j.id for j in rt.jobs.values() if j.running()]
    if len(running) >= MAX_JOBS:
        raise ToolError(f"{MAX_JOBS} background commands are already running ({', '.join(running)}). "
                        "Wait for one, or stop it with command_status.")
    job_id = f"job_{uuid.uuid4().hex[:6]}"
    rel = f"{JOB_DIR}/{job_id}.log"
    log = safe_path(rt.org.root, rel)
    log.parent.mkdir(parents=True, exist_ok=True)
    # A hidden console that children share. A detached process has none, so each program it starts opens a window.
    own = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP} if IS_WINDOWS
           else {"start_new_session": True})
    with open(log, "wb") as out:
        proc = await asyncio.create_subprocess_shell(
            command, cwd=str(cwd), stdin=asyncio.subprocess.DEVNULL, stdout=out, stderr=asyncio.subprocess.STDOUT,
            env={**scrubbed_env(), "PYTHONUNBUFFERED": "1"}, **own)
    job = rt.jobs[job_id] = Job(job_id, proc, rel, time.time(), held=winjob.hold(proc.pid))
    if turn:
        started = False
        if use:
            use.cpu = lambda: winjob.cpu(job.held, proc.pid)
            use.memory = lambda: winjob.memory(job.held)

        async def watch_gpu():
            nonlocal started
            started = True

            async def cut():
                await use.over.wait()
                job.note = f" (ended: {use.why})"
                job.end()

            cutter = asyncio.create_task(cut()) if use else None
            try:
                await _watch(job, minutes * 60)
            finally:
                if cutter:
                    cutter.cancel()
                try:
                    if not job.ended:
                        job.end()
                        job.ended = time.time()
                finally:
                    await turn.__aexit__(None, None, None)

        def release_if_unstarted(watcher):
            # A coroutine cancelled before its first step never executes its finally.
            if not started:
                try:
                    job.end()
                    job.ended = time.time()
                finally:
                    asyncio.create_task(turn.__aexit__(None, None, None))

        job.watcher = asyncio.create_task(watch_gpu())
        job.watcher.add_done_callback(release_if_unstarted)
    else:
        job.watcher = asyncio.create_task(_watch(job))
    return f"Started {job_id} (pid {proc.pid}). Output goes to {rel}. It ends when your task does."


@stool("run_command", "Run a shell command in the workspace (or a subfolder). Returns exit code and output. It's ended "
       "after {limit}s: use background=true for longer work. Never start a detached process yourself; that opens windows "
       "on the owner's screen.",
       {"command": S("Shell command, on one line."), "cwd": S("Subfolder to run in. Default '.'"), "timeout_s": I("Timeout in seconds."),
        "gpu": B("Wait for a local GPU turn for this command. Use background=true for long work."),
        "gpu_minutes": I("GPU turn limit in minutes, default 15, maximum 60. Foreground shell timeout still applies."),
        "background": B("Return at once with a job id and log file; see command_status.")}, ["command"])
async def run_command(rt, args):
    cwd = safe_path(rt.org.root, args.get("cwd", "."))
    if IS_WINDOWS:
        args = {**args, "command": str(args["command"]).strip()}       # cmd.exe runs nothing after a leading line break
    if IS_WINDOWS and re.search(r"[\r\n]", args["command"]):
        raise ToolError("Nothing was run. Windows only runs the first line of a command and then reports success. Join the commands "
                        "with && on one line, or save the script with write_file and run that file.")
    if said_yes(args.get("gpu")) or "gpu_minutes" in args:
        from ..gpu_turn import deadline
        from ..resource_guard import job_label
        minutes = args.get("gpu_minutes", 15)
        if type(minutes) is not int or not 1 <= minutes <= 60:
            raise ToolError("gpu_minutes must be 1 to 60.")
        turn = rt.org.compute.command_turn(rt.agent.name, rt.note_wait, getattr(rt, "card_note", None), rt, job_label(args["command"]))
        transfer = False
        try:
            async with asyncio.timeout(7200):
                use = await turn.__aenter__()
        except (RuntimeError, TimeoutError) as e:
            raise ToolError(str(e) or "Timed out waiting for a GPU turn.") from e
        try:
            deadline(rt, minutes)
            if said_yes(args.get("background")):
                result = await _start_job(rt, args["command"], cwd, turn=turn, minutes=minutes, use=use)
                transfer = True
                return result + f" GPU limit: {minutes} minutes."
            return await _foreground(rt, args, cwd, minutes * 60, use)
        finally:
            if not transfer:
                await turn.__aexit__(None, None, None)
    if said_yes(args.get("background")):
        return await _start_job(rt, args["command"], cwd)
    return await _foreground(rt, args, cwd)


async def _output(proc) -> tuple[bytes, int]:
    """What a command prints until it ends: the start of it, and how much there was. A listing of a whole drive is hundreds
    of MB; staff see the first few pages of it."""
    kept, total = bytearray(), 0
    while chunk := await proc.stdout.read(65536):
        total += len(chunk)
        if len(kept) < MAX_OUTPUT:
            kept += chunk[:MAX_OUTPUT - len(kept)]
    await proc.wait()
    return bytes(kept), total


async def _foreground(rt, args, cwd, gpu_limit=None, use=None):
    limit = int(rt.cfg["tools"]["shell_timeout_s"])
    if gpu_limit:
        limit = min(limit, gpu_limit)
    timeout = min(int(args.get("timeout_s", limit)), limit)
    proc = await asyncio.create_subprocess_shell(
        args["command"], cwd=str(cwd), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=True, env=scrubbed_env())
    held = winjob.hold(proc.pid) if gpu_limit else None
    rt.attach_process(proc)

    def end_all():
        nonlocal held
        kill_tree(proc, group=True)
        job, held = held, None
        winjob.end(job)

    async def cut():
        await use.over.wait()
        end_all()       # also what a launcher that has exited left behind: its open output would hold the turn

    if use:
        use.cpu = lambda: winjob.cpu(held, proc.pid)
        use.memory = lambda: winjob.memory(held)
    cutter = asyncio.create_task(cut()) if use else None
    try:
        async with asyncio.timeout(timeout):       # as above
            out, total = await _output(proc)
    except asyncio.TimeoutError:
        rt.kill_process()
        more = f" The limit here is {limit}s: run longer work with background=true." if timeout >= limit else ""
        raise ToolError(f"Command timed out after {timeout}s.{more}")
    finally:
        if cutter:
            cutter.cancel()
        if gpu_limit:
            end_all()
        rt.attach_process(None)
    if use and use.over.is_set():
        raise ToolError(use.why)
    text = out.decode(errors="replace")
    text = keep_start(text, len(text) - 1) if total > len(out) else text
    much = f" ({total / 1e6:.0f} MB of output, only the start is kept)" if total > len(out) else ""
    return f"exit code {proc.returncode}{much}\n{text}"


@stool("command_status", "A background command's state and the end of its log. Waits up to 30s while it runs.",
       {"job": S("Job id."), "stop": B("True to end it.")}, ["job"])
async def command_status(rt, args):
    job = rt.jobs.get(str(args["job"]).strip())      # this worker's own, of this task
    if not job:
        raise ToolError(f"No job {args['job']}. Yours: {', '.join(rt.jobs) or 'none (they end with their task)'}.")
    if said_yes(args.get("stop")):
        if job.running():
            job.note = " (stopped)"
        job.end()
        await asyncio.wait({job.watcher}, timeout=5)
    elif job.running():
        await asyncio.wait({job.watcher}, timeout=STATUS_WAIT_S)
    state = "running" if job.running() else f"exit code {job.proc.returncode}{job.note}"
    try:
        with open(safe_path(rt.org.root, job.log), "rb") as f:
            at = f.seek(max(0, f.seek(0, os.SEEK_END) - 12_000))
            tail = f.read(12_000).decode(errors="replace")
            tail = redact(re.sub(r"\A\S+", "", tail) if at else tail)[-2000:]      # half a key isn't recognized: no half words
    except OSError as e:
        tail = f"(log unreadable: {e})"
    return f"{job.id}: {state}, {(job.ended or time.time()) - job.started:.0f}s. Log {job.log}, end:\n{tail}"
