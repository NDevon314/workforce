"""Local-day attribution. Record deltas, never infer today's spend from lifetime totals."""
import re
import time


def today():
    return time.strftime("%Y-%m-%d")


def fresh():
    return {"day": today(), "since": time.time(), "total": 0, "tasks": {}}


def record(org, tokens, task=None, agent=None):
    if tokens <= 0:
        return
    if org.daily_tokens["day"] != today():
        org.daily_tokens = fresh()
        org.daily_tokens["since"] = 0
    day = org.daily_tokens
    day["total"] += tokens
    if task and agent:
        row = day["tasks"].setdefault(task.id, {"title": task.title[:180], "people": {}, "tokens": 0})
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
    return {"title": title, "tokens": row["tokens"], "people": list(row["people"].values()),
            "possible_review": review, "references_other": other}


def snapshot(companies):
    rows = []
    date = today()
    for cid, org in companies.orgs.items():
        day = org.daily_tokens
        if day["day"] != date:
            day = {"total": 0, "tasks": {}, "since": 0}
        top = sorted(day["tasks"].items(), key=lambda pair: -pair[1]["tokens"])[:5]
        tasks = [_summary(org, key, row) for key, row in top]
        rows.append({"name": companies.meta[cid]["name"], "tokens": day["total"], "tasks": tasks,
                     "since": day["since"]})
    return {"day": date, "total": sum(r["tokens"] for r in rows),
            "businesses": sorted(rows, key=lambda r: -r["tokens"])}
