from __future__ import annotations

from . import reach
from .base import Tool, ToolError
from .comms import WORKER_COMMS
from .improve import COACH_TOOLS, COMMS_TOOLS, LESSON_TOOLS
from .leadership import LEADER_TOOLS
from .lookup import SEARCH_TOOLS
from .tables import TABLE_TOOLS
from .mail import EMAIL_TOOLS
from .media import COMFY_TOOLS, OLLAMA_TOOLS
from .web import WEB_TOOLS
from .workspace import READ_TOOLS, SHELL_TOOLS, WRITE_TOOLS


def tools_for(kind: str, cfg: dict, role_tag: str = "") -> list[Tool]:
    if role_tag == "comms":
        keep = {"report_to_boss", "answer_question", "pass_question_to_boss", "explain_question", "update_notebook",
                "end_turn", "send_message", "withdraw_question",
                "ask_kickoff",                     # a new business's first questions to the boss
                "restart_agent", "cancel_task",    # the Chief of Staff watches context and runaways
                "complete_task",                   # and closes tasks given to it (email from the watched inbox)
                "update_goal", "propose_goal"}     # and records goal progress from the reports it summarizes
        reads = [t for t in TABLE_TOOLS if t.name in ("table_list", "table_query")]   # it reads records, doesn't keep them
        return [*COMMS_TOOLS, *[t for t in LEADER_TOOLS if t.name in keep], *LESSON_TOOLS, *READ_TOOLS, *SEARCH_TOOLS,
                *EMAIL_TOOLS, *reads]
    lessons_only = [t for t in LESSON_TOOLS if t.name == "record_lesson"]
    if kind == "worker":
        tools = [*READ_TOOLS, *WRITE_TOOLS]
        if cfg["tools"].get("allow_shell"):
            tools += SHELL_TOOLS
        if cfg["ollama"].get("enabled"):
            tools += OLLAMA_TOOLS
        if cfg["comfyui"].get("enabled"):
            tools += COMFY_TOOLS
        if cfg.get("web", {}).get("enabled", True):
            tools += WEB_TOOLS
        if reach.on(cfg):
            tools += reach.REACH_TOOLS
        # Workers read and write records but don't make tables (table_create is for leaders).
        return tools + WORKER_COMMS + lessons_only + SEARCH_TOOLS + EMAIL_TOOLS + \
            [t for t in TABLE_TOOLS if t.name != "table_create"]
    # Leaders plan the art, so they can see which image models and LoRAs are installed (read-only).
    image_info = [t for t in COMFY_TOOLS if t.name in ("list_image_models", "list_workflows")] if cfg["comfyui"].get("enabled") else []
    leader = [t for t in LEADER_TOOLS if t.name != "pass_question_to_boss"      # the Chief of Staff's
              and (t.name != "research_many" or cfg.get("web", {}).get("enabled", True))]   # needs web
    return [*leader, *COACH_TOOLS, *LESSON_TOOLS, *READ_TOOLS, *SEARCH_TOOLS, *image_info, *EMAIL_TOOLS, *TABLE_TOOLS]


__all__ = ["tools_for", "Tool", "ToolError"]
