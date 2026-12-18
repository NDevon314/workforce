"""Worker-side communication tools."""
from __future__ import annotations

from .base import B, I, S, ToolError, make_registry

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
      {"question": S("A specific question, with the options you see.")}, ["question"])
async def ask_manager(rt, args):
    return await rt.ask_and_wait(args["question"])


@tool("finish", "Finish your current task and report the result to your manager. This ends the task.",
      {"result": S("What you produced (file paths), key decisions, and anything left open."),
       "success": B("false if you could not complete the task. Default true."),
       "lesson": S("Optional: one reusable lesson for the company playbook (a pitfall, a better approach).")}, ["result"])
async def finish(rt, args):
    if args.get("lesson"):
        rt.org.record_lesson(rt.agent.id, rt.agent.title, args["lesson"])
    rt.finish_task(args["result"], bool(args.get("success", True)))
    return "Task reported."
