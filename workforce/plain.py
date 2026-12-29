"""What the boss reads about the staff, in plain words: what someone is doing now (doing) and why someone is stuck
(stuck). No ids, tiers or tool names. The exact calls stay in each staff member's log, and leaders get the exact alert
(org.flag_stuck), because they act on it with tools."""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import Agent, Directive
    from .org import Org

_ID = re.compile(r"\b(?:dr|tk|q|ag)_[0-9a-z]+\b")


def request_title(org: "Org", d: "Directive | None") -> str:
    """The boss's own request behind a directive or brief, as a short quoted title."""
    if d is None:
        return "one of your requests"
    d = org.directives.get(d.origin_id or "") or d
    line = next((x.strip() for x in d.text.splitlines() if x.strip()), "")
    line = _ID.sub("", re.sub(r"^(?:objective|goal|task)\s*:\s*", "", line.lstrip("# "), flags=re.I))
    line = " ".join(line.split())
    short = line if len(line) <= 80 else line[:80].rsplit(" ", 1)[0] + "…"
    return f"your request \"{short}\"" if short else "one of your requests"


def stuck(org: "Org", a: "Agent") -> str:
    """Who, what is held up, why, and whether the boss has to do anything."""
    why, t = a.stuck_reason, org.tasks.get(a.current_task_id or "")
    on = f" on \"{t.title}\"" if t else ""
    if a.stuck_infra:
        return f"{a.title} is waiting{on}: held up by {a.stuck_infra}. You don't need to do anything. It carries on by itself."
    if why.startswith("Stalled"):
        m = re.search(r"\bdr_[0-9a-z]+", why)
        cause = (f"nothing is moving on {request_title(org, org.directives.get(m.group()) if m else None)}. "
                 "They tried several times without finishing it or handing out the next step.")
    elif why.startswith("Repeating"):
        cause = f"they keep repeating the same step{on} without getting further."
    elif why.startswith("No activity"):
        s = re.search(r"(\d+)s", why)
        cause = f"nothing has come from them{f' for {max(1, round(int(s.group(1)) / 60))} min' if s else ''}{on}."
    elif why.startswith("Provider error"):
        cause = f"the AI model they work with returned an error{on}."
    elif why.startswith("Hit the"):
        cause = f"they used up all the steps they're allowed{on} without finishing."
    elif "not installed" in why or "not found" in why:
        cause = f"a program they need isn't installed{on}. The Settings page shows which."
    else:
        cause = f"something went wrong while they were working{on}."
    comms = org.comms_agent()
    if a.parent_id and a.parent_id in org.agents:
        do = f"{org.agents[a.parent_id].title} has been told and can sort it out. You don't need to do anything yet."
    elif comms and comms.id != a.id and why.startswith(("Stalled", "Repeating")):
        do = f"{comms.title} has been told and can sort it out. You don't need to do anything yet."
    else:
        do = "To get them going, send them a message saying what to do next."
    return f"{a.title} looks stuck: {cause} {do}"


# What each tool is doing, as the boss would say it. {x} is the file, person, task or text it's about, when there is one.
_FILES = {"read_file": "Reading", "read": "Reading", "write_file": "Writing", "write": "Writing", "edit_file": "Editing",
          "edit": "Editing", "multiedit": "Editing", "notebookedit": "Editing", "view_image": "Looking at"}
_LINES = {
    "list_files": "Looking through the files", "glob": "Looking for files", "ls": "Looking through the files",
    "search_files": "Searching the files", "grep": "Searching the files", "search_company": "Looking up earlier work",
    "company_overview": "Checking how the whole business is doing", "team_status": "Checking on the team",
    "run_command": "Running a command on this computer", "command_status": "Checking on a command",
    "bash": "Running a command on this computer", "exec": "Running a command on this computer",
    "shell": "Running a command on this computer", "powershell": "Running a command on this computer",
    "fetch_url": "Reading a web page", "webfetch": "Reading a web page",
    "youtube_video": "Reading about a video", "youtube_transcript": "Reading what a video says", "read_feed": "Reading a news feed",
    "todowrite": "Planning the next steps", "task": "Getting help with part of the work",
    "agent": "Getting help with part of the work", "skill": "Looking up how to do this",
    "toolsearch": "Looking up how to do this",
    "report_to_boss": "Writing to you", "submit_plan": "Sending you a plan", "send_roadmap": "Sending you the roadmap",
    "ask_kickoff": "Preparing the first questions for you", "check_in": "Preparing options for you to choose from",
    "settle_check_in": "Writing down what you decided", "ask_boss": "Asking their boss a question",
    "ask_manager": "Asking their manager a question", "answer_question": "Answering a question from the team",
    "pass_question_to_boss": "Passing a question on to you", "explain_question": "Explaining a question to you",
    "withdraw_question": "Taking back a question", "forward_directive": "Passing your request on to the team",
    "update_notebook": "Writing down notes", "end_turn": "Finishing up", "finish": "Finishing up",
    "report_progress": "Noting progress", "record_lesson": "Writing down a lesson for next time",
    "add_brain_fact": "Saving a fact for the whole team", "ask_local_model": "Asking a model on this computer for help",
    "recommend_brains": "Choosing who suits the work", "list_local_models": "Checking which models are installed",
    "list_image_models": "Checking which picture models are installed",
    "list_workflows": "Checking how pictures can be made", "generate_image": "Making a picture", "run_workflow": "Running a ComfyUI job",
    "draft_email_reply": "Drafting an email for you to check", "update_goal": "Updating a goal",
    "propose_goal": "Suggesting a goal", "propose_eval_case": "Suggesting a test",
    "table_list": "Looking through the records", "table_query": "Looking up records",
    "table_add_row": "Adding a record", "table_update_row": "Updating a record", "table_create": "Setting up a new table",
    "list_routines": "Checking the regular jobs", "cancel_routine": "Stopping a regular job",
}
_ABOUT = {      # these read better with the person, task or words in them
    "assign_task": ("title", "Giving out work: {x}", "Giving out work"),
    "create_routine": ("title", "Setting up a regular job: {x}", "Setting up a regular job"),
    "hire": ("title", "Hiring: {x}", "Hiring someone"),
    "insert_layer": ("title", "Adding a manager: {x}", "Adding a manager"),
    "change_model": ("model", "Changing staff models to {x}", "Changing staff models"),
    "give_to_maker": ("what", "Passing on a small change: {x}", "Passing on a small change"),
    "send_message": ("agent_id", "Writing to the {x}", "Writing to someone on the team"),
    "coach": ("agent_id", "Giving the {x} advice", "Giving someone advice"),
    "fire": ("agent_id", "Letting the {x} go", "Letting someone go"),
    "move": ("agent_id", "Moving the {x} to another team", "Moving someone to another team"),
    "promote": ("agent_id", "Promoting the {x}", "Promoting someone"),
    "set_tier": ("agent_id", "Changing which AI model the {x} uses", "Changing which AI model someone uses"),
    "restart_agent": ("agent_id", "Giving the {x} a fresh start", "Giving someone a fresh start"),
    "reassign_task": ("task_id", "Giving a task to someone else: {x}", "Giving a task to someone else"),
    "cancel_task": ("task_id", "Cancelling a task: {x}", "Cancelling a task"),
    "complete_task": ("task_id", "Wrapping up a task: {x}", "Wrapping up a task"),
    "web_search": ("query", "Searching the web: {x}", "Searching the web"),
    "websearch": ("query", "Searching the web: {x}", "Searching the web"),
    "youtube_search": ("query", "Searching YouTube: {x}", "Searching YouTube"),
    "research_many": ("question", "Starting research: {x}", "Starting research"),
}
_READING = {"directive": "your request", "kickoff": "your answers", "boss_note": "your note", "answer": "an answer",
            "brief": "a brief", "report": "a report", "question": "a question", "ask_back": "a question",
            "alert": "a problem on the team", "task_failed": "a task that failed", "task_blocked": "a task that's held up",
            "task_done": "finished work", "outcome": "finished work", "assignment": "new work", "plan": "a plan",
            "message": "a message", "nudge": "what to do next", "checkin": "what you should decide next", "retro": "how the work went",
            "review": "how the team is doing"}


def _clip(text, n: int = 70) -> str:
    text = " ".join(_ID.sub("", str(text or "")).split())
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + "…"


def file_name(path) -> str:
    """docs/tech/engine-options.md -> "engine options"; code and settings files keep their name."""
    names = [p for p in re.split(r"[\\/]", re.sub(r"^(?:add|update|delete) ", "", str(path or "").strip()).split(", ")[0]) if p]
    if not names:
        return "a file"
    base, dot, ext = names[-1].rpartition(".")
    if dot and base and ext.lower() in ("md", "txt", "doc", "docx", "pdf", "csv", "xlsx", "png", "jpg", "jpeg", "webp", "gif"):
        return "\"" + (" ".join(re.split(r"[-_\s]+", base)).strip() or names[-1]) + "\""
    return names[-1]


def doing(org: "Org", name: str, args: dict | None) -> str:
    """The line on a staff card for one call."""
    args = args if isinstance(args, dict) else {}
    key = re.split(r"__|\.", str(name))[-1].strip().lower()        # mcp__server__tool, server.tool
    if key in _FILES:
        return f"{_FILES[key]} {file_name(args.get('path') or args.get('file_path') or args.get('notebook_path'))}"
    if key in _ABOUT:
        field, line, plain_line = _ABOUT[key]
        x = args.get(field)
        if field == "agent_id":
            x = getattr(org.agents.get(str(x)), "title", "")
        elif field == "task_id":
            x = getattr(org.tasks.get(str(x)), "title", "")
        x = _clip(x)
        return line.format(x=x) if x else plain_line
    if key in ("bash", "powershell", "shell", "run_command") and args.get("description"):
        return _clip(args["description"], 120)
    return _LINES.get(key) or f"Working with {_clip(key.replace('_', ' ')) or 'a tool'}"


def reading(kinds) -> str:
    """What a leader who just woke up is looking at."""
    what = list(dict.fromkeys(_READING.get(k, "the latest news") for k in kinds))
    return "Reading " + (", ".join(what[:-1]) + " and " + what[-1] if len(what) > 1 else what[0] if what else "the latest news")
