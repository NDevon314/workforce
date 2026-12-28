"""search_company: every agent can search the whole business (tasks, directives, questions and answers, the feed, the
Brain, the playbook, outputs, files, staff) before asking the boss or researching something again. See search.py."""
from __future__ import annotations

import asyncio

from .base import A, S, ToolError, make_registry

SEARCH_TOOLS, tool = make_registry()
TOP = 10


@tool("search_company",
      "Search everything in this business: tasks (briefs and results), directives, questions and the boss's answers, "
      "the feed, Brain facts, playbook lessons, outputs, workspace files (names and text), staff and table rows. Use it before "
      "asking the boss or a manager something, and before researching or writing something that may already exist. "
      "Returns the top 10 matches, best first. Every word must appear; short specific words work best.",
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
    # A shortened prompt fact points here. Ordinary search returns only a snippet.
    if query.startswith("bf_") and (not kinds or "brain" in kinds):
        from .. import brain
        for card in brain.active(rt.org):
            if card["id"] == query:
                return f"Brain fact {query}: {brain.redact(card['text'])}"
    # Walk the files off the event loop (only when files are searched).
    files = await asyncio.to_thread(search.workspace_files, rt.org.root) if not kinds or "file" in kinds else {}
    hits = search.search(rt.org, query, kinds, TOP, files=files)
    return search.compact(hits, TOP)
