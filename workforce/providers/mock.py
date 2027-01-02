"""A scripted brain for demos and tests. It drives the real tools (hire, assign, fire, report...), so everything
except the language model itself is exercised. It reads org state directly to decide what to do."""
from __future__ import annotations

import asyncio
import random
import re
import uuid

from .base import Provider, Reply, ToolCall

DEPT_PAIRS = [
    (("VP Research", "Research the problem space, users and competitors."), ("VP Production", "Produce the deliverables.")),
    (("Head of Design", "Visual identity, layouts and imagery."), ("Head of Engineering", "Build and test the software.")),
    (("Head of Content", "Copy, docs and messaging."), ("Head of Operations", "Processes, checklists and tooling.")),
]
LEAD_TITLES = ["Team Lead", "Project Manager", "Studio Lead", "Squad Lead"]
WORKER_TITLES = ["Analyst", "Writer", "Designer", "Engineer", "Researcher", "Illustrator", "QA Specialist"]


KICKOFF = [{"topic": t, "question": q, "options": o} for t, q, o in (
    ("first_result", "What should we finish first?", ["A small first version", "The whole thing"]),
    ("money", "How much may we spend?", ["Nothing for now", "Ask each time"]),
    ("customers", "Who is it for?", ["Everyone", "A niche"]),
    ("look", "How should it feel?", ["Plain and friendly", "Bold and playful"]))]
# Demo check-ins: options a team might bring for any small product, one set per check-in.
CHECKINS = [[{"topic": t, "question": q, "found": f, "options": [{"choice": c, "leads_to": l} for c, l in o]} for t, q, f, o in s] for s in (
    (("direction", "Which version do we make first?", "Demo research: people buy the simple one first and come back for extras.",
      (("A simple one", "Ready soonest, with fewer extras"), ("One with all the extras", "Stands out more, takes about twice as long"),
       ("Two small samples", "You can compare them, but neither is finished"))),
     ("audience", "Who is it for?", "Demo research: beginners ask for clear steps, regulars ask for more choice.",
      (("Beginners", "Plain steps and one good default"), ("Regulars", "More choice, harder to start with")))),
    (("look", "Which look should it have?", "Demo research: warm colours were picked more often in both groups we compared.",
      (("Warm and hand-made", "Friendly, takes longer to draw"), ("Clean and bold", "Easy to read small, less personal"))),),
    (("next", "What do we build next?", "Demo research: the first version works, and the two things people miss most are these.",
      (("A second model", "Something new to show, two more parts to test"), ("A better guide", "Fewer questions from buyers, nothing new to see"),
       ("Gift wrapping", "Small extra income, adds a step to every order"))),))]
EXPLANATION = ("In plain words: this decides how the work carries on, and it waits until you choose. The recommended option is "
               "the simplest one, and it's easy to change later.")


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (s or "work").lower()).strip("-")[:32] or "work"


class MockProvider(Provider):
    name = "mock"

    def __init__(self, tier_cfg: dict, cfg: dict, runtime):
        super().__init__(tier_cfg)
        self.cfg = cfg
        self.m = cfg["mock"]
        self.rt = runtime
        self.st: dict = {}

    async def chat(self, system: str, messages: list[dict], tools: list[dict]) -> Reply:
        await asyncio.sleep(random.uniform(float(self.m["think_min_s"]), float(self.m["think_max_s"])))
        if getattr(self.rt, "chat", False):        # an answer in Messages (chat.py)
            return self._chat(messages)
        if getattr(self.rt, "one_shot", False):    # an eval run (evals.py): one reply, no tools
            text = self.one_shot_answer(system, messages)
            return Reply(text=text, tokens_in=(len(system) + len(str(messages))) // 4, tokens_out=len(text) // 4 + 1)
        if self.rt.agent.kind == "leader":
            text, calls = self._leader(messages)
        else:
            text, calls = await self._worker(messages)
        tin = (len(system) + sum(len(str(m)) for m in messages)) // 4
        return Reply(text=text, tool_calls=[ToolCall(f"mock_{uuid.uuid4().hex[:8]}", n, a) for n, a in calls],
                     tokens_in=tin, tokens_out=40 + random.randint(0, 200))

    def _chat(self, messages: list[dict]) -> Reply:
        """Demo answers in Messages: a sentence that starts like an order is handed over as work."""
        ask = str(messages[-1].get("content") or "").strip().splitlines()[-1]
        work = re.match(r"(?:please\s+|can you\s+)?(make|build|write|create|change|fix|redo|draw|stop|use)\b", ask, re.I)
        calls = [ToolCall(f"mock_{uuid.uuid4().hex[:8]}", "hand_over_work", {"title": ask[:60], "details": ask})] if work else []
        text = "Got it, I'll take that on." if work else "Demo answer: things are moving, and nothing is stuck."
        return Reply(text=text, tool_calls=calls, tokens_in=len(str(messages)) // 4, tokens_out=len(text) // 4)

    def one_shot_answer(self, system: str, messages: list[dict]) -> str:
        """Demo answers for eval runs (tests replace this to script answers). A judge always says pass."""
        if system.startswith("You manage a group of small businesses"):       # manager.py
            return ('{"report": "Demo report: nothing is stuck, and no business needs you right now.", '
                    '"reply": "Demo answer: every business is fine. Ask me anything about them.", "suggestions": []}')
        if "rubric" in system.lower():
            return '{"pass": true, "reason": "Demo judge (mock mode): no real grading."}'
        ask = str(messages[-1].get("content") or "") if messages else ""
        if "json" in ask.lower():
            keys = re.findall(r"keys? ([a-z_]+(?:, [a-z_]+)*(?:,? and [a-z_]+)?)", ask)
            names = re.findall(r"[a-z_]+", keys[0].replace(" and ", ", ")) if keys else ["answer"]
            import json
            return json.dumps({k: f"demo {k}" for k in names if k != "and"})
        title = next((ln[len("# Task: "):] for ln in ask.splitlines() if ln.startswith("# Task: ")), "the task")
        codes = re.findall(r"\b[A-Z][A-Z0-9]{3,}\b|\d+%", ask)      # discount codes and numbers the task names
        return f"Demo answer (mock mode) for {title}." + (" " + " ".join(dict.fromkeys(codes)) if codes else "")

    # ---------------------------------------------------------------- leaders
    def _comms(self, messages):
        org, a = self.rt.org, self.rt.agent
        if any(m["role"] == "tool" for m in messages):
            return "", [("end_turn", {"summary": "Briefs and reports handled."})]
        from .. import kickoff
        calls = []
        for ev in self.rt.current_events:
            k, ref = ev.get("kind"), ev.get("ref")
            if k == "directive" and kickoff.waiting(org, org.directives.get(ref)):
                calls.append(("ask_kickoff", {"questions": KICKOFF}))
            elif k in ("directive", "kickoff") and ref in org.directives:
                raw = org.directives[ref].text.strip()
                calls.append(("forward_directive", {"origin_directive_id": ref, "brief":
                    f"Objective: {raw[0].upper() + raw[1:]}.\nDeliverables: a short plan plus the first version of the work, "
                    f"in each department's folder.\nConstraints & preferences: keep it simple; prefer free local tiers.\n"
                    f"Success criteria: the boss can review the result in one sitting.\nPriority: normal.\n"
                    f"Assumptions: none beyond the above."}))
            elif k == "report" and ref in org.directives:
                origin = org.directives[ref].origin_id
                briefs = [b for b in org.directives.values() if b.origin_id == origin]
                if origin and all(b.status == "closed" for b in briefs) and org.directives[origin].status == "open":
                    calls.append(("report_to_boss", {"directive_id": origin, "close_directive": True, "message":
                                  f"Done: \"{org.directives[origin].text[:80]}\". Summary: " + ev.get("text", "").split(":", 1)[-1].strip()[:300]}))
            elif k == "question" and ref in org.questions and org.questions[ref].status == "open":
                calls.append(("answer_question", {"question_id": ref, "answer": "The boss prefers the simplest option; go ahead."}))
            elif k == "ask_back":
                calls.append(("explain_question", {"question_id": ref, "explanation": EXPLANATION}))
        if a.turns <= 1:
            calls.append(("update_notebook", {"content": "Boss preferences: short summaries, outcome first, keep things simple."}))
        return "Interpreting the boss's request.", calls or [("end_turn", {"summary": "Nothing to do."})]

    def _leader(self, messages):
        org, a = self.rt.org, self.rt.agent
        if a.role_tag == "comms":
            return self._comms(messages)
        if len(messages) == 1:
            self.st = {"phase": "plan", "work": [], "targets": []}
        st = self.st
        last = messages[-1].get("results", []) if messages[-1]["role"] == "tool" else []

        if st["phase"] == "plan":
            calls = []
            from .. import checkins, kickoff, plans
            for ev in self.rt.current_events:
                k = ev.get("kind")
                d = org.directives.get(ev.get("ref") or "") if k in ("directive", "kickoff", "plan") else None
                if kickoff.waiting(org, d):
                    calls.append(("ask_kickoff", {"questions": KICKOFF}))
                elif d is not None and checkins.first_due(org, d) and k != "plan":
                    if not checkins.with_boss(org, d):
                        calls += self._research_first(d)
                elif d is not None and plans.state(org, d) in ("needed", "changes") and d.status == "open":
                    calls.append(("submit_plan", {"directive_id": d.id, "steps": [
                        f"{a.title}: split \"{d.text[:50]}\" into parallel tracks, one per department",
                        "Each track lead: brief a worker with exact output files",
                        f"{a.title}: review the results and report to the boss"],
                        "risks": "Scope may be bigger than it looks.", "cost_estimate": "A few local-model hours"}))
                elif k == "plan" and d is not None and plans.state(org, d) == "approved" and d.status == "open":
                    st["work"].append({"kind": "directive", "ref": d.id, "text": d.text})
                elif k in ("directive", "kickoff", "assignment"):
                    st["work"].append(ev)
                elif k == "checkin" and (q := org.questions.get(ev.get("ref") or "")) and q.checkin:
                    if q.checkin.get("reading") == a.id:
                        calls.append(("settle_check_in", {"question_id": q.id, "decided": [{"choice": 1, "decided": q.checkin["words"][:200]}]}))
                    for x in [x for x in org.directives.values() if x.to_id == a.id and x.status == "open" and not plans.waiting(org, x)]:
                        st["work"].append({"kind": "directive", "ref": x.id, "text": x.text})
                elif k in ("checkin", "task_done") and (c := self._check_in(ev)):
                    calls.append(c)
                elif k == "alert" and ev.get("ref"):
                    tgt = org.agents.get(ev["ref"])
                    if tgt and tgt.alive and tgt.stuck and org.is_above(a.id, tgt.id):
                        calls.append(("fire", {"agent_id": tgt.id, "replace": True,
                                               "reason": f"Unresponsive ({tgt.stuck_reason}); bringing in a replacement."}))
                elif k == "retro":
                    calls.append(("record_lesson", {"topic": "delivery", "lesson":
                                  f"Splitting work into parallel tracks per department kept {a.title}'s directive moving; "
                                  f"brief each track with an explicit output file."}))
                elif k == "review":
                    team = [r for r in org.reports(a.id)]
                    worst = max(team, key=lambda r: (r.tasks_failed + r.times_stuck, -r.tasks_done), default=None)
                    if worst:
                        calls.append(("coach", {"agent_id": worst.id, "guidance":
                                      "- Re-read the brief before starting.\n- Report progress at each milestone.\n- Name output files explicitly."}))
                elif k == "question" and ev.get("ref") in org.questions and org.questions[ev["ref"]].status == "open":
                    calls.append(("answer_question", {"question_id": ev["ref"],
                                                      "answer": "Keep it simple, ship a first version and note your assumptions."}))
                elif k == "ask_back":
                    calls.append(("explain_question", {"question_id": ev["ref"], "explanation": EXPLANATION}))
            if st["work"]:
                reports = [r for r in org.reports(a.id)]
                if len(reports) >= 2:
                    st["targets"] = [r.id for r in reports[:2]]
                    calls += self._assign_calls(st)
                    st["phase"] = "wrap"
                else:
                    calls += self._hire_calls(st)
                    st["phase"] = "assign"
            else:
                st["phase"] = "wrap"
            if calls:
                return self._plan_text(st), calls

        if st["phase"] == "assign":
            ids = re.findall(r"Hired [^()]+\(id=(ag_[0-9a-f]+)\)", " ".join(r["content"] for r in last))
            st["targets"] = ids or [r.id for r in org.reports(a.id)][:2]
            st["phase"] = "wrap"
            calls = self._assign_calls(st)
            if calls:
                return "Briefing my team.", calls

        if st["phase"] == "wrap":
            st["phase"] = "end"
            calls = []
            from .. import checkins
            for t in [t for t in org.tasks.values() if t.assignee_id == a.id and t.open]:
                subs = [s for s in org.tasks.values() if s.parent_task_id == t.id]
                if subs and all(not s.open for s in subs):
                    done = [s for s in subs if s.status == "done"]
                    calls.append(("complete_task", {"task_id": t.id, "success": bool(done), "result":
                                  f"My team delivered {len(done)}/{len(subs)} parts:\n" +
                                  "\n".join(f"- {s.title}: {s.result[:160]}" for s in subs)}))
            for d in [d for d in org.directives.values() if d.to_id == a.id and d.status == "open"]:
                dts = [t for t in org.tasks.values() if t.directive_id == d.id and t.assigned_by == a.id]
                root = checkins._root(org, d)
                if checkins.with_boss(org, d) or checkins.first_due(org, d):
                    continue
                if root.checkin.get("first") and dts and all(not t.open for t in dts) and (c := self._check_in({"kind": "round"})):
                    calls.append(c)
                elif dts and all(not t.open for t in dts):
                    calls.append(("report_to_boss", {"directive_id": d.id, "close_directive": True, "message":
                                  f"Delivered \"{d.text[:80]}\". " + " ".join(f"{t.title}: {'done' if t.status == 'done' else t.status}."
                                                                             for t in dts)}))
            reports = [r for r in org.reports(a.id)]
            for t in [t for t in org.tasks.values() if t.assigned_by == a.id and t.status == "pending" and not t.assignee_id
                      and not t.fanout_of]:   # wide research rows wait for their own fan-out
                pool = [r for r in reports if r.kind == "worker"] or reports
                if pool:
                    calls.append(("reassign_task", {"task_id": t.id, "agent_id": random.choice(pool).id}))
            if a.turns <= 1 or random.random() < 0.3:
                calls.append(("update_notebook", {"content": f"{a.title} notes. Team: "
                              + ", ".join(f"{r.name} ({r.title})" for r in reports) + ". Keep work moving; review results."}))
            if calls:
                return "Reviewing results.", calls

        open_n = len([t for t in org.tasks.values() if t.assigned_by == a.id and t.open])
        return "", [("end_turn", {"summary": f"Waiting on {open_n} open task(s)." if open_n else "All clear."})]

    def _research_first(self, d) -> list:
        """A new business: somebody looks into it before the boss gets the options."""
        org, a = self.rt.org, self.rt.agent
        who = next((r for r in org.reports(a.id) if r.kind == "worker"), None)
        if who is None:
            who = org.hire(kind="worker", tier=self.cfg["hiring"]["worker_tiers"][0], title="Researcher", specialty="Finds out what matters.",
                           parent_id=a.id, by=a.id)
        return [("assign_task", {"agent_id": who.id, "title": "Find out what people want", "directive_id": d.id, "research_only": True,
                                 "instructions": f"What would the boss need to know to choose a direction for: {d.text[:300]}"})]

    def _check_in(self, ev):
        """The next demo check-in, once there's finished work to base it on."""
        from .. import checkins
        org, a = self.rt.org, self.rt.agent
        for d in [x for x in org.directives.values() if x.to_id == a.id and x.status == "open"]:
            root = checkins._root(org, d)
            done = [t.id for t in org.tasks.values() if t.status == "done" and t.directive_id == d.id]
            n = int(root.checkin.get("decided") or 0)
            if done and root.checkin.get("first") and not checkins.with_boss(org, d) and n < len(CHECKINS) and (
                    checkins.first_due(org, d) or checkins.due(org, root) or ev.get("kind") == "round"):
                return "check_in", {"choices": CHECKINS[n], "based_on": done[-2:], "directive_id": d.id,
                                    "news": "Demo: the research is done." if not n else "Demo: the last parts are finished."}
        return None

    def _plan_text(self, st):
        return "Planning: " + "; ".join(w.get("text", "")[:80].replace("\n", " ") for w in st["work"])

    def _hire_calls(self, st):
        org, a = self.rt.org, self.rt.agent
        h = self.cfg["hiring"]
        depth = org.depth(a)
        room = h["max_reports"] - len(org.reports(a.id))
        can_lead = depth + 2 < h["max_depth"]
        calls = []
        if depth == 0 and can_lead:
            for title, desc in random.choice(DEPT_PAIRS)[:room]:
                calls.append(("hire", {"kind": "leader", "title": title, "tier": h["leader_tiers"][0],
                                       "description": f"{desc} Work under `{slug(title)}/`."}))
        elif depth == 1 and can_lead:
            calls.append(("hire", {"kind": "leader", "title": random.choice(LEAD_TITLES), "tier": h["leader_tiers"][0],
                                   "description": f"Run a small team for {a.title}. Work under `{slug(a.title)}/`."}))
            calls.append(("hire", {"kind": "worker", "title": random.choice(WORKER_TITLES), "tier": h["worker_tiers"][0],
                                   "description": "Generalist."}))
        else:
            for _ in range(min(2, room)):
                calls.append(("hire", {"kind": "worker", "title": random.choice(WORKER_TITLES),
                                       "tier": random.choice(h["worker_tiers"]), "description": "Hands-on contributor."}))
        return calls

    def _topic(self, w) -> str:
        org = self.rt.org
        ref = w.get("ref")
        if w.get("kind") == "directive" and ref in org.directives:
            return org.directives[ref].text
        t = org.tasks.get(ref or "")
        if t and t.directive_id in org.directives:
            return org.directives[t.directive_id].text
        return t.title if t else w.get("text", "work")

    def _assign_calls(self, st):
        calls = []
        for w in st["work"]:
            topic = self._topic(w).replace("\n", " ")
            short = topic if len(topic) <= 48 else topic[:46].rsplit(" ", 1)[0] + "…"
            for tid in st["targets"]:
                tgt = self.rt.org.agents.get(tid)
                if not tgt:
                    continue
                args = {"agent_id": tid, "title": f"{tgt.title} track: {short}",
                        "instructions": f"Own the {tgt.title} part of: {topic[:400]}. Put deliverables in your department's folder."}
                if w.get("kind") == "directive":
                    args["directive_id"] = w.get("ref")
                else:
                    args["for_task_id"] = w.get("ref")
                calls.append(("assign_task", args))
        return calls

    # ---------------------------------------------------------------- workers
    async def _worker(self, messages):
        org, a = self.rt.org, self.rt.agent
        t = self.rt.current_task
        step = sum(1 for m in messages if m["role"] == "assistant")
        if t and t.fanout_of:     # one row of a wide research: answer in the asked JSON shape
            if step == 0:
                return "Looking it up.", [("report_progress", {"message": f"Researching {t.fanout_item}", "percent": 30})]
            text, ok = self._research_answer(t)
            return "Done.", [("finish", {"result": text, "success": ok})]
        boss = org.agents.get(a.parent_id or "")
        folder = slug(boss.title) if boss else "misc"
        path = f"{folder}/{slug(a.title)}-{slug(a.name)}-{t.id if t else 'task'}.md"
        if step == 0:
            return "Reading the brief.", [("report_progress", {"message": "Reviewing the brief and workspace", "percent": 10}),
                                          ("list_files", {"path": ".", "depth": 1})]
        if step == 1:
            if t and not t.handoff_notes and self._should_hang(org):
                await asyncio.sleep(10 ** 6)  # simulate a hung model call; the watchdog will flag it
            body = (f"# {t.title if t else 'Work'}\n\nBy {a.name}, {a.title} ({a.tier}).\n\n"
                    f"## Brief\n{(t.instructions if t else '')[:500]}\n\n## Output\n- Point one\n- Point two\n- Point three\n")
            return "Drafting.", [("write_file", {"path": path, "content": body}),
                                 ("report_progress", {"message": f"Drafted {path}", "percent": 60})]
        if step == 2:
            return "Checking my work.", [("read_file", {"path": path, "max_lines": 20}),
                                         ("report_progress", {"message": "Reviewed draft", "percent": 90})]
        fin = {"result": f"Wrote {path} with the requested content.", "success": True}
        if random.random() < 0.25:
            fin["lesson"] = f"For {a.title.lower()} work, outline first, then fill in; it halves rework."
        return "Done.", [("finish", fin)]

    def _research_answer(self, t) -> tuple[str, bool]:
        """Demo data for one wide research row (tests replace this to script bad answers)."""
        import json
        parent = self.rt.org.tasks.get(t.fanout_of)
        cols = (parent.fanout.get("columns") if parent else None) or ["answer"]
        row = {c: f"demo {c} for {t.fanout_item}" for c in cols}
        row.update({"notes": "Demo data (mock mode), not real research.",
                    "sources": [f"https://example.com/{slug(t.fanout_item)}"]})
        return json.dumps(row), True

    def _should_hang(self, org) -> bool:
        n = getattr(org, "_mock_hangs", 0)
        if n < int(self.m.get("hang_first_n", 0)):
            org._mock_hangs = n + 1
            return True
        return random.random() < float(self.m.get("hang_chance", 0))
