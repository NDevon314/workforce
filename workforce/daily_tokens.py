"""Local-day attribution. Record deltas, never infer today's spend from lifetime totals."""
import hashlib
import re
import time


def today():
    return time.strftime("%Y-%m-%d")


def fresh():
    return {"day": today(), "since": time.time(), "total": 0, "tasks": {}}


def _row(day, task):
    return day["tasks"].setdefault(task.id, {"title": task.title[:180], "people": {}, "tokens": 0})


def _day(org):
    if org.daily_tokens["day"] != today():
        org.daily_tokens = fresh()
        org.daily_tokens["since"] = 0
    return org.daily_tokens


def _bump(counts, key, value=1):
    counts[key] = counts.get(key, 0) + value


def _seen(row, kind, value):
    counts = row["counts"]
    _bump(counts, kind)
    if not isinstance(value, str) or not value.strip():
        return
    digest = hashlib.blake2s(value.strip().encode("utf8", "replace"), digest_size=8).hexdigest()
    recent = row.setdefault("recent_" + kind, [])
    if digest in recent:
        _bump(counts, "repeat_" + kind)
        recent.remove(digest)
    recent.append(digest)
    del recent[:-64]


def _direct_read(command):
    """Recognize a simple file read, including Codex shell wrappers. Never execute or expand it."""
    wrapper = re.fullmatch(r"""(?i)[^;\n|]*?(?:powershell|pwsh|bash|sh)(?:\.exe)?["']?\s+(?:-command|-lc|-c)\s+(.+)""", command)
    if wrapper:
        command = wrapper[1].strip()
        if command[:1] in ("'", '"') and command.endswith(command[0]):
            command = command[1:-1]
    match = re.fullmatch(r"""(?i)(?:cat|get-content|type)\s+(?:(?:-literalpath|-path|--)\s+)?("[^"]+"|'[^']+'|[^\s;|&<>]+)""", command)
    if match and not match[1].startswith("-"):
        return match[1].strip("\"'")


def observe(rt, name=None, args=None, *, output=None):
    """Tool attempts and reported output only. Do not store tool text or expose fingerprints."""
    org = rt.org
    key = getattr(rt.agent, "current_task_id", None)
    if not key or not hasattr(org, "daily_tokens"):
        return
    task = org.tasks.get(key)
    if not task:
        return
    row = _row(_day(org), task)
    counts = row.setdefault("counts", {})
    if output is not None:
        _bump(counts, "characters", len(output))
        return
    _bump(counts, "steps")
    tool = re.split(r"__|\.", str(name))[-1].lower()
    args = args if isinstance(args, dict) else {}
    if tool in ("read", "read_file"):
        _seen(row, "reads", args.get("file_path") or args.get("path"))
    elif tool in ("shell", "bash", "powershell", "run_command"):
        command = args.get("command")
        if isinstance(command, str) and (path := _direct_read(command.strip())):
            _seen(row, "reads", str(args["cwd"]) + "\0" + path if args.get("cwd") else path)
        if isinstance(command, str) and args.get("cwd"):
            command = str(args["cwd"]) + "\0" + command
        _seen(row, "commands", command)


def record(org, tokens, task=None, agent=None):
    if tokens <= 0:
        return
    day = _day(org)
    day["total"] += tokens
    if task and agent:
        row = _row(day, task)
        row["tokens"] += tokens
        row["people"][agent.id] = agent.name


def _summary(org, key, row):
    title = row["title"]
    review = bool(re.search(r"\b(review|verify|audit|check|qa|test)\b", title, re.I))
    # A title alone cannot establish whose work was checked.
    task = org.tasks.get(key)
    other = False
    if review and task:
        for ref in re.findall(r"\btk_[a-zA-Z0-9]+\b", title + " " + task.instructions):
            target = org.tasks.get(ref)
            if target and target.assignee_id and target.assignee_id not in row["people"]:
                other = True
                break
    return {"title": title, "status": task.status if task else "", "tokens": row["tokens"], "people": list(row["people"].values()),
            "counts": dict(row.get("counts", {})), "possible_review": review, "references_other": other}


def snapshot(companies):
    rows = []
    date = today()
    for cid, org in companies.orgs.items():
        day = org.daily_tokens
        if day["day"] != date:
            day = {"total": 0, "tasks": {}, "since": 0}
        top = sorted(((k, v) for k, v in day["tasks"].items() if v["tokens"]), key=lambda pair: -pair[1]["tokens"])[:5]
        tasks = [_summary(org, key, row) for key, row in top]
        rows.append({"id": cid, "name": companies.meta[cid]["name"], "tokens": day["total"], "tasks": tasks,
                     "since": day["since"]})
    return {"day": date, "total": sum(r["tokens"] for r in rows),
            "businesses": sorted(rows, key=lambda r: -r["tokens"])}
