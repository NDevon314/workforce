"""Email tools: reply to mail from the watched inbox. Nothing is ever sent without the boss's approval (inbox.py)."""
from __future__ import annotations

from .base import S, ToolError, make_registry

EMAIL_TOOLS, tool = make_registry()


@tool("draft_email_reply",
      "Draft a reply to an email from the watched inbox. The draft goes to the boss as a question (Send / Edit / "
      "Don't send); it is only sent if they choose Send. Use it only for email tasks (they give the email_id).",
      {"email_id": S("The email_id from your email task, e.g. em_1a2b3c4d5e."),
       "body": S("The full reply text, plain text, signed as the business."),
       "subject": S("Optional. Default: Re: <their subject>."),
       "to": S("Optional. Default: the sender (or their Reply-To address).")},
      ["email_id", "body"])
async def draft_email_reply(rt, args):
    from .. import inbox
    try:
        q = inbox.draft_reply(rt.org, rt.agent, args.get("email_id", ""), args.get("body", ""),
                              subject=args.get("subject", ""), to=args.get("to", ""))
    except inbox.InboxError as e:
        raise ToolError(str(e))
    return (f"Draft sent to the boss for approval as question {q.id}. Nothing is sent until they choose Send; you'll "
            "get a note with the outcome. Don't wait for it: finish your email task now, saying a reply is awaiting "
            "approval.")
