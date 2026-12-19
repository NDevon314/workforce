"""Read Claude Code sessions (including ones started in Nimbalyst, which runs Claude Code) and claude.ai data
exports, and turn them into something the company can use: a directive to continue the work, lessons for the
playbook, or a readable Markdown copy in the workspace.

Claude Code keeps each session as a JSONL transcript in ~/.claude/projects/<encoded project path>/<session id>.jsonl
(%USERPROFILE%\\.claude\\projects on Windows; CLAUDE_CONFIG_DIR moves it). Every line is one record: "user" and
"assistant" records carry an API-style message, other record types are bookkeeping and are skipped.
"""
from __future__ import annotations

import io
import json
import os
import re
import time
import zipfile
from pathlib import Path

from .secrets import redact

UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
RESUME_MARK = re.compile(r"\[resume-claude-session: ([0-9a-fA-F-]{36}) cwd: ([^\]\n]+)\]")
TAG_BLOCK = re.compile(r"<(system-reminder|local-command-stdout|local-command-stderr|command-message|command-args)>.*?</\1>", re.S)
CORRECTION = re.compile(r"^\s*(no\b|nope\b|don'?t\b|do not\b|instead\b|actually\b|stop\b|wrong\b|that'?s not\b|not what\b|"
                        r"please don'?t\b|never\b|always\b|make sure\b|remember\b|you should\b|you shouldn'?t\b)", re.I)

MAX_TEXT = 4000            # per message kept in memory
MAX_EVENTS = 5000          # per session
MAX_MARKDOWN = 5 * 1024 ** 2
MAX_EXPORT = 300 * 1024 ** 2

_scan_cache: dict[str, tuple[float, int, dict]] = {}


# --------------------------------------------------------------------------- where sessions live
def claude_home() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(env).expanduser() if env else Path.home() / ".claude"


def projects_dir() -> Path:
    return claude_home() / "projects"


def display_dir() -> str:
    """Where sessions are read from, without revealing the home folder's full path."""
    return "$CLAUDE_CONFIG_DIR/projects" if os.environ.get("CLAUDE_CONFIG_DIR") else "~/.claude/projects"


def session_file(session_id: str) -> Path | None:
    """The transcript for a session id, only if it really lies inside the Claude projects folder."""
    if not UUID.match(session_id or ""):
        return None
    root = projects_dir().resolve()
    if not root.is_dir():
        return None
    for folder in root.iterdir():
        f = (folder / f"{session_id}.jsonl")
        if f.is_file():
            rp = f.resolve()
            if root in rp.parents:
                return rp
    return None


# --------------------------------------------------------------------------- reading records
def _records(path: Path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict):
                yield d


def _clean(text: str) -> str:
    text = TAG_BLOCK.sub("", text or "").strip()
    return text


def user_prompt(d: dict) -> str | None:
    """The words a person typed, or None for tool results, system notes and slash-command plumbing."""
    if d.get("type") != "user" or d.get("isMeta") or d.get("isSidechain") or d.get("isCompactSummary"):
        return None
    msg = d.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            return None
        text = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    else:
        return None
    text = _clean(text)
    if not text or text.startswith(("<command-name>", "<local-command", "Caveat: The messages below")):
        return None
    return text


def assistant_parts(d: dict) -> tuple[str, list[dict]]:
    """(text the assistant wrote, tool calls it made) for an assistant record."""
    if d.get("type") != "assistant" or d.get("isSidechain"):
        return "", []
    content = (d.get("message") or {}).get("content")
    if isinstance(content, str):
        return content.strip(), []
    texts, tools = [], []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text" and b.get("text"):
            texts.append(b["text"])
        elif b.get("type") == "tool_use":
            tools.append({"name": str(b.get("name", "tool")), "input": b.get("input") if isinstance(b.get("input"), dict) else {}})
    return "\n".join(texts).strip(), tools


def tool_summary(tool: dict) -> tuple[str, str | None]:
    """One line describing a tool call, and the file it touched (if any)."""
    inp = tool.get("input") or {}
    path = inp.get("file_path") or inp.get("notebook_path") or inp.get("path")
    path = str(path) if isinstance(path, str) else None
    for key in ("file_path", "notebook_path", "path", "command", "pattern", "url", "query", "description", "prompt"):
        if isinstance(inp.get(key), str) and inp[key].strip():
            detail = inp[key].strip().splitlines()[0]
            return f"{tool['name']}: {detail[:160]}", path
    return tool["name"], path


# --------------------------------------------------------------------------- sessions
def scan(path: Path) -> dict:
    """Light summary of one transcript, cached by size and modification time."""
    st = path.stat()
    key = str(path)
    hit = _scan_cache.get(key)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2]
    info = {"id": path.stem, "project": None, "title": None, "summary": None, "started": None, "ended": None,
            "prompts": 0, "replies": 0, "size": st.st_size, "branch": None}
    for d in _records(path):
        ts = d.get("timestamp")
        if isinstance(ts, str):
            info["started"] = info["started"] or ts
            info["ended"] = ts
        if not info["project"] and isinstance(d.get("cwd"), str):
            info["project"] = d["cwd"]
        if not info["branch"] and isinstance(d.get("gitBranch"), str) and d["gitBranch"]:
            info["branch"] = d["gitBranch"]
        if d.get("type") == "summary" and isinstance(d.get("summary"), str):
            info["summary"] = d["summary"]
        p = user_prompt(d)
        if p:
            info["prompts"] += 1
            if not info["title"]:
                info["title"] = p
        elif d.get("type") == "assistant":
            text, _ = assistant_parts(d)
            if text:
                info["replies"] += 1
    title = info["summary"] or info["title"] or "(no prompt)"
    info["title"] = redact(" ".join(title.split())[:140])
    info["summary"] = None
    info["project"] = info["project"] or path.parent.name
    info["messages"] = info.pop("prompts") + info.pop("replies")
    if not info["ended"]:
        info["started"] = info["ended"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(st.st_mtime))
    _scan_cache[key] = (st.st_mtime, st.st_size, info)
    return info


def list_sessions(query: str = "", limit: int = 500) -> list[dict]:
    root = projects_dir()
    if not root.is_dir():
        return []
    out = []
    for folder in root.iterdir():
        if not folder.is_dir():
            continue
        for f in folder.glob("*.jsonl"):
            if not UUID.match(f.stem):
                continue
            try:
                info = scan(f)
            except OSError:
                continue
            if info["messages"] == 0:
                continue
            out.append(dict(info))
    q = query.strip().lower()
    if q:
        out = [s for s in out if q in s["title"].lower() or q in (s["project"] or "").lower() or q in s["id"]]
    out.sort(key=lambda s: s["ended"] or "", reverse=True)
    return out[:limit]


def read_session(path: Path) -> dict:
    """The conversation as a list of events: user prompts, assistant text and one-line tool calls."""
    info = scan(path)
    events, files = [], []
    for d in _records(path):
        ts = d.get("timestamp") if isinstance(d.get("timestamp"), str) else None
        p = user_prompt(d)
        if p:
            events.append({"role": "user", "text": p[:MAX_TEXT], "ts": ts})
        elif d.get("type") == "assistant":
            text, tools = assistant_parts(d)
            if text:
                events.append({"role": "assistant", "text": text[:MAX_TEXT], "ts": ts})
            for tl in tools:
                line, f = tool_summary(tl)
                events.append({"role": "tool", "text": line, "ts": ts})
                if f and tl["name"] in ("Edit", "Write", "MultiEdit", "NotebookEdit", "Read") and f not in files:
                    files.append(f)
        if len(events) > MAX_EVENTS:
            events = events[-MAX_EVENTS:]
    return {**info, "events": events, "files": files[:200]}


# --------------------------------------------------------------------------- turning a session into work
def continue_directive(sess: dict, note: str = "") -> str:
    """A directive asking the company to pick up where a session stopped, with the resume marker."""
    ev = sess["events"]
    goal = next((e["text"] for e in ev if e["role"] == "user"), sess["title"])
    talk = [e for e in ev if e["role"] in ("user", "assistant")][-6:]
    edited = [f for f in sess["files"]][:30]
    lines = [
        "Continue work from an imported Claude Code session.",
        f"Original goal: {goal[:1500]}",
        f"Project folder: {sess['project']}",
        f"Session: {sess['id']} (started {sess['started'] or '?'}, last active {sess['ended'] or '?'})"
        + (f", git branch {sess['branch']}" if sess.get("branch") else ""),
        "Where it left off (last exchanges):",
        *[f"- {'Boss' if e['role'] == 'user' else 'Claude'}: {' '.join(e['text'].split())[:400]}" for e in talk],
    ]
    if edited:
        lines.append("Files it worked on: " + ", ".join(edited))
    if note.strip():
        lines.append(f"Extra instructions from the boss: {note.strip()[:1500]}")
    lines += [
        "A Claude Code (coder) worker can continue the exact session, with its full history, in that project folder.",
        "When you assign the coding work, copy this line unchanged into that task's instructions:",
        resume_line(sess["id"], sess["project"]),
    ]
    return redact("\n".join(lines))


def business_plan_directive(*, source: str, title: str, transcript: str, events: list[dict], cfg: dict,
                            approve_first: bool = True, note: str = "", project: str | None = None,
                            session_id: str | None = None) -> str:
    """The first directive for a business started from an imported session or conversation."""
    users = [e for e in events if e["role"] == "user"]
    goal = users[0]["text"] if users else title
    talk = [e for e in events if e["role"] in ("user", "assistant")][-6:]
    h = cfg.get("hiring", {})
    lines = [
        f'Start this business from an imported {source}: "{title}".',
        f"The full transcript is in the workspace at {transcript}. Read it first: it holds the idea and the work so far.",
        f"What it started with: {' '.join(goal.split())[:1500]}",
        "Where it ended (last exchanges):",
        *[f"- {'Boss' if e['role'] == 'user' else 'Claude'}: {' '.join(e['text'].split())[:400]}" for e in talk],
    ]
    if project:
        lines.append(f"Project folder of the original session: {project}")
    if note.strip():
        lines.append(f"Extra instructions from the boss: {note.strip()[:1500]}")
    lines += [
        "",
        "Turn it into a business that Workforce can run:",
        "1. Write BUSINESS_PLAN.md at the workspace root:",
        "   - the goal and the offer: what this business makes or sells, for whom, and why it can win",
        "   - what success looks like at 30 and 90 days, with measurable targets",
        "   - the main risks, and a cheap way to test the riskiest assumption first",
        "   - what it needs from the boss: money, accounts, logins and decisions (agents can't sign up for or pay for things)",
        "2. Design the organization: departments, their leaders and teams, and each role's tier. Prefer free local tiers "
        "where they're good enough and Claude tiers where quality or judgment matters. Check what's actually installed "
        "and running with recommend_brains before choosing, and stay within the limits: "
        f"{h.get('max_depth', 5)} levels of management, {h.get('max_reports', 6)} direct reports per leader, and the daily Claude budget.",
        "3. A phased roadmap: milestones for each phase, and the first tasks for each department. Put it in BUSINESS_PLAN.md.",
    ]
    if approve_first:
        how = ("send BUSINESS_PLAN.md to the boss with send_roadmap to ask for approval (once: don't also ask in a report)"
               if cfg.get("limits", {}).get("roadmap_approval", True) else
               "report the plan to the boss in a short summary and ask for approval")
        lines.append(f"4. Then {how}. Don't hire beyond the "
                     "CEO and Chief of Staff or start phase 1 until the boss says yes; adjust the plan if asked.")
    else:
        lines.append("4. Then hire the first teams and start phase 1 right away. Report the plan to the boss as you go.")
    if session_id and project:
        lines += ["If continuing the original coding work is part of the plan, a Claude Code (coder) worker can resume the "
                  "exact session. Copy this line unchanged into that task's instructions:", resume_line(session_id, project)]
    return redact("\n".join(lines))


def resume_line(session_id: str, cwd: str) -> str:
    return f"[resume-claude-session: {session_id} cwd: {cwd}]"


def resume_marker(org, task) -> tuple[str, str] | None:
    """The Claude Code session a task should resume, if its brief (or the work it came from) names one.

    A task's own instructions or handoff notes always count. Otherwise the first Claude Code task of a directive
    that names a session resumes it, so later tasks of the same directive don't fight over one session.
    """
    def found(text: str | None):
        m = RESUME_MARK.search(text or "")
        if m and UUID.match(m.group(1)) and Path(m.group(2).strip()).is_dir():
            return m.group(1), m.group(2).strip()
        return None

    own = found(getattr(task, "instructions", "")) or found(getattr(task, "handoff_notes", ""))
    if own:
        return own
    chain, cur, seen = [], task, 0
    while cur is not None and getattr(cur, "parent_task_id", None) and seen < 10:
        cur = org.tasks.get(cur.parent_task_id)
        seen += 1
        if cur is not None:
            chain.append(cur.instructions)
    did = getattr(task, "directive_id", None)
    d = org.directives.get(did) if did else None
    hops = 0
    while d is not None and hops < 5:
        chain.append(d.text)
        d = org.directives.get(d.origin_id) if getattr(d, "origin_id", None) else None
        hops += 1
    used = org.__dict__.setdefault("_resumed_sessions", set())
    for text in chain:
        hit = found(text)
        if hit and (did, hit[0]) not in used:
            used.add((did, hit[0]))
            return hit
    return None


# --------------------------------------------------------------------------- lessons
def lesson_candidates(events: list[dict], topic: str) -> list[dict]:
    """Deterministic guesses at reusable lessons: the corrections a person made, and how it ended."""
    out, prev = [], None
    for e in events:
        if e["role"] == "user" and prev == "assistant":
            first = " ".join(e["text"].split())
            if CORRECTION.search(first) or " instead of " in first.lower():
                out.append({"topic": topic, "text": first[:300], "checked": True, "kind": "correction"})
        if e["role"] in ("user", "assistant"):
            prev = e["role"]
    seen, uniq = set(), []
    for c in out:
        k = c["text"].lower()
        if k not in seen:
            seen.add(k)
            uniq.append(c)
    uniq = uniq[:10]
    last = next((e for e in reversed(events) if e["role"] == "assistant"), None)
    if last:
        uniq.append({"topic": topic, "text": "Outcome: " + " ".join(last["text"].split())[:280], "checked": False,
                     "kind": "outcome"})
    for c in uniq:
        c["text"] = redact(c["text"])
    return uniq


def topic_for(project: str | None, title: str) -> str:
    base = Path(project).name if project else ""
    return (base or " ".join(title.split()[:3]) or "imported")[:60]


# --------------------------------------------------------------------------- Markdown
def slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return (s[:50].strip("-") or "session")


def session_markdown(sess: dict) -> str:
    out = [f"# {sess['title']}", "",
           f"- Imported from Claude Code session `{sess['id']}`",
           f"- Project folder: `{sess['project']}`",
           f"- Started {sess['started'] or '?'}, last active {sess['ended'] or '?'}"]
    if sess.get("branch"):
        out.append(f"- Git branch: `{sess['branch']}`")
    out.append("")
    for e in sess["events"]:
        if e["role"] == "tool":
            out.append(f"- *{e['text']}*")
        else:
            out += ["", f"### {'You' if e['role'] == 'user' else 'Claude'}", "", e["text"], ""]
    return _cap(redact("\n".join(out)))


def conversation_markdown(conv: dict) -> str:
    out = [f"# {conv['name']}", "", f"- Imported from claude.ai conversation `{conv['uuid']}`",
           f"- Created {conv.get('created_at') or '?'}", ""]
    for m in conv["messages"]:
        out += ["", f"### {'You' if m['role'] == 'user' else 'Claude'}", "", m["text"], ""]
    return _cap(redact("\n".join(out)))


def _cap(text: str) -> str:
    data = text.encode("utf-8")
    if len(data) <= MAX_MARKDOWN:
        return text
    return data[:MAX_MARKDOWN].decode("utf-8", errors="ignore") + "\n\n*(cut: the transcript was too long)*\n"


# --------------------------------------------------------------------------- claude.ai export
def read_export(data: bytes) -> list:
    """conversations.json from a claude.ai data export, given either that file or the export's .zip."""
    if data[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            member = next((i for i in z.infolist() if i.filename.replace("\\", "/").split("/")[-1] == "conversations.json"), None)
            if not member:
                raise ValueError("That zip has no conversations.json. Use the export from claude.ai (Settings, Privacy, Export data).")
            if member.file_size > MAX_EXPORT:
                raise ValueError("conversations.json is too large to import (over 300 MB).")
            data = z.read(member)
    try:
        parsed = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("That isn't a claude.ai export: conversations.json couldn't be read.")
    if isinstance(parsed, dict):
        parsed = parsed.get("conversations") or []
    if not isinstance(parsed, list):
        raise ValueError("That isn't a claude.ai export: expected a list of conversations.")
    return parsed


def _message_text(m: dict) -> str:
    text = m.get("text") if isinstance(m.get("text"), str) else ""
    if not text and isinstance(m.get("content"), list):
        text = "\n".join(b.get("text", "") for b in m["content"] if isinstance(b, dict) and b.get("type") == "text")
    return (text or "").strip()


def conversation(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    uuid = str(raw.get("uuid") or raw.get("id") or "")
    if not uuid:
        return None
    msgs = []
    for m in raw.get("chat_messages") or raw.get("messages") or []:
        if not isinstance(m, dict):
            continue
        text = _message_text(m)
        if not text:
            continue
        sender = str(m.get("sender") or m.get("role") or "")
        msgs.append({"role": "user" if sender in ("human", "user") else "assistant", "text": text[:MAX_TEXT * 5],
                     "ts": m.get("created_at")})
    return {"uuid": uuid, "name": redact(str(raw.get("name") or "").strip() or "(untitled conversation)")[:140],
            "created_at": raw.get("created_at"), "updated_at": raw.get("updated_at"), "messages": msgs}


def conversations(raw_list: list) -> list[dict]:
    out = [c for c in (conversation(r) for r in raw_list) if c]
    out.sort(key=lambda c: str(c.get("updated_at") or c.get("created_at") or ""), reverse=True)
    return out
