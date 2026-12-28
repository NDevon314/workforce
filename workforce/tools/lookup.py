"""search_company: every agent can search the whole business (tasks, directives, questions and answers, the feed, the
Brain, the playbook, outputs, files, staff) before asking the boss or researching something again. See search.py."""
from __future__ import annotations

import asyncio

from .base import A, S, ToolError, make_registry

SEARCH_TOOLS, tool = make_registry()
TOP = 10


def _whole(org, query: str, kinds) -> str:
    """The whole record when the query is just its id. An ordinary search gives only a snippet."""
    from .. import brain
    if (not kinds or "brain" in kinds) and (card := next((c for c in brain.active(org) if c["id"] == query), None)):
        text = f"Brain fact {query}: {card['text']}"
    elif (not kinds or "task" in kinds) and (t := org.tasks.get(query)):
        text = (f"Task {t.id} [{t.status}], {org.name_of(t.assignee_id)}: {t.title}\n\nBRIEF\n{t.instructions}\n\n"
                f"RESULT\n{t.result or '(none yet)'}")
    elif (not kinds or "directive" in kinds) and (d := org.directives.get(query)):
        text = f"Directive {d.id} [{d.status}], from {org.name_of(d.from_id)}:\n{d.text}"
    elif (not kinds or "question" in kinds) and (q := org.questions.get(query)):
        text = f"Question {q.id} [{q.status}], from {org.name_of(q.from_id)}:\n{q.text}\n\nANSWER\n{q.answer or '(none yet)'}"
    else:
        return ""
    return brain.redact(text)


@tool("search_company",
      "Search everything in this business: tasks (briefs and results), directives, questions and the boss's answers, "
      "the feed, Brain facts, playbook lessons, outputs, workspace files (names and text), staff and table rows. Use it before "
      "asking the boss or a manager something, and before researching or writing something that may already exist. "
      "Returns the top 10 matches, best first. Every word must appear; short specific words work best. "
      "An id on its own (tk_, dr_, q_ or bf_) gives that whole record: a task's full brief and result, a question and its answer.",
      {"query": S("Words to look for, e.g. 'cover price' or 'brand voice'."),
       "kinds": A("Optional: only these kinds: task, directive, question, feed, brain, lesson, artifact, file, agent, row "
                  "(a table record).")},
      ["query"])
async def search_company(rt, args):
    from .. import search
    query = " ".join(str(args.get("query") or "").split())[:200]
    if not search.words_of(query):
        raise ToolError("Give some words to search for.")
    kinds = args.get("kinds") or None
    if isinstance(kinds, str):
        kinds = [k.strip() for k in kinds.split(",") if k.strip()]
    if kinds:
        bad = [k for k in kinds if k not in search.KINDS]
        if bad:
            raise ToolError(f"Unknown kind {', '.join(map(str, bad))}. Kinds: {', '.join(search.KINDS)}.")
    if whole := _whole(rt.org, query, kinds):
        return whole
    # Walk the files off the event loop (only when files are searched).
    files = await asyncio.to_thread(search.workspace_files, rt.org.root) if not kinds or "file" in kinds else {}
    hits = search.search(rt.org, query, kinds, TOP, files=files)
    return search.compact(hits, TOP)
