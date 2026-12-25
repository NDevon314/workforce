"""Live business metrics over an Org: utilization, success rates, health scores, department rollups, directive progress.

Read-only: it never changes the org, it just samples and summarizes it for the dashboard."""
from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import TYPE_CHECKING

from . import errorlog
from .config import METERED, real_provider

if TYPE_CHECKING:
    from .org import Org

BUSY = {"thinking", "acting", "blocked"}
WINDOW_S = 600
SAMPLE_S = 2.0


def band(score: float | None) -> str:
    if score is None:
        return "none"
    return "green" if score >= 75 else "amber" if score >= 50 else "red"


def pct(n: float, d: float) -> float | None:
    return round(100.0 * n / d, 1) if d else None


class Metrics:
    def __init__(self, org: "Org"):
        self.org = org
        self.samples: dict[str, deque] = {}
        self.alive_s: dict[str, float] = {}
        self.busy_s: dict[str, float] = {}

    # ------------------------------------------------------------------ sampling
    def sample(self) -> None:
        maxlen = int(WINDOW_S / SAMPLE_S)
        for a in self.org.agents.values():
            if not a.alive:
                continue
            busy = a.status in BUSY
            self.samples.setdefault(a.id, deque(maxlen=maxlen)).append(1 if busy else 0)
            self.alive_s[a.id] = self.alive_s.get(a.id, 0.0) + SAMPLE_S
            if busy:
                self.busy_s[a.id] = self.busy_s.get(a.id, 0.0) + SAMPLE_S

    async def run_forever(self) -> None:
        tick = 0
        while True:
            await asyncio.sleep(SAMPLE_S)
            try:
                self.sample()
                tick += 1
                if tick % 2 == 0:  # every ~4s
                    self.org.bus.emit("metrics", self.compute())
            except Exception as e:  # metrics must never take the company down
                errorlog.note("activity figures", e)

    def utilization(self, agent_id: str) -> float | None:
        s = self.samples.get(agent_id)
        if not s:
            return None
        return round(100.0 * sum(s) / len(s), 1)

    # ------------------------------------------------------------------ compute
    def _paid_tier(self, tier: str) -> bool:
        return real_provider(self.org.cfg["tiers"].get(tier, {})) in METERED

    def agent_metrics(self, a) -> dict:
        org = self.org
        fin = a.tasks_done + a.tasks_failed
        fail_rate = a.tasks_failed / fin if fin else 0.0
        durations = []
        for tid in a.task_history[-30:]:
            t = org.tasks.get(tid)
            if t and t.status == "done" and t.assignee_id == a.id:
                durations.append(max(0.0, t.updated_ts - t.created_ts))
        health = 100.0
        held_up = bool(a.stuck_infra)      # held up by Ollama/ComfyUI/the rate limit: not the agent's health
        if a.stuck and not held_up:
            health -= 40
        if a.status == "error" and not held_up:
            health -= 50
        health -= fail_rate * 60          # failing everything puts you in the red, even without getting stuck
        health -= min(a.times_stuck * 8, 30)
        if len(a.queue) > 3:
            health -= 10
        health = max(0.0, min(100.0, health)) if a.alive else None
        tokens = a.tokens_in + a.tokens_out
        paid = self._paid_tier(a.tier) and not (a.effective_tier and not self._paid_tier(a.effective_tier))
        return {
            "id": a.id, "name": a.name, "kind": a.kind, "tier": a.tier, "alive": a.alive,
            "utilization_pct": self.utilization(a.id),
            "lifetime_busy_pct": pct(self.busy_s.get(a.id, 0.0), self.alive_s.get(a.id, 0.0)),
            "success_pct": pct(a.tasks_done, fin),
            "tasks_done": a.tasks_done, "tasks_failed": a.tasks_failed,
            "avg_task_s": round(sum(durations) / len(durations), 1) if durations else None,
            "tokens": tokens, "paid": paid, "cost_usd": round(a.cost_usd, 4),
            "health": None if health is None else round(health), "health_band": band(health) if a.alive else "none",
            "stuck": a.stuck, "held_up_by": a.stuck_infra, "times_stuck": a.times_stuck, "tasks_blocked": a.tasks_blocked, "queue": len(a.queue),
        }

    def compute(self) -> dict:
        org = self.org
        now = time.time()
        agents = {a.id: self.agent_metrics(a) for a in org.agents.values()}
        live = [a for a in org.agents.values() if a.alive]

        # ---- departments: every live leader and its whole live subtree
        departments = []
        for lead in [a for a in live if a.kind == "leader"]:
            members = [lead] + org.subtree(lead.id)
            ids = {m.id for m in members}
            all_ids = ids | {x.id for x in org.all_descendants(lead.id)}  # include fired, for history
            tasks = [t for t in org.tasks.values() if t.assignee_id in all_ids or t.assigned_by in ids]
            done = [t for t in tasks if t.status == "done"]
            failed = [t for t in tasks if t.status == "failed"]
            open_ = [t for t in tasks if t.open]
            utils = [agents[m.id]["utilization_pct"] for m in members if agents[m.id]["utilization_pct"] is not None]
            healths = [agents[m.id]["health"] for m in members if agents[m.id]["health"] is not None]
            stuck = sum(1 for m in members if m.stuck and not m.stuck_infra)
            tok_paid = tok_local = 0
            for x in [lead] + org.all_descendants(lead.id):
                t = x.tokens_in + x.tokens_out
                if agents[x.id]["paid"]:
                    tok_paid += t
                else:
                    tok_local += t
            health = (sum(healths) / len(healths) - 10 * stuck) if healths else None
            health = None if health is None else max(0.0, min(100.0, health))
            departments.append({
                "id": lead.id, "name": lead.name, "title": lead.title, "parent_id": lead.parent_id,
                "depth": org.depth(lead), "headcount": len(members),
                "leaders": sum(1 for m in members if m.kind == "leader"), "workers": sum(1 for m in members if m.kind == "worker"),
                "busy_pct": round(sum(utils) / len(utils), 1) if utils else None,
                "success_pct": pct(len(done), len(done) + len(failed)),
                "open": len(open_), "done": len(done), "failed": len(failed), "stuck": stuck,
                "throughput_per_hr": sum(1 for t in done if now - t.updated_ts <= 3600),
                "tokens": tok_paid + tok_local, "tokens_paid": tok_paid, "tokens_local": tok_local,
                "health": None if health is None else round(health), "band": band(health),
            })
        departments.sort(key=lambda d: self._tree_key(d["id"]))

        # ---- directives: progress over every task that serves them
        directives = []
        children: dict[str, list[str]] = {}
        for x in org.directives.values():
            o = getattr(x, "origin_id", None)
            if o:
                children.setdefault(o, []).append(x.id)

        def family(did: str) -> set[str]:
            out, stack = set(), [did]
            while stack:
                cur = stack.pop()
                if cur not in out:
                    out.add(cur)
                    stack.extend(children.get(cur, []))
            return out

        for d in org.directives.values():
            fam = family(d.id)
            ts = [t for t in org.tasks.values() if t.directive_id in fam and t.status != "cancelled"]
            n_done = sum(1 for t in ts if t.status == "done")
            n_failed = sum(1 for t in ts if t.status == "failed")
            n_open = sum(1 for t in ts if t.open)
            progress = 100.0 if d.status == "closed" else (pct(n_done, len(ts)) or 0.0)
            directives.append({
                "id": d.id, "text": d.text, "status": d.status, "owner": d.to_id,
                "origin_id": getattr(d, "origin_id", None), "children": children.get(d.id, []),
                "progress_pct": progress, "tasks": len(ts), "done": n_done, "failed": n_failed, "open": n_open,
                "age_s": round((d.closed_ts or now) - d.ts),
            })
        directives.sort(key=lambda x: (x["status"] == "closed", -x["age_s"] if x["status"] == "closed" else x["age_s"]))

        # ---- tiers
        tiers = []
        for name, tc in org.cfg["tiers"].items():
            people = [a for a in org.agents.values() if a.tier == name]
            done = sum(a.tasks_done for a in people)
            failed = sum(a.tasks_failed for a in people)
            tiers.append({
                "tier": name, "label": tc.get("label", name), "paid": real_provider(tc) in METERED,
                "provider": real_provider(tc), "headcount": sum(1 for a in people if a.alive),
                "tokens": sum(a.tokens_in + a.tokens_out for a in people),
                "done": done, "failed": failed, "success_pct": pct(done, done + failed),
            })

        # ---- company
        utils = [agents[a.id]["utilization_pct"] for a in live if agents[a.id]["utilization_pct"] is not None]
        healths = [agents[a.id]["health"] for a in live if agents[a.id]["health"] is not None]
        tot_done = sum(a.tasks_done for a in org.agents.values())
        tot_failed = sum(a.tasks_failed for a in org.agents.values())
        tok_all = sum(a.tokens_in + a.tokens_out for a in org.agents.values())
        tok_local = sum(a.tokens_in + a.tokens_out for a in org.agents.values() if not agents[a.id]["paid"])
        stuck = sum(1 for a in live if a.stuck and not a.stuck_infra)
        company = {
            "staff": len(live), "leaders": sum(1 for a in live if a.kind == "leader"),
            "workers": sum(1 for a in live if a.kind == "worker"),
            "fired": sum(1 for a in org.agents.values() if not a.alive and a.role_tag != "temp"),   # not research temps
            "busy_pct": round(sum(utils) / len(utils), 1) if utils else None,
            "success_pct": pct(tot_done, tot_done + tot_failed),
            "open_tasks": sum(1 for t in org.tasks.values() if t.open),
            "done_tasks": tot_done, "failed_tasks": tot_failed, "stuck": stuck,
            "open_directives": sum(1 for d in org.directives.values() if d.status == "open"),
            "claude_tokens_today": int(org.claude_usage.get("tokens", 0)),
            "claude_budget": int(org.cfg["limits"].get("claude_daily_token_budget") or 0),
            "tokens": tok_all, "local_share_pct": pct(tok_local, tok_all),
            "health": round(max(0.0, sum(healths) / len(healths) - 5 * stuck)) if healths else None,
        }
        company["band"] = band(company["health"])
        return {"ts": now, "agents": agents, "departments": departments, "directives": directives,
                "tiers": tiers, "company": company}

    def _tree_key(self, agent_id: str) -> tuple:
        """Sort key that lists departments in org-chart (depth-first) order."""
        chain = []
        cur = self.org.agents.get(agent_id)
        seen = set()
        while cur and cur.id not in seen:
            seen.add(cur.id)
            chain.append(cur.hired_ts)
            cur = self.org.agents.get(cur.parent_id) if cur.parent_id else None
        return tuple(reversed(chain))
