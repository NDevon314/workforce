"""Tools for leaders (any level): staffing, delegation, restructuring, reporting."""
from __future__ import annotations

import re

from .. import parked
from .approval import replaces
from .base import (IMAGE_NAME, REPLACES, A, B, I, S, ToolError, carry_pictures, id_list, make_registry, picture_warning,
                   WHY_CLAUDE, withdraw_replaced)

LEADER_TOOLS, tool = make_registry()
QUESTION_MAX_WORDS = 220   # a question to the boss longer than this is sent back to be shortened (the rules say ~120)
IMAGES = A("Workspace paths of images the reader must see (art to approve, before/after fixes). Shown as thumbnails. "
           "When they're options to choose from, name each one's file in its option: B) fox-2.png: bolder lines.")
PAIRS = {"type": "array", "items": {"type": "array", "items": {"type": "string"}},
         "description": "Before/after pairs shown side by side: [[before_path, after_path], ...]."}
APPROVAL = B("True when you ask the boss to approve art, image fixes or visual changes (images are then required).")


def _org_err(fn):
    async def wrapped(rt, args):
        from ..org import OrgError
        try:
            return await fn(rt, args)
        except OrgError as e:
            raise ToolError(str(e))
    wrapped.__name__ = fn.__name__
    return wrapped


@tool("hire",
      "Check team_status first. Reuse an existing direct report for the same job. Hire a direct report. kind='leader' creates a sub-leader (a new department or team lead, who builds their own team); "
      "kind='worker' creates a hands-on worker. Pick the tier that fits the work (see the tier table). "
      "They stay idle until you assign_task.",
      {"kind": S("'leader' or 'worker'", enum=["leader", "worker"]),
       "title": S("Job title, e.g. 'VP Marketing', 'Art Director', 'Backend Engineer', 'Copywriter'."),
       "description": S("Leaders: the department charter (mission, scope, workspace folder). Workers: what they specialize in."),
       "tier": S("Tier name from the tier table."),
       "assists": S("Id of your worker this hire is an assistant to. They sit under that worker; you still hand out the work."),
       "why_claude": WHY_CLAUDE},
      ["kind", "title", "description"])
@_org_err
async def hire(rt, args):
    def role(title):
        return re.sub(r"[\s_-]+", " ", title.casefold()).strip()
    for report in rt.org.reports(rt.agent.id):
        if report.role_tag != "temp" and report.kind == args["kind"] and role(report.title) == role(args["title"]):
            raise ToolError(f"{report.name} (id={report.id}) is already your {report.title}. "
                            "Use team_status and assign_task instead of hiring the same role again. If two really must work at "
                            "the same time, give the new one a title that says what they do differently.")
    mate = rt.org.live(args["assists"]) if args.get("assists") else None
    if mate and mate.kind != "worker":
        raise ToolError(f"{mate.name} is a leader. assists takes a worker's id; leave it out to hire a direct report.")
    a = rt.org.hire(kind=args["kind"], tier=args.get("tier"), title=args["title"], specialty=args["description"],
                    parent_id=mate.id if mate else rt.agent.id, by=rt.agent.id)
    then = ("They're idle until you assign_task." if a.parent_id == rt.agent.id else
            f"Their leader, {rt.org.name_of(a.parent_id)}, hands out their work.")
    return (f"Hired {a.name} (id={a.id}) as {a.title} [{a.kind}, tier {a.tier}, {a.provider}:{a.model}]"
            + (f", assistant to {mate.name}" if mate else "") + f". {then}")


@tool("assign_task",
      "Give a direct report a task. Be specific: goal, inputs, constraints, deliverables (file paths) and acceptance criteria. "
      "You'll get an event when they finish.",
      {"agent_id": S("Direct report's id."), "title": S("Short task title."), "instructions": S("Full brief."),
       "for_task_id": S("Your own assignment this serves (auto-filled if you have exactly one)."),
       "directive_id": S("The boss directive this serves (auto-filled if unambiguous)."),
       "done_checks": {"type": "array", "items": {"type": "object"},
                       "description": "Optional definition of done, checked when they finish; a failed check sends the task "
                                      "back to them. Each item is one of: {\"exists\": \"path\"}, "
                                      "{\"glob\": \"art/*.png\", \"min\": 18}, {\"image_min\": \"path or glob\", \"w\": 2400, \"h\": 3000}, "
                                      "{\"pdf_pages_min\": \"path\", \"n\": 30}, {\"text_contains\": \"path\", \"text\": \"...\"}."},
       "research_only": B("True for read-only research (search, read, report back) while the directive's plan waits "
                          "for the boss's Go. Nothing else goes out before Go."),
       "why_claude": WHY_CLAUDE},
      ["agent_id", "title", "instructions"])
@_org_err
async def assign_task(rt, args):
    t = rt.org.assign(by=rt.agent.id, assignee_id=args["agent_id"], title=args["title"], instructions=args["instructions"],
                      parent_task_id=args.get("for_task_id"), directive_id=args.get("directive_id"),
                      done_checks=args.get("done_checks"), research_only=bool(args.get("research_only")))
    who = rt.org.agents[t.assignee_id]
    checks = f" Done checks: {len(t.done_checks)}." if t.done_checks else ""
    return f"Assigned task {t.id} \"{t.title}\" to {who.name}. Status: {t.status}.{checks}"


@tool("research_many",
      "Wide research: ask ONE question across many items at once (e.g. price and turnaround for each of 12 competitor "
      "sites, or trademark conflicts for each of 20 names). Workforce runs one short web-research task per item in "
      "parallel on a cheap tier (your idle workers first, temporary research assistants otherwise), merges the "
      "answers into one table at research/<slug>.md and .csv, and sends you one event with the summary and the file "
      "path. Use it instead of assigning the items one by one. One running at a time; at most 30 items.",
      {"question": S("What to find out for each item, e.g. 'Price of the basic plan and delivery turnaround'."),
       "items": A("The items, one string each (names, URLs, products). At most 30."),
       "columns": A("The fields to fill per item, e.g. ['price', 'turnaround', 'source_url']. notes and sources are "
                    "always added. Default: ['answer']."),
       "assignee_tier": S("Worker tier for the per-item tasks. Default: junior when Claude has room, else local."),
       "max_parallel": I("How many items run at once (default 4, at most 8; local tiers at most 2, they share the GPU)."),
       "for_task_id": S("Your own assignment this serves (auto-filled if you have exactly one)."),
       "directive_id": S("The boss directive this serves (auto-filled if unambiguous).")},
      ["question", "items"])
@_org_err
async def research_many(rt, args):
    from .. import research
    t = research.start(rt.org, rt.agent.id, question=args["question"], items=args["items"],
                       columns=args.get("columns"), tier=args.get("assignee_tier") or None,
                       max_parallel=args.get("max_parallel"), for_task_id=args.get("for_task_id"),
                       directive_id=args.get("directive_id"))
    fo = t.fanout
    how = ("one after another (no one free to run them in parallel)" if fo["sequential"]
           else f"up to {fo['max_parallel']} at a time")
    return (f"Started wide research {t.id}: {len(fo['items'])} items on tier {fo['tier']} ({fo['why']}), {how}. "
            f"Columns: {', '.join(fo['columns'])}, notes, sources. You'll get one event when it's done, with the table "
            f"at {fo['path']}. Don't assign these items separately; cancel_task {t.id} stops it all.")


@tool("submit_plan",
      "For a directive that says 'Plan first': send the boss a short plan before any work goes out. They answer "
      "A) Go, B) Change it (with a note: revise and submit again) or C) Stop. Until Go, assign_task for it is refused "
      "(except research_only tasks).",
      {"directive_id": S("The directive this plan is for (auto-filled if only one needs a plan)."),
       "steps": {"type": "array", "items": {"type": "string"},
                 "description": "3-8 short lines, under 160 characters each: who does what, and what gets built, e.g. "
                                "'Designer: 3 cover mockups in art/covers/'."},
       "risks": S("Optional: the main risk or open question, one line."),
       "cost_estimate": S("Optional: rough cost, e.g. '~2h of local models, no Claude'.")},
      ["steps"])
@_org_err
async def submit_plan(rt, args):
    from .. import plans
    q = plans.submit(rt.org, rt.agent.id, args.get("directive_id") or "", steps=args.get("steps"),
                     risks=args.get("risks") or "", cost_estimate=args.get("cost_estimate") or "")
    return (f"Plan sent to the boss ({q.id}). Wait for their Go before assigning work; their answer arrives as an "
            "event. End your turn now.")


@tool("send_roadmap",
      "Send the business's roadmap (or business plan) to the boss for approval, the first time and whenever it changes in "
      "substance. Say it in plain words for someone on a phone. New building work for it waits for their Go; research_only "
      "tasks can go out meanwhile. A file with another name counts as a roadmap once you send it. Not for one task's plan.",
      {"path": S("The file, e.g. plan/roadmap.md."),
       "first": S("What gets built first, one line."),
       "next": S("What comes after that, one line."),
       "key_choices": S("The choices that matter: tools, platform, money. One or two lines."),
       "changes": S("Only for a change: why it changes and what it means for the boss (time, money, what gets built), one or two lines. "
                   "Name anything they lose. The card lists the exact changes below it by itself.")},
      ["path", "first", "next", "key_choices"])
@_org_err
async def send_roadmap(rt, args):
    from .. import roadmaps
    return roadmaps.submit(rt.org, rt.agent.id, args.get("path") or "", first=args.get("first") or "",
                           then=args.get("next") or "", choices=args.get("key_choices") or "",
                           changes=args.get("changes") or "")


@tool("ask_kickoff",
      "A new business's first request: ask the boss the few things that decide what gets built, before anything goes out. "
      "One call, 4-6 questions (3 if the request already answers the rest): what to finish first, size and scope, money "
      "it may spend, who it's for, look and tone, how often to ask them. Make each one about THIS business, in plain "
      "words for someone reading on a phone.",
      {"questions": {"type": "array", "items": {"type": "object", "properties": {
          "topic": {"type": "string", "enum": ["first_result", "size", "money", "customers", "look", "contact", "other"]},
          "question": {"type": "string", "description": "Under 15 words, e.g. 'What should we finish first?'"},
          "options": {"type": "array", "items": {"type": "string"}, "description":
                      "2-4 real choices, a few words each, the one you recommend FIRST. No letters or numbers."}},
          "required": ["topic", "question", "options"]}},
       "directive_id": S("The directive (auto-filled).")}, ["questions"])
@_org_err
async def ask_kickoff(rt, args):
    from .. import kickoff
    q = kickoff.ask(rt.org, rt.agent.id, args.get("questions"), args.get("directive_id") or "")
    return (f"The boss has your questions ({q.id}). Their answer arrives as an event; nothing goes out before that. "
            "End your turn now.")


@tool("check_in",
      "Bring the boss the choices that shape the product, as real options from research, so they can steer: direction, "
      "audience, look and feel, scope, what to build next. One call for all related choices. Do the research first. Decide "
      "technical details and small things yourself: they don't belong here. Work that doesn't depend on the answer carries on.",
      {"choices": {"type": "array", "description": "1-4 choices.", "items": {"type": "object", "properties": {
          "topic": {"type": "string", "enum": ["direction", "audience", "look", "scope", "next", "money", "other"]},
          "question": {"type": "string", "description": "Under 15 plain words, e.g. 'Which kind of planter do we make first?'"},
          "found": {"type": "string", "description": "What the research found that matters for this choice: facts and numbers, one or two "
                                                     "sentences."},
          "options": {"type": "array", "description": "2-4 options that really differ (never yes/no) in what the boss left open; each is still fully what they asked for. The one you recommend FIRST. "
                                                      "No letters or numbers.", "items": {"type": "object", "properties": {
              "choice": {"type": "string", "description": "A few words."},
              "leads_to": {"type": "string", "description": "What the boss gets, and what it costs or gives up. One line."},
              "sketch": S("Draw the thing itself as a simple scene, big, main part in main/accent; all options same view and scale. 100x60 "
                          "grid, integers, max 24 shapes split by |, back to front: rect x y w h | circle x y r | poly x y x y x y (3-8 "
                          "points) | line x y x2 y2 | arrow x y x2 y2 | text x y label (centered, max 3 short). Any but text may end "
                          "main|soft|accent|warn|ground|sky (line, arrow: dash too)."),
              "image": {"type": "string", "description": "Optional: workspace path of a picture of this option."}},
              "required": ["choice", "leads_to"]}}},
          "required": ["topic", "question", "found", "options"]}},
       "based_on": A("Where the facts come from: ids of finished tasks, or workspace files."),
       "news": S("One or two plain sentences: what's done, or what this is about."),
       "meanwhile": S("What carries on while they decide. One short line."),
       "images": A("Other pictures to show with it (workspace paths)."),
       "stands": {"type": "array", "items": {"type": "integer"}, "description": "Only when you bring other options after a mixed answer: "
                  "the numbers of their earlier picks that still count."},
       "directive_id": S("The directive (auto-filled).")}, ["choices", "based_on", "news"])
@_org_err
async def check_in(rt, args):
    from .. import checkins
    q = checkins.ask(rt.org, rt.agent.id, args.get("choices"), news=args.get("news") or "", based_on=args.get("based_on"),
                     meanwhile=args.get("meanwhile") or "", directive_id=args.get("directive_id") or "", images=args.get("images"),
                     stands=args.get("stands"))
    d = rt.org.directives.get(q.checkin["directive"])
    result = (f"The boss has your options ({q.id}). Their answer arrives as an event. " + (
        "Nothing but research goes out before that: end your turn." if d is not None and checkins.first_due(rt.org, d) else
        "Hold what depends on it and carry on with the rest now."))
    return " ".join([result, *q.checkin.get("sketch_notes", [])])


@tool("settle_check_in",
      "The boss answered a check-in in their own words, and those words decide something: write down what. It goes to everyone, and "
      "the boss sees how you understood it. If they said no or wait, use hold=true. If they want other options, check_in again instead. "
      "Call it again if the boss says you misunderstood.",
      {"question_id": S("The check-in."),
       "decided": {"type": "array", "items": {"type": "object", "properties": {
           "choice": {"type": "integer", "description": "The number of the question it settles, or 0 for anything else they said."},
           "decided": {"type": "string", "description": "What they decided, in one plain line, close to their own words."}},
           "required": ["choice", "decided"]}},
       "hold": B("True when they said no, stop or wait: nothing starts, and they'll come back to it."),
       "replaces": A("Ids (bf_…) of Brain facts this decision makes untrue: earlier decisions or suggested facts, never "
                     "pinned ones or the boss's own words. They're removed at once.")}, ["question_id"])
@_org_err
async def settle_check_in(rt, args):
    from .. import checkins
    said = checkins.settle(rt.org, rt.agent.id, args.get("question_id") or "", args.get("decided"), hold=args.get("hold") is True,
                           replaces=id_list(args.get("replaces")))
    if not said:
        return "Noted: nothing starts on it until the boss comes back to it. When they do, settle_check_in or check_in again. End your turn."
    return ("Written down, and the boss can see it:\n" + said + "\nChange or cancel work that goes against it, then go on: what your "
            "briefing says is next can go out now.")


@tool("reassign_task", "Move a task you assigned (open or failed) to another direct report. Work-so-far notes go with it.",
      {"task_id": S("Task id."), "agent_id": S("New assignee (direct report).")}, ["task_id", "agent_id"])
@_org_err
async def reassign_task(rt, args):
    t = rt.org.reassign(args["task_id"], args["agent_id"], by=rt.agent.id)
    return f"Task {t.id} now assigned to {rt.org.agents[t.assignee_id].name}."


@tool("cancel_task", "Cancel a task you assigned (and its subtasks).",
      {"task_id": S("Task id."), "reason": S("Why.")}, ["task_id", "reason"])
@_org_err
async def cancel_task(rt, args):
    rt.org.cancel_task(args["task_id"], by=rt.agent.id, reason=args["reason"])
    return f"Cancelled {args['task_id']}."


@tool("restart_agent",
      "Restart someone with a fresh context: their current run stops and they get the same task again, with handoff "
      "notes (task, progress, last actions, questions) instead of the long conversation. For an agent whose context is "
      "nearly full or who is going in circles. Not a firing: same person, same tier. Never for outages or GPU waits.",
      {"agent_id": S("Who."), "reason": S("Why (shown in the feed).")}, ["agent_id", "reason"])
@_org_err
async def restart_agent(rt, args):
    return rt.org.restart_agent(args["agent_id"], by=rt.agent.id, reason=args["reason"])


@tool("complete_task",
      "Report one of YOUR OWN assignments as finished to whoever assigned it. Only do this once your team's work "
      "is reviewed and meets the brief. Summarize deliverables (file paths) and open issues.",
      {"task_id": S("Your assignment's id."), "result": S("Summary of results."), "success": B("false if it failed. Default true."),
       "waiting_for": S("Only if it must wait (not done, not failed): task or question ids, or what must happen.")},
      ["task_id", "result"])
@_org_err
async def complete_task(rt, args):
    # Done checks (and recovery) first: open subtasks are only cancelled once the task has really closed. When a check
    # sends it back, the team's work carries on.
    result = parked.mark(args["result"], args.get("waiting_for"))
    t = rt.org.complete(args["task_id"], by=rt.agent.id, result=result, ok=bool(args.get("success", True)))
    if t.waiting_for:
        return f"Parked {t.id}: it stays yours and comes back when {t.waiting_for} arrives."
    warn = ""
    if t.status in ("done", "failed"):
        open_subs = [s for s in rt.org.tasks.values() if s.parent_task_id == t.id and s.open]
        if open_subs:
            warn = f" Warning: {len(open_subs)} subtasks were still open and have been cancelled."
            for s in open_subs:
                rt.org.cancel_task(s.id, by="system", reason="Parent task completed")
    if t.open and args.get("success", True):   # a done check failed: it's still yours
        return f"Not done: {args['task_id']}'s done checks failed. Fix these, then complete it again.\n" + "\n".join(
            f"- {r['label']}: {r['detail']}" for r in t.check_results if not r["ok"])
    return f"Reported {args['task_id']} as {t.status}.{warn}"


@tool("fire",
      "Fire someone in your organization (anyone below you). With replace=true a new hire takes over their "
      "open work, notes and team, optionally on a different tier (e.g. upgrade a struggling local model to senior). "
      "With replace=false (default) their work returns to you unassigned and their team reports to their boss.",
      {"agent_id": S("Who."), "reason": S("Why (recorded and shown to the replacement)."),
       "replace": B("Hire a replacement. Default false."), "new_tier": S("Tier for the replacement. Default: same tier."),
       "override_reason": S("Only when firing is refused because their failures were infrastructure (Ollama/ComfyUI "
                            "down, the rate limit): the real problem with their own work. Logged to the boss's feed."),
       "why_claude": WHY_CLAUDE},
      ["agent_id", "reason"])
@_org_err
async def fire(rt, args):
    from ..pip import fire_note
    target = rt.org.agents.get(args["agent_id"])
    note = fire_note(rt.org, target) if target and target.alive else ""   # not on an improvement plan: remind them
    fired, repl = rt.org.fire(args["agent_id"], by=rt.agent.id, reason=args["reason"],
                              replace=replaces(args), new_tier=args.get("new_tier"),
                              override_reason=str(args.get("override_reason") or ""))
    if repl:
        return f"Fired {fired.name}. {repl.name} (id={repl.id}, tier {repl.tier}) replaces them and has their work.{note}"
    return f"Fired {fired.name}. Their open tasks are unassigned; their reports moved up. Check team_status.{note}"


@tool("insert_layer",
      "Restructure: create a new leader directly under you and move some of your direct reports under them. "
      "Use when you have too many reports or a group of teams needs its own head (e.g. a 'VP Product' over design and engineering).",
      {"over": {"type": "array", "items": {"type": "string"}, "description": "Ids of your direct reports to move under the new leader."},
       "title": S("New leader's title."), "charter": S("Their mission and scope."), "tier": S("Leader tier. Default: first leader tier.")},
      ["over", "title", "charter"])
@_org_err
async def insert_layer(rt, args):
    a = rt.org.insert_layer(args["over"], title=args["title"], specialty=args["charter"], tier=args.get("tier"), by=rt.agent.id)
    return f"Created {a.name} (id={a.id}) as {a.title}, now leading {len(args['over'])} of your former direct reports."


@tool("move", "Restructure: move someone (and their whole team) under a different leader in your organization.",
      {"agent_id": S("Who to move."), "new_manager_id": S("Their new leader (in your organization, or you), or a worker of yours: they become that worker's assistant.")},
      ["agent_id", "new_manager_id"])
@_org_err
async def move(rt, args):
    rt.org.move(args["agent_id"], args["new_manager_id"], by=rt.agent.id)
    return "Moved."


@tool("promote", "Promote one of your idle workers to a leader so they can build their own team. They stop doing hands-on "
      "work; giving a worker an assistant needs no promotion.",
      {"agent_id": S("Worker id (must be idle)."), "title": S("New title."), "tier": S("Leader tier. Default: first leader tier.")},
      ["agent_id", "title"])
@_org_err
async def promote(rt, args):
    a = rt.org.promote(args["agent_id"], by=rt.agent.id, title=args["title"], tier=args.get("tier"))
    return f"{a.name} is now {a.title} (leader, tier {a.tier})."


@tool("send_message", "Send a message to someone in your organization (guidance, feedback, unblocking help; the "
      "Chief of Staff may write to any leader). "
      "Workers see it at their next step; leaders at their next turn.",
      {"agent_id": S("Recipient."), "text": S("Message.")}, ["agent_id", "text"])
@_org_err
async def send_message(rt, args):
    rt.org.message(rt.agent.id, args["agent_id"], args["text"])
    return "Sent."


def _ordinary_card(q):
    return not (q.approval or q.fixed or q.gated_tool or q.images or q.pairs or q.plan_for or q.kickoff_for or q.checkin or q.roadmap_for)


def _earlier_answer(org, current, asker):
    """A private pointer for the asker. Never resolve, withdraw or approve a question here."""
    def topic(q):
        if (q.approval or q.gated_tool or q.plan_for or q.kickoff_for or q.checkin or q.roadmap_for or q.fixed
                or q.to_id != "human" or q.images or q.pairs):
            return set()
        text = q.text.casefold()
        if re.search(r"\d|\b(never|no|not|without|except|approve|permission|authorize|pay|send|delete)\b|n['\u2019]t", text):
            return set()
        skip = set("what which do should use choose prefer we i for the a an our you your would please like to is on in".split())
        return set(re.findall(r"\w+", text)) - skip

    terms = topic(current)
    if len(terms) < 3:
        return ""
    matches = [q for q in org.questions.values() if q.status == "answered" and q.answered_by == "human"
               and q.from_id == asker and q.answer and q.ts <= current.ts and topic(q) == terms]
    if not matches:
        return ""
    old = max(matches, key=lambda q: q.closed_ts or q.ts)
    return (f"\nRelated earlier decision (context only, not approval). The new question stays open. "
            f"Earlier question: {old.text[:350]} Answer: {old.answer[:500]}")


def _check_boss_question(rt, text, replaces=None, *, separate=False):
    """Decline repeated decisions before creating a card. Never answer, edit or close one for the boss."""
    from ..decisions import parse

    key = " ".join(text.casefold().split())
    pending = []
    for q in reversed(rt.org.questions.values()):
        if q.to_id != "human" or not _ordinary_card(q):
            continue
        if " ".join(q.text.casefold().split()) == key:
            if q.status == "answered" and q.answered_by == "human":
                raise ToolError(f"The boss already answered {q.id}: {q.answer[:500]}\n"
                                "Check the full decision before proceeding. This grants no new approval. "
                                "If circumstances changed, ask about the change explicitly.")
            if q.status == "open":
                raise ToolError(f"That question is already open ({q.id}). Keep working on independent tasks.")
        if q.status == "open" and q.from_id == rt.agent.id and not q.thread and not q.about:
            pending.append(q.id)
    if (len(pending) >= 2 and not (isinstance(separate, str) and separate.strip())
            and not set(id_list(replaces)).intersection(pending) and not parse(text)["multi"]):
        raise ToolError(f"You already have open cards ({', '.join(pending)}). Group related decisions as numbered "
                        "items on one card with replaces for the ids it fully covers. For cheap reversible choices "
                        "state your assumption in the report and continue. Never assume permission. For an independent urgent "
                        "decision, give a separate_reason.")


@tool("ask_boss", "Ask your own boss a question. Their answer arrives as an event in a later turn; keep working meanwhile.",
      {"question": S("Group related decisions as numbered items. Each must make sense to someone who hasn't seen the work: what is being decided, why it "
                     "matters, what each option A/B/C leads to, and which you recommend and why. No internal labels."),
       "replaces": REPLACES, "images": IMAGES, "pairs": PAIRS,
       "approval_of_images": APPROVAL,
       "separate_reason": S("Why this independent decision cannot wait for the other open questions."),
       "guardrail_exception": S("Only to ask the human boss for an exception to an output guardrail: the exact words "
                                "that were blocked or flagged (e.g. 'Paw Patrol', when the business licensed it). "
                                "The question then goes to the boss with A) Allow / B) Keep blocked; put your reason in "
                                "question.")}, ["question"])
@_org_err
async def ask_boss(rt, args):
    if str(args.get("guardrail_exception") or "").strip():
        from .. import guardrails
        q = guardrails.ask_exception(rt.org, rt.agent.id, args["guardrail_exception"], args.get("question", ""))
        return (f"Asked the boss for an exception ({q.id}). If they allow it, the words go on this business's "
                "allow-list; you'll get their answer as an event.")
    images, pairs, approval, visual = carry_pictures(rt, args, args["question"])
    comms = rt.org.comms_agent()
    if not approval:
        from .. import checkins
        checkins.check_card(rt.org, rt.agent.id, args["question"], reason=args.get("separate_reason"))
    if not rt.agent.parent_id and (not comms or comms.id == rt.agent.id) and not (approval or images or pairs or visual):
        _check_boss_question(rt, args["question"], args.get("replaces"), separate=args.get("separate_reason"))
    q = rt.org.ask(rt.agent.id, args["question"], blocking=False, images=images, pairs=pairs, approval=approval)
    return (f"Asked ({q.id})." + withdraw_replaced(rt, args.get("replaces"), f"replaced by {q.id}")
            + picture_warning(visual, q.images) + _earlier_answer(rt.org, q, rt.agent.id))


@tool("withdraw_question",
      "Take back your own open question(s) when they're no longer needed: already settled, overtaken by events, or "
      "replaced by a newer question. The card leaves the boss's panel and the reason is shown.",
      {"question_ids": {"type": "array", "items": {"type": "string"}, "description": "Your open question ids."},
       "reason": S("Short reason, e.g. 'ComfyUI is back up' or 'replaced by q_123'.")}, ["question_ids", "reason"])
@_org_err
async def withdraw_question(rt, args):
    ids = id_list(args.get("question_ids") or args.get("question_id"))
    if not ids:
        raise ToolError("Give the ids of your open questions to withdraw.")
    out = [rt.org.withdraw_question(qid, by=rt.agent.id, reason=args.get("reason", "")).id for qid in ids]
    return f"Withdrew {', '.join(out)}."


@tool("answer_question", "Answer a question someone asked you.",
      {"question_id": S("Question id."), "answer": S("Your answer/decision.")}, ["question_id", "answer"])
@_org_err
async def answer_question(rt, args):
    rt.org.answer(args["question_id"], by=rt.agent.id, answer=args["answer"])
    return "Answered."


@tool("pass_question_to_boss",
      "Hand a question someone asked YOU on to the boss, word for word, when only the boss can decide it and it already "
      "makes sense to someone who hasn't seen the work (if not, use report_to_boss with about_question). The boss gets it "
      "as a card (a form, when it has numbered decisions) and the answer goes straight back to the asker. Any length: "
      "don't rewrite, shorten or split it.",
      {"question_id": S("Id of the question waiting for you.")}, ["question_id"])
@_org_err
async def pass_question_to_boss(rt, args):
    old = rt.org.questions.get(args["question_id"])
    if old and old.to_id == rt.agent.id and old.status == "open" and _ordinary_card(old):
        _check_boss_question(rt, old.text, separate="forwarded question")
    q = rt.org.pass_to_boss(args["question_id"], by=rt.agent.id)
    return f"The boss has {q.id} now. The answer goes straight to {rt.org.name_of(q.from_id)}; nothing more for you to do." + _earlier_answer(rt.org, q, rt.agent.id)


@tool("explain_question",
      "The boss asked what an open question means (\"Explain this\"): answer them. Your explanation shows on the question's "
      "card and the question stays open for their answer. Don't ask it again and don't withdraw it. Also your one short "
      "reply after they've answered your question.",
      {"question_id": S("The question the boss asked about."),
       "explanation": S("Plain words, about 120 at most, for someone who hasn't seen the work: answer what they asked, then "
                        "what is being decided, why it matters, what each option leads to and what you recommend.")},
      ["question_id", "explanation"])
@_org_err
async def explain_question(rt, args):
    q = rt.org.explain_question(str(args["question_id"]).strip(), by=rt.agent.id, text=args["explanation"])
    if q.status == "answered":
        return "The boss has your reply. Carry on with the work."
    return f"Explained. {q.id} is still open; the boss answers it when they're ready."


@tool("report_to_boss",
      "Report to the human owner. Use for directives the boss gave YOU directly: progress, final results "
      "(close_directive=true), or a question that needs their decision (needs_reply=true). First line = the news or the "
      "decision needed. A question must make sense to someone who hasn't seen the work: why it matters, what each option "
      "A/B/C leads to, which you recommend and why; ~120 words, no internal labels or ids.",
      {"message": S("The report, written for a busy owner: outcome first, then where to find deliverables."),
       "directive_id": S("Directive this is about."), "close_directive": B("True when the directive is fully delivered."),
       "needs_reply": B("True if you need a decision from the boss."),
       "separate_reason": S("Why this independent decision cannot wait for the other open questions."),
       "replaces": A("With needs_reply: ids of your own earlier open questions this one replaces; they're withdrawn. "
                     "If you attach no images, theirs (and approval_of_images) carry over."),
       "about_question": A("With needs_reply: ids of the questions asked to YOU that this one is about. Give them here, "
                           "never in the message."),
       "images": IMAGES, "pairs": PAIRS, "approval_of_images": APPROVAL},
      ["message"])
@_org_err
async def report_to_boss(rt, args):
    words = len(str(args.get("message", "")).split())
    if args.get("needs_reply") and words > QUESTION_MAX_WORDS:
        raise ToolError(f"That question is {words} words; the boss reads these on a phone. Rewrite it in about 120 words "
                        f"that still make sense to someone who hasn't seen the work: the decision and why it matters, then "
                        f"options A/B/C with what each leads to and your recommendation. If it's a list, ask only about the "
                        f"few that truly matter and offer to go with your defaults for the rest. Put the full list or the "
                        f"details in a workspace file (write it, or ask your team to) and give its path.")
    if not args.get("needs_reply"):
        from ..decisions import parse
        said = str(args.get("message", ""))
        asks = parse(said)
        # "A) Open it (recommended)" or "Open the shop?": a decision. Lettered news ("A. Cover art") is just a list.
        if (asks["multi"] or len(asks["options"]) >= 2) and ("?" in said or re.search(r"\brecommended\b", said, re.I)):
            raise ToolError("This report asks for a decision, but a report can't be answered. Send the decision as its own "
                            "question (needs_reply=true), and the news as a report without the options. If nothing needs "
                            "deciding, send it again without A)/B) labels.")
    before = {q.id for q in rt.org.open_questions_from(rt.agent.id)}
    images, pairs, approval, visual = (carry_pictures(rt, args, args["message"]) if args.get("needs_reply") else
                                       (args.get("images"), args.get("pairs"), bool(args.get("approval_of_images")),
                                        bool(IMAGE_NAME.search(args["message"]))))
    about = id_list(args.get("about_question")) or [      # a question that replaces others is still about the same thing
        x for old in (rt.org.questions.get(i) for i in id_list(args.get("replaces")))
        if old and old.from_id == rt.agent.id for x in old.about]
    if args.get("needs_reply") and not approval:
        from .. import checkins
        checkins.check_card(rt.org, rt.agent.id, args["message"], args.get("directive_id") or "", args.get("separate_reason"))
    reader = rt.org.report_line(rt.agent.id, args.get("directive_id"), question=bool(args.get("needs_reply")))
    if not reader and args.get("needs_reply") and not (images or pairs or approval or visual):
        _check_boss_question(rt, args["message"], args.get("replaces"), separate=args.get("separate_reason"))
    reader = reader.name if reader else "the boss"
    shown = rt.org.report_to_boss(rt.agent.id, args["message"], directive_id=args.get("directive_id"), about=about,
                                  close=bool(args.get("close_directive")), needs_reply=bool(args.get("needs_reply")),
                                  images=images, pairs=pairs, approval=approval)
    warn = picture_warning(visual, shown)
    new = [q.id for q in rt.org.open_questions_from(rt.agent.id) if q.id not in before]
    if not new:
        return f"Reported to {reader}." + warn
    replaced = [x for x in id_list(args.get("replaces")) if x not in new]
    return f"Asked {reader} ({new[0]})." + withdraw_replaced(rt, replaced, f"replaced by {new[0]}") + warn + _earlier_answer(rt.org, rt.org.questions[new[0]], rt.agent.id)


@tool("create_routine",
      "Set up a recurring task: on the schedule, someone in your organization gets a fresh task with this brief, from "
      "you, and you get the report. Use it for anything that should happen regularly (a daily summary, a weekly "
      "check) instead of remembering to assign it. A run is skipped while the previous one is still open.",
      {"title": S("Short task title, e.g. 'Daily sales summary'."), "brief": S("The full brief each run gets."),
       "agent_id": S("Who does it: anyone in your organization."),
       "schedule": S("Local 24-hour time: 'daily 09:00', 'weekdays 08:30', 'weekly mon 10:00', 'every 4 hours' or "
                     "'every 30 minutes' (at least 15)."),
       "directive_id": S("Optional: the directive this is for, when you have several open.")},
      ["title", "brief", "agent_id", "schedule"])
@_org_err
async def create_routine(rt, args):
    from .. import routines
    r = routines.create(rt.org, by=rt.agent.id, title=args["title"], brief=args["brief"], assignee_id=args["agent_id"],
                        schedule=args["schedule"], directive_id=str(args.get("directive_id") or ""))
    return f"Routine {r.id} set up: \"{r.title}\" for {rt.org.name_of(r.assignee_id)}, {r.schedule}.\n" + routines.describe(rt.org, r)


@tool("list_routines", "The recurring tasks in your organization: who does each, the schedule, and the next run.")
async def list_routines(rt, args):
    from .. import routines
    org, me = rt.org, rt.agent.id
    mine = [r for r in org.routines.values() if r.created_by == me or org.is_above(me, r.assignee_id)]
    if not mine:
        return "No routines yet. Use create_routine for anything that should happen on a schedule."
    return "\n".join(routines.describe(org, r) + ("" if r.enabled else " [OFF]") for r in mine)


@tool("cancel_routine", "Stop a recurring task for good (tasks it already gave out are not cancelled).",
      {"routine_id": S("Routine id (rt_...)."), "reason": S("Why.")}, ["routine_id"])
@_org_err
async def cancel_routine(rt, args):
    from .. import routines
    r = routines.cancel(rt.org, args["routine_id"], by=rt.agent.id, reason=str(args.get("reason") or ""))
    return f"Cancelled routine {r.id} \"{r.title}\"."


@tool("update_goal",
      "Report progress on a business goal (the ids are in your briefing): a new current number, status 'met' when it's "
      "done, and a short note on what moved it. A number that reaches the target marks the goal met by itself. You "
      "can't add, delete or drop goals: the boss decides those.",
      {"goal_id": S("Goal id (gl_...)."), "current": {"type": "number", "description": "New progress value, e.g. 3 (of 10 sales)."},
       "status": S("'met' when done, or 'open' to reopen.", enum=["open", "met"]),
       "note": S("One line: what changed, e.g. 'First listing went live: shop/listing-1.md'.")},
      ["goal_id", "note"])
@_org_err
async def update_goal(rt, args):
    from .. import goals
    g = goals.progress(rt.org, str(args["goal_id"]).strip(), by=rt.agent.id, current=args.get("current"),
                       status=args.get("status") or None, note=args.get("note", ""))
    return f"Goal {g['id']} \"{g['text']}\": {goals.progress_text(g)}, {g['status']}."


@tool("propose_goal",
      "Suggest a measurable business goal the boss hasn't set, e.g. '10 sales in January'. The boss gets a question "
      "with A) Add / B) Don't, and you hear back. Only for a clearly missing goal that the company should steer by.",
      {"text": S("The goal in a short line, e.g. 'First Etsy listing live'."),
       "metric": S("Optional target: a number with a unit ('10 sales', '$500 revenue') or a yes/no result ('order page live')."),
       "due": S("Optional due date, YYYY-MM-DD."), "why": S("Optional: one line on why it matters now.")},
      ["text"])
@_org_err
async def propose_goal(rt, args):
    from .. import goals
    q = goals.propose(rt.org, rt.agent.id, args["text"], metric=args.get("metric") or "", due=args.get("due") or "",
                      why=args.get("why") or "")
    return f"Asked the boss ({q.id}). You'll hear whether it was added."


@tool("propose_eval_case",
      "Suggest a saved test case for an eval set: the boss re-runs eval sets to check a tier or lesson change. The "
      "boss gets A) Add / B) Don't.",
      {"set_name": S("Eval set name (a new name starts a new set)."), "title": S("Task title."),
       "instructions": S("The task brief."),
       "grader": S("How to check the answer: 'contains: a, b', 'not_contains: x', 'max_words: 60', "
                   "'json_keys: title, tags', 'regex: ...' or 'judge: <rubric>'.")},
      ["set_name", "title", "instructions", "grader"])
@_org_err
async def propose_eval_case(rt, args):
    import asyncio

    from .. import evals
    g = evals.clean_grader(args.get("grader") or "")
    if g["type"] == "regex":
        await asyncio.to_thread(evals.probe_regex, g["pattern"])
    q = evals.propose(rt.org, rt.agent.id, args.get("set_name") or "", args.get("title") or "",
                      args.get("instructions") or "", g)
    return f"Asked the boss ({q.id}). You'll hear whether it was added."


@tool("team_status", "Live view of your whole organization below you: who's doing what, who's stuck, task states.")
async def team_status(rt, args):
    return rt.org.render_subtree(rt.agent.id)


@tool("update_notebook",
      "Replace your notebook: your memory between turns (strategy, departments and why they exist, commitments, lessons). "
      "Keep it under 6,000 characters (about 900 words). A replacement would inherit it.",
      {"content": S("Full new notebook content.")}, ["content"])
async def update_notebook(rt, args):
    cap = int(rt.cfg["limits"].get("notebook_max_chars") or 8000)
    size = len(args["content"])
    if size > cap * 1.5:          # a little over is saved: writing it all again costs more than the extra words
        raise ToolError(f"That notebook is {len(args['content']):,} characters; the limit is {cap:,}. Summarise the older "
                        f"parts (keep commitments, decisions and open threads) and save it again.")
    rt.agent.notebook = args["content"]
    rt.org.emit_agent(rt.agent)
    return "Notebook saved." + (f" It's {size:,} characters, over the {cap:,} limit: leave it now, and shorten it the next time "
                                "you change it." if size > cap else "")


@tool("end_turn", "End this turn. You'll be woken when something new happens (reports, questions, alerts, directives).",
      {"summary": S("One or two lines: what you did this turn and what you're waiting on.")}, ["summary"])
async def end_turn(rt, args):
    rt.end_turn(args["summary"])
    return "Turn ended."
