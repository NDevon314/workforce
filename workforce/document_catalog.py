"""Owner documents drawn from existing workspace records. Reading never starts an approval."""
from __future__ import annotations

import json
import os
import re
import stat
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

from . import artifacts, decisions, roadmaps

_TEXT = {".md", ".markdown", ".txt", ".rst", ".html", ".htm"}
_SUPPORTED = _TEXT | {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_LINK = re.compile(r"""(?:\]\((?:<([^>\n]+)>|([^) \n][^)\n]*))\)|(?<!\w)[\x60"']([^\x60"'\n]{1,512})[\x60"'](?!\w)|(?<![\w:/\\.-])([\w.-]+(?:[/\\][\w.-]+)*\.\w+))""")
_CHANGED = "Changed since you approved it"
_NEEDS = "Needs your OK"


def safe_path(org, rel) -> Path | None:
    """Accept only a local, regular file, without hidden folders, streams or junctions."""
    name = str(rel).replace("\\", "/")
    if (not name or name.startswith("/") or ":" in name or "\x00" in name or decisions.is_record(name)
            or Path(name).suffix.lower() not in _SUPPORTED):
        return None
    try:
        root = Path(org.root).resolve()
        p = root
        for part in Path(name).parts:
            if (part.startswith(".") or part.endswith((".", " ")) or part.lower() in ("node_modules", "__pycache__")
                    or re.fullmatch(r"(?:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?", part, re.I)):
                return None
            p /= part
            info = p.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return None
        resolved = p.resolve(strict=True)
        if resolved.is_relative_to(root) and resolved.is_file() and not any(
                x.startswith(".") for x in resolved.relative_to(root).parts):
            return resolved
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def file_version(path: Path) -> str:
    info = path.stat()
    return f"{info.st_mtime_ns}-{info.st_size}"


class _Readable(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head", "template"):
            self.hidden += 1
        if not self.hidden:
            if re.fullmatch(r"h[1-6]", tag):
                self.parts.append("\n\n" + "#" * int(tag[1]) + " ")
            elif tag in ("p", "br", "div", "li", "tr", "section"):
                self.parts.append("\n")
            elif tag in ("td", "th"):
                self.parts.append("  ")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head", "template"):
            self.hidden = max(0, self.hidden - 1)
        if re.fullmatch(r"h[1-6]", tag):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_text(raw: str) -> str:
    parser = _Readable()
    try:
        parser.feed(raw)
        parser.close()
    except (ValueError, AssertionError):
        return ""
    return "".join(parser.parts)


def _paths(item):
    for path in item.images:
        yield path
    for pair in item.pairs:
        if isinstance(pair, (list, tuple)):
            yield from pair
    for match in _LINK.finditer(item.text):
        path = next(x for x in match.groups() if x)
        yield unquote(path.split("#")[0].split("?")[0].strip())


def _intro(p):
    text = ""
    if p.suffix.lower() in _TEXT:
        with p.open("rb") as f:
            text = f.read(16384).decode("utf-8-sig", "replace")
        if p.suffix.lower() in (".html", ".htm"):
            text = html_text(text)
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    if lines and lines[0] == "---" and "---" in lines[1:]:
        lines = lines[lines.index("---", 1) + 1:]
    head = next((i for i, x in enumerate(lines) if re.match(r"^#{1,6}\s+", x)), 0)
    title = re.sub(r"[_-]+", " ", p.stem).strip()
    if lines and len(lines[head]) <= 145:
        title = lines[head].strip("# *") or title
    summary = next((x for x in lines[head:] if x.strip("# *") != title and not x.startswith(("#", "|", "!["))
                    and re.search(r"\w", x)), "")
    return title[:145], summary.strip("* ")[:180]


def _group(path, title, linked, tracked):
    words = re.sub(r"[\W_]+", " ", f"{title} {path.stem}").lower()
    if tracked:
        return "Plan"
    if artifacts.kind_of(str(path)) == "image":
        if linked or re.search(r"\b(concepts?|sheets?|storyboards?|mood ?boards?|mockups?|style frames?|artboards?)\b", words):
            return "Art"
        return None
    for group, pattern in (
        ("Pitch", r"pitch(?:es)?|decks?|proposals?"),
        ("Plan", r"road ?maps?|plans?|milestones?|strategy"),
        ("Art", r"art sheets?|concept art|storyboards?|mood ?boards?"),
        ("Design", r"designs?|concepts?|specifications?|specs?|gdd|wireframes?|mockups?|style guide"),
        ("Reports", r"reports?|analysis|research|findings|review|briefings?|summar(?:y|ies)|retrospective"),
    ):
        if re.search(rf"\b(?:{pattern})\b", words):
            return group
    return "Reports" if linked else None


def _approved_paths(org):
    """Re-recording an output resets its verdict. Look for earlier decisions in the recent audit trail."""
    approved = set()
    try:
        with (org.meta / "audit.jsonl").open("rb") as f:
            f.seek(max(0, f.seek(0, 2) - 2_000_000))
            for line in f:
                if b"approve_output" not in line:
                    continue
                try:
                    event = json.loads(line)
                    if event["action"] == "approve_output":
                        approved.update(event["detail"]["paths"])
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        pass
    return approved


def catalog(org) -> list[dict]:
    root = Path(org.root).resolve()
    entries = {}

    def add(path, **fields):
        name = str(path).replace("\\", "/").removeprefix("./")
        if Path(name).suffix.lower() not in _SUPPORTED:
            return
        entry = entries.setdefault(os.path.normcase(name), {"name": name})
        entry.update(fields)

    for row in list(org.artifacts):
        add(row["path"], artifact=row)
    for rel in list(org.roadmaps.get("marked", [])):
        add(rel, tracked=True)
    for rel, record in list(org.roadmaps.get("files", {}).items()):
        add(rel, tracked=True, record=record)
    for item in list(org.feed):
        if item.kind in ("report", "briefing", "question"):
            for path in _paths(item):
                add(path, source=item.from_id)
    card_only = set()
    for q in list(org.questions.values()):
        if q.to_id != "human":
            continue
        links = {r for r in _paths(q) if Path(r).suffix.lower() in _SUPPORTED}
        request = q.approval or re.search(r"\b(?:approve|approval|sign off|your ok)\b", q.text, re.I)
        if request and q.status == "answered" and len(links) == 1 and not q.roadmap_for and not q.gated_tool:
            if re.fullmatch(r"approved?[.!]?", q.answer.partition(f"\n{decisions.ADDED}: ")[0].strip(), re.I):
                add(next(iter(links)), approved_at=q.closed_ts or q.ts)
        if q.status == "open" and not q.roadmap_for and (request or q.plan_for):
            flags = decisions.flags(q)
            if (q.plan_for or q.kickoff_for or q.checkin or q.gated_tool or q.fixed or len(links) != 1
                    or flags["multi"] or flags["ambiguous"] or flags["choices"]):
                card_only.add(q.id)
        for rel in links:
            add(rel, source=q.from_id)
            if request and not q.roadmap_for and q.status == "open":
                add(rel, approval=q.id)
        if q.roadmap_for:
            add(q.roadmap_for, tracked=True, source=q.from_id)
            if q.status == "open":
                add(q.roadmap_for, approval=q.id)

    result = []
    approved = _approved_paths(org)
    for item in entries.values():
        p = safe_path(org, item["name"])
        if p is None:
            continue
        try:
            version = file_version(p)
            ts = p.stat().st_mtime
            title, summary = _intro(p)
        except OSError:
            continue
        rel = p.relative_to(root).as_posix()
        art, rec = item.get("artifact", {}), item.get("record", {})
        tracked = item.get("tracked", False)
        group = _group(p, title, "source" in item, tracked)
        if not group:
            continue
        aid = art.get("agent_id") or rec.get("by") or item.get("source") or ""
        author = org.agents[aid].name if aid in org.agents else "Workforce"
        qid = item.get("approval", "")
        state = "For reading"
        older = art.get("status") in ("aside", "rejected")
        if rec:
            current = roadmaps.state(org, rec)
            older = current in ("stopped", "replaced", "restoring")
            if current == "pending":
                qid = rec["qid"]
            if current == "approved":
                # Check the saved approval without running the scheduler or changing cards from a read.
                approved_text = roadmaps._kept(org, rel, "ok")
                state = _CHANGED if roadmaps.changed(approved_text, roadmaps._read(p)) else "Approved"
            elif rec.get("ok"):
                state = _CHANGED
        elif art.get("status") == "approved":
            state = _CHANGED if ts > (art.get("decided_ts") or ts) else "Approved"
        elif "approved_at" in item and not art:
            state = _CHANGED if ts > item["approved_at"] else "Approved"
        elif rel in approved and art.get("status") == "new":
            state = _CHANGED
        held = bool(qid in org.questions and decisions.held(org, org.questions[qid]))
        if qid:
            if state != _CHANGED:
                state = _NEEDS
            older = False
        result.append(dict(path=rel, title=title, summary=summary or f"{group} from {author}", group=group,
                           ts=ts, author=author, agent_id=aid, state=state, older=older, qid=qid,
                           version=version, artifact=bool(art), roadmap=tracked, card_only=qid in card_only, held=held))
    # Explicitly numbered revisions of the same title, unlike numbered art alternatives.
    latest = {}
    for row in result:
        path = Path(row["path"])
        if row["roadmap"] or row["older"] or row["group"] == "Art" or row["qid"]:
            continue
        if match := re.fullmatch(r"(.+?)[._ -]+v(?:ersion)?[._ -]*(\d{1,6})", path.stem, re.I):
            key = (path.parent, match[1].lower(), path.suffix.lower())
            rank = int(match[2])
            old = latest.get(key)
            if old and old[0] != rank:
                if old[0] > rank:
                    row["older"] = True
                    continue
                old[1]["older"] = True
            latest[key] = rank, row
    return sorted(result, key=lambda row: (row["older"], row["state"] not in (_NEEDS, _CHANGED), -row["ts"]))
