"""Worker-side communication tools."""
from __future__ import annotations

from .. import parked
from .base import REPLACES, B, I, S, ToolError, id_list, make_registry, withdraw_replaced
from .improve import ALL_BUSINESSES, said_yes

WORKER_COMMS, tool = make_registry()


@tool("report_progress", "Tell management (and the dashboard) what you're doing now. Call at each milestone.",
      {"message": S("One line: what you just did or are doing next."), "percent": I("Rough completion 0-100.")}, ["message"])
async def report_progress(rt, args):
    pct = args.get("percent")
    rt.agent.progress = max(0, min(100, int(pct))) if pct is not None else rt.agent.progress
    rt.note_activity(args["message"])
    return "Noted."


@tool("ask_manager",
      "Ask your manager a question and wait for the answer (up to ~15 min). Only for decisions you truly can't make yourself.",
      {"question": S("A specific question, with the options you see."), "replaces": REPLACES}, ["question"])
async def ask_manager(rt, args):
    note = withdraw_replaced(rt, args.get("replaces"), "replaced by a newer question")
    return await rt.ask_and_wait(args["question"]) + note


@tool("withdraw_question", "Take back your own open question(s) when they're no longer needed.",
      {"question_ids": {"type": "array", "items": {"type": "string"}, "description": "Your open question ids."},
       "reason": S("Short reason.")}, ["question_ids", "reason"])
async def withdraw_question(rt, args):
    from ..org import OrgError
    ids = id_list(args.get("question_ids") or args.get("question_id"))
    if not ids:
        raise ToolError("Give the ids of your open questions to withdraw.")
    try:
        return "Withdrew " + ", ".join(rt.org.withdraw_question(q, by=rt.agent.id, reason=args.get("reason", "")).id
                                       for q in ids) + "."
    except OrgError as e:
        raise ToolError(str(e))


@tool("finish", "Finish your current task and report the result to your manager. This ends the task.",
      {"result": S("What you produced (file paths), key decisions, and anything left open."),
       "success": B("false if you could not complete the task. Default true."),
       "waiting_for": S("Only if the work must wait (for the boss, another task, or you were told to pause): the task or "
                        "question ids, or what must happen. The task is parked, not done or failed, and comes back."),
       "lesson": S("Optional: one reusable lesson for the company playbook (a pitfall, a better approach)."),
       "lesson_for_all_businesses": B(ALL_BUSINESSES)}, ["result"])
async def finish(rt, args):
    running = [j.id for j in getattr(rt, "jobs", {}).values() if j.running()]
    if running and not rt.jobs_warned:
        rt.jobs_warned = True
        raise ToolError(f"Still running: {', '.join(running)}. Finishing ends it, and its unfinished work is lost. Wait with "
                        "command_status, or call finish again to end it.")
    if args.get("lesson") and args["lesson"] != getattr(rt, "last_lesson", None):     # a finish can come twice (runtime._unseen)
        rt.last_lesson = args["lesson"]
        rt.org.record_lesson(rt.agent.id, rt.agent.title, args["lesson"])
        if said_yes(args.get("lesson_for_all_businesses")):
            rt.org.suggest_shared_lesson(rt.agent.id, "how we work", args["lesson"])
    rt.finish_task(parked.mark(args["result"], args.get("waiting_for")), bool(args.get("success", True)))
    return "Task reported."
