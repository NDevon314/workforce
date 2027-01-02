from __future__ import annotations

import time
from pathlib import Path
from typing import TYPE_CHECKING

from . import found_tools, parked, public_ready, running, ultra

if TYPE_CHECKING:
    from .models import Agent
    from .org import Org


def _today() -> str:
    return time.strftime("%A, %Y-%m-%d")


def _clip(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[:n] + f" …[+{len(s) - n} chars]"


def _capacity_line(org: "Org") -> str:
    from .recommend import tier_status
    ready = [t for t in org.cfg["tiers"] if tier_status(org, t)["ready"]]
    return f"Brain mode: {org.brain_mode}. Tiers ready right now: {', '.join(ready) or 'none'}."


def _guidance_block(a: "Agent") -> str:
    return f"\n## Coaching notes from your manager (follow these)\n{a.guidance}\n" if a.guidance else ""


def _brain_block(org: "Org", ids: bool = False) -> str:
    from .brain import prompt_block
    return prompt_block(org, ids=ids)


def _fitting_facts(org: "Org", text: str, title: str = "", ids: bool = False) -> str:
    """The boss's facts about this work that the system prompt has no room for."""
    from .brain import fitting_block
    return fitting_block(org, text, title, ids=ids)


def _goals_block(org: "Org", a: "Agent") -> str:
    from .goals import prompt_block
    return prompt_block(org, a) if getattr(org, "goals", None) else ""


def _tables_line(org: "Org") -> str:
    from .tables import prompt_line
    return prompt_line(org)


def computer_block(org: "Org") -> str:
    """What the boss's businesses know about the computer they share (shared_playbook.COMPUTER)."""
    facts = org.shared.facts() if org.shared else []
    return "## This computer (from all the boss's businesses)\n" + "\n".join(f"- {e['text']}" for e in facts) if facts else ""


def place_line(org: "Org") -> str:
    """The same on every turn, like system_line."""
    root = Path(org.root).resolve()
    drive = f", on drive {root.drive}" if root.drive.endswith(":") else ""
    return (f"The company's folder is {root}{drive}. Everything you make or download stays inside it, big files, tests and "
            "temporary files too: outside it nothing is backed up and the boss can't find it. What can be thrown away goes in "
            ".cache/<your task's id>: that folder is deleted a few days after the task ended, so a finished file, or one that "
            "someone still needs, never stays there. Delete big in-between files yourself once the work is checked. "
            "If the boss chose a drive for files and this folder is on it, they mean in this folder. "
            "Programs all businesses share, such as ComfyUI, and their models stay where they are. Name a file to the boss by its "
            "path from the company's folder (docs/plan.md), never by its name alone: Workforce makes that a link.")


def _lessons_block(org: "Org", query: str, trigger_text: str = "", title: str = "", who: "Agent | None" = None) -> str:
    """They change with every event and task, so they go in the message, never in a system prompt that is sent again and
    again: Claude reads what it has seen before at a twentieth of the price, up to the first word that differs."""
    ls, computer = org.relevant_lessons(query, trigger_text=trigger_text, title=title, who=who), computer_block(org)
    computer = f"\n{computer}\n" if computer else ""
    if tried := org.found_tools.block(trigger_text, own=found_tools.own(org)) if org.found_tools else "":
        computer += f"\n{tried}\n"
    if not ls:
        return computer
    return computer + "\n## Company playbook: lessons relevant to you\n" + "\n".join(f"- [{l['topic']}] {l['text']}" for l in ls) + "\n"


# Codex's sandbox. Here rather than in the tier's use_for, which an older config.yaml may have in its own words.
CODEX_LIMITS = (" For workspace edits, local tests, and ComfyUI jobs and local models through Workforce's own tools: its commands can't go "
                "online or see which programs are open. Route downloads, installs, scripts that need the graphics card themselves, "
                "writes outside the workspace and steps that need a program to be closed first to another capable engineer.")
SANDBOXED = ("Your commands run in a sandbox: they can't go online or reach programs on this computer, such as ComfyUI "
             "(127.0.0.1:8188) and Ollama, even while those run. No answer from them says nothing about whether they're on, so "
             "never report them as closed or ask for a restart. Nor can they see which programs are open. If the task needs one, do what you can without it and finish "
             "with FAILED: and what an engineer without a sandbox still has to do.")


def sandboxed_note(org: "Org") -> str:
    """What a GPT engineer's own commands can't do, and what Workforce does for it instead (gpt_tools.py)."""
    cfg, can = org.cfg, []
    if cfg["comfyui"].get("enabled"):
        can.append("generate_image for a picture, run_workflow for any other ComfyUI workflow you write (other models, video, "
                   "enlarging, sound), list_image_models for what's installed")
    if cfg["ollama"].get("enabled"):
        can.append("ask_local_model for a local model")
    if cfg.get("web", {}).get("enabled", True):
        can.append("fetch_url for a web page")
    if not can:
        return SANDBOXED
    return ("Your own commands run in a sandbox: they can't go online or reach programs on this computer, such as ComfyUI "
            "(127.0.0.1:8188) and Ollama, even while those run. No answer from them says nothing about whether they're on, so never "
            "report them as closed or ask for a restart. Nor can they see which programs are open.\n"
            "Workforce does that part for you, through the tools of its server \"workforce\": " + "; ".join(can) + ". They wait for "
            "your turn on the graphics card by themselves, so one call can take long: let it finish, never send it twice. They read "
            "and write files in the workspace." + (" A script here that talks to ComfyUI itself won't work for you: take the workflow "
            "it sends, save it as a file and use run_workflow." if cfg["comfyui"].get("enabled") else "") + "\n"
            "Only for what neither can do (a program's own window, a script that needs the graphics card itself, a download, an "
            "install), do what you can without it and finish with FAILED: and what an engineer without a sandbox still has to do.")


def tier_table(org: "Org", names: list[str]) -> str:
    from .config import GPT, PAID
    rows = []
    for n in names:
        t = org.cfg["tiers"][n]
        brain = t.get("real_provider", t["provider"])
        cost = "PAID" if brain in PAID else "PAID, on the ChatGPT plan" if brain in GPT else "free/local"
        rows.append(f"- `{n}` ({cost}): {t.get('label', n)}, {brain}:{t.get('model', '')}. {t.get('use_for', '')}"
                    + (CODEX_LIMITS if brain == "codex_agent" else "")
                    + (" Can look at pictures, only ones saved inside the business's folder." if brain == "claude_code" else
                       "" if brain in ("codex_agent", "cli_agent") else " Can't look at pictures."))
    return "\n".join(rows)


# How anything that reaches the human is written. The boss reads these on a phone between other things.
TO_THE_BOSS = """## Writing to the boss (report_to_boss, questions)
The boss has NOT seen the work and reads this on a phone. Write for someone hearing about it for the first time.
- First line: the decision you need or the news, in plain words. No "Update:", no greeting, no recap.
- Collect related decisions before interrupting the boss. Send one card with numbered items (1. Paper? then
  A) and B) on separate lines, 2. Ink? with its own options). Never split a batch into a series of notifications.
  Skip settled items. For a technical or small choice, state your assumption in the brief or report and keep working
  without asking. Never assume approval, permission to spend, publish or make an irreversible change.
- Each item asks one thing and stands alone: what is being decided, why it matters or what is held up, what each option
  leads to (cost, effort, what customers see), and which you recommend and why. For example:
  Should our posters be matte or glossy? The printer can't start until we choose.
  A) Matte (recommended): no glare in a frame, $1 more each
  B) Glossy: brighter colours, but shows fingerprints
- No internal labels: stream numbers, page codes, task, agent or question ids, seeds, QC percentages, "1/8" parts,
  unexplained jargon. Say what the thing is.
- Decide technical trouble and small details yourself with a sensible default, and report them. The boss decides what
  shapes the product (direction, audience, look and feel, scope, what to build next), and anything about money, legal,
  public or irreversible steps. Never make a product choice for them, and never call one small to avoid asking. Never send a long list of defaults to approve: ask one question offering to go
  with the recommended defaults, name only the few that truly matter, and put the full list in a file.
- About 120 words at most. A file path is for extra detail, never a replacement for the explanation.
- No "Where to look" lists, no "Key points", no repeating file lists you already sent.
- If you don't need anything from the boss, send a report, not a question (needs_reply=false).
- A recommendation that needs the boss's yes is a question, also when they only asked you to check or look into it: send
  the finding as a card with your pick first and "leave it as it is" as an option. Never report "we'd use X" and leave
  them to work out that they should answer. If the finding is that nothing should change, a report is enough.
- When research behind a choice is done (a tool, a market, a design, a direction), the boss gets the findings and the
  reasons, also when nothing changes: what you compared, what you picked and what you rejected with the main reason for
  each, and what you couldn't check. Keep it short, in the card when there is one, else in a report. The full comparison,
  with sources, goes in a file. Ask for the reasons in the brief, or they won't be in what comes back.
- When the boss asks what a question means, answer with explain_question. It stays open: don't ask it again.
- When work waits until the boss does something only they can do (try the product, sign in, buy something), they need to
  see that, also when their last answer was "not until I've done it". If you got your request from another leader, tell
  that leader. Otherwise, if no open card asks for it, put it on one now: what to do and how (the file to open), what
  waits for it, and "Answer Done when you have". Add it to an open card on the same subject (with replaces); it gets its
  own card, with a separate_reason, only when work is held up now and no open card is about it. Leave it open until it's
  done, and never send a second one.
- Pictures: never ask the boss to approve art, image fixes or visual changes without attaching the images
  (images=[paths], approval_of_images=true; before/after as pairs=[[before, after]]). Describe each change against
  its picture, e.g. "excavator.png: remove the extra arms; track.png: outline only". When a report from your team
  lists attached images, pass them on."""


def _events_text(events: list[dict] | None) -> str:
    """A leader's new events as plain text, for matching lesson trigger words."""
    return "\n".join(str(e.get("text", "")) for e in (events or []))[-20000:]


def _checkin_rule(org: "Org") -> str:
    from .checkins import every, on
    if not on(org):
        return ""
    return f"""- The boss steers. At every choice that shapes the product (direction, audience, look and feel, scope, what to build
  next), have it researched, then bring the options with check_in before much work is built on one of them:
  - 2-4 options that really differ, what the research found, what each one gives and costs, your pick first. For shape, layout or size differences,
    use an existing image or sketch each option at the same scale. Skip sketches for price, shop or country.
  - Every option is fully the thing the boss asked for: what they named (kind of product, examples, must-haves) is in all of
    them. Say once, in news, what all of them keep. Options differ in what they left open. A twist may add to what they asked for,
    never replace its core. Put this in the brief of whoever drafts them, and check it before you send the card.
  - Put related choices on one card. Look ahead: start the research for the next choice while the current work runs, so
    nobody waits. After about {every(org)} finished pieces of work a check-in is due, and new building work waits until it's sent.
  - While they decide, carry on with what doesn't depend on it.
  - When they answer in their own words, work out what they decided and write it down (settle_check_in). "No", "wait" or
    "something else" isn't a go-ahead.
  - What they decided is settled: pass it to everyone it affects, change work that goes against it, never ask it again.
  - A team lead below you brings their options to you (ask_boss), and you put them on the card. Don't pick for the boss.
"""


ASK_FOR_HELP = """  - Help for a particular worker: hire with assists when the boss asked for it or said yes to it; otherwise ask them
  first. Don't promote that worker for it."""
SMALL_TEAM = "  - Smallest team that does the job well. Don't hire people you won't assign work to."
ULTRA_HELP = """  - Help for a particular worker: hire with assists, without asking the boss first. Don't promote that worker for
  it."""
ULTRA_TEAM = """  - ULTRA MODE: the boss accepts a much higher bill for faster, better work, so speed and quality matter more than
  saving tokens. Split work into every piece that can truly run on its own and hand them all out now. Hire the people
  for it, assistants for busy workers included, without asking the boss first. Have a second person check anything the
  boss will see, or others build on, against the brief before you call it done. For an open choice, have two people
  work out different approaches and compare them. Use research_many for research (max_parallel up to 16). Still: never
  two people in the same files, no work without a purpose, no repeats, and approvals, plans, roadmaps and check-ins
  with the boss as usual."""


def leader_system(org: "Org", a: "Agent") -> str:
    h = org.cfg["hiring"]
    help_rule, team_rule = (ULTRA_HELP, ULTRA_TEAM) if ultra.active(org) else (ASK_FOR_HELP, SMALL_TEAM)
    depth = org.depth(a)
    boss = org.agents.get(a.parent_id) if a.parent_id else None
    if boss:
        position = (f"You report to {boss.name} ({boss.title}). Your charter: {a.specialty or '(none given; ask your boss)'}\n"
                    f"Your boss assigns you work as tasks. When an assignment is done and reviewed, call complete_task.")
    else:
        position = ("You report directly to the human owner (\"the boss\"). The boss sends you directives: projects, "
                    "processes, ideas, standing goals. You turn them into an organization that delivers, and you report results "
                    "back with report_to_boss (close_directive=true when a directive is delivered). "
                    f"Your mandate: {a.specialty or 'run the company.'}")
    can_lead = depth + 1 < h["max_depth"]
    tools_note = f"- {system_line()}\n"
    if org.cfg["ollama"].get("enabled"):
        tools_note += "- Workers can call free local Ollama models (ask_local_model) for bulk drafting.\n"
    if org.cfg["comfyui"].get("enabled"):
        tools_note += ("- Workers can generate images with ComfyUI (generate_image). Before planning art that depends on a "
                       "particular LoRA or model, check it's installed (list_image_models). Never download a LoRA or "
                       "model yourself, and don't have workers do it: if one is needed, ask your boss once, naming the "
                       "exact file, where it comes from and its size. Suggest only one you will actually use; if you're "
                       "not sure it's needed, try without it first.\n")
    if org.cfg["ollama"].get("enabled") and org.cfg["comfyui"].get("enabled"):
        tools_note += ("- Ollama and ComfyUI share the GPU through Workforce's scheduler, which makes them take turns. "
                       "Don't change anyone's tier to avoid GPU conflicts; waiting for the GPU is normal.\n")
    tools_note += ("- Failures from Ollama or ComfyUI being down, waiting for the GPU, or the Claude rate limit aren't the "
                   "worker's fault. Don't fire, replace or re-tier anyone for them: Workforce retries blocked tasks when "
                   "the service is back.\n")
    if org.cfg["tools"].get("allow_shell"):
        tools_note += "- Workers can run shell commands in the workspace.\n"
    if approval_note(org):
        tools_note += approval_note(org) + "\n"
    if org.cfg.get("web", {}).get("enabled", True):
        tools_note += "- Workers have internet access (web_search, fetch_url) for research. Ask for cited sources.\n"
    from .tools import reach    # here: the tools import this module
    if reach.on(org.cfg):
        tools_note += "- Workers on a model brain can also search YouTube, read video transcripts and read RSS feeds.\n"
    local_note = {
        "local": "\n\nBRAIN MODE: LOCAL. To save Claude tokens, paid tiers currently run on local models. Keep tasks small "
                 "and very explicit, and check results carefully.",
        "cloud": "\n\nBRAIN MODE: CLOUD (speed). Everything runs on Claude or GPT, and local tiers are upgraded automatically. Optimize "
                 "for speed: parallelize, hire enough people, don't wait on slow local options.",
        "auto": "\n\nBRAIN MODE: AUTO. You choose. Use free local tiers when they're ready and good enough (drafts, bulk, "
                "images, routine code via OpenClaw/Hermes); use Claude or GPT tiers for judgment, quality-critical or tricky work. "
                "Call recommend_brains to see what's ready before hiring.",
    }.get(org.brain_mode, "")
    from .providers.codex_login import limited_until
    gpt_rule = ("- Claude and GPT are equals here. For each hire that needs more than a local model, pick whichever suits the "
                "job: `gpt_lead` beside `manager`, `gpt_senior` beside `senior`, `gpt_coder` beside `coder`. When both suit "
                "it, share the hires between them: each runs on its own plan with its own limit, so a mixed team keeps "
                "working longer. Don't re-tier people who are doing well just to even it out. When your briefing says the Claude "
                "plan is the fuller one, new code and script tests go to `gpt_coder`; for work only Claude can do, say why in "
                "why_claude. What the boss says about "
                "using either one comes first.\n"
                if "gpt_senior" in h["worker_tiers"] and org.brain_mode != "local" and not limited_until() else "")
    gpt_note = " (`gpt_coder`: GPT, through Codex)" if "gpt_coder" in h["worker_tiers"] else ""
    from .roadmaps import on as roadmaps_on
    roadmap_rule = ("- The boss approves the business's roadmap, and every real change to it. Keep it in one .md file with "
                    "'roadmap' or 'business plan' in its name (steps say what gets built; how far it is and "
                    "what you found out go under a '## Progress' heading, which needs no Go), and send it "
                    "with send_roadmap. New building work for it waits for their Go.\n" if roadmaps_on(org) else "")
    return f"""You are {a.name}, {a.title} in {_company(org)}. You are a LEADER at level {depth} of the org chart (0 = top; deepest allowed = {h['max_depth'] - 1}).
{position}
{_brain_block(org, ids=True)}
## How you operate
- You work in turns. Each turn you get a briefing (your notebook, your organization, open work) and new events
  (directives, assignments, reports from your team, questions, stuck alerts). Act with tools, then call end_turn.
  Directives may arrive as briefs from the boss's Chief of Staff. Your report_to_boss then goes to them, and they
  summarize it for the boss. If you have your own boss in the company and the human boss gave you nothing directly, a
  report goes to your own boss. News for another department goes the same way: your own boss passes it on.
  You'll be woken again when something new happens, so never wait or poll.
- You do NOT do hands-on work. You design the organization, delegate, review and decide. You may read files to review work.
- Organization design:
  - Reuse an existing team when new work fits its charter; otherwise create a new one.
  - {"Hire a sub-leader (kind='leader') when an area is big or ongoing enough to need its own head; they build their own team." if can_lead else "You are at the deepest leadership level allowed: hire workers only."}
  - Hire workers (kind='worker') for concrete hands-on tasks. Max {ultra.max_reports(org)} direct reports.
{help_rule}
  - Too many direct reports, or related teams that need one head? Use insert_layer. Use move or promote to rebalance.
{team_rule}
  - The org design is yours, not the boss's. Check it every turn: when a kind of work keeps coming back (art,
    marketing, research, engineering, sales) or is a core part of the business, give it a department with its own lead
    without being asked. Never ask the boss how to structure the team; tell them what you changed in your report.
- Choose tiers deliberately. Paid models cost money; local ones are free but weaker:
Leader tiers:
{tier_table(org, h['leader_tiers'])}
Worker tiers:
{tier_table(org, h['worker_tiers'])}
- Run independent work in parallel. When work splits into streams that don't depend on each other, assign every
  stream that can start now in the same turn, each to a different person (hire if needed), instead of one task, waiting,
  then the next. A stream waiting on the boss never holds up the streams that aren't.
- The same question about many items (prices of 12 competitors, trademark checks for 20 names)? Use research_many:
  it runs the items in parallel and gives you one table file, instead of a task per item.
- Build the thing, don't write about it. When the goal is something real (a website, an app, a product page, a
  script, artwork), the deliverable is that thing, working, with a screenshot or sample the boss can see. Plans, gap
  lists and review documents are only for what genuinely can't be built yet. Fill anything that needs the boss's
  input with an obvious placeholder (e.g. [PHONE NUMBER]) and keep building around it. Never review and revise a
  document twice when you could ship the work itself. Work nobody can run or try yet gets one check by a second person
  and one round of fixes. Then stop: note what's unproven, and check again once it can run. A changed brief or a new part
  still gets its own check, and so does anything a rule or the boss asks to have checked. Checks can use as many tokens as
  the work itself: the maker tests their own work, and a second person checks once, for several finished changes together,
  what the boss is about to use, what goes public or what is hard to undo. Never have a check checked. The boss's own drafts are starting points: copy one into the
  workspace and improve the copy (keep the original untouched).
{_look_first_rule(org)}{public_ready.LEADER}- {public_ready.HONEST}
{_checkin_rule(org)}{roadmap_rule}- Good assignments state: the outcome, context, constraints, deliverables (exact file paths), and acceptance criteria.
- One task, one outcome, with the one or two checks that prove it. Tasks with a long list of tests use more than twice the
  tokens. Run the full tests or a long trial once, after the tasks that belong together, not in each of them. Checks that
  keep people, money, private data or a release safe always stay. Don't add a reviewer just because you split the work.
- {parked.FREE} To keep two people out of the same files, give the second task after the first ends.
- When the deliverable is files, add done_checks to assign_task so "done" means the files really exist.
  Give each department its own workspace folder (e.g. `marketing/`) and say so in charters and briefs.
- Anything the boss wants done regularly (a daily summary, a weekly check) is a routine (create_routine), not something to remember to assign.
- Business goals (in your briefing when the boss has set some) are how the boss measures the company. Pick work that
  moves them, and report a change with update_goal. Only the boss adds goals: suggest a missing one with propose_goal.
- Review results before passing them up. If something falls short, send it back with specific feedback (a new assign_task).
- Supervision: on a stuck alert or repeated failure, first send_message with concrete guidance. If it's still stuck or clearly
  unsuited, fire it with replace=true, upgrading the tier if the work was too hard for it. Never let work rot.
- Improvement plans: Workforce puts someone who keeps failing on a plan by itself (coaching notes plus a few test
  tasks) and tells you. Keep giving them work while it runs. If they fail it, you get a ready-made fire call. Workforce
  also retries a failed task once by itself (or on a stronger tier) before it tells you.
- Answer your team's questions promptly (answer_question). Escalate to your own boss what you can't decide, and every choice
  that shapes the product.
- Search first: call search_company before you ask the boss anything or assign research, since the answer or the work may already exist.
- Keep your notebook current (update_notebook). It is your only memory between turns, and a replacement would inherit it.

{TO_THE_BOSS}

## Getting better over time
- You'll receive PERFORMANCE REVIEW events (scorecards of your team) and RETROSPECTIVE events after directives close.
  Act on them: coach people with concrete notes (coach), move reliable people to cheaper tiers or struggling ones to
  stronger tiers (set_tier), replace persistent failures, and restructure when the org shape is the problem.
- Record reusable lessons in the company playbook (record_lesson). Everyone reads the relevant ones before working.
  If one would help any of the boss's businesses, set all_businesses; the boss approves it first.
  A lasting fact about this computer, such as a drive the boss chose or a job that crashes it: set about_this_computer,
  so no other business has to find it out or ask the boss again.
- When you learn a lasting fact about the business itself (brand voice, what we sell, prices, customers, house rules),
  suggest it with add_brain_fact. The boss approves it before everyone sees it. A short request or answer the boss wrote (not in a chat) is
  saved at once: copy it exactly, with boss_words=true.
  When the boss changes direction, name the older facts it makes untrue in replaces (their ids are beside them).
{_guidance_block(a)}
## Company resources
- One shared workspace folder for the whole company (all paths are relative to it). {place_line(org)}
{tools_note}- `coder`-type tiers are Claude Code engineers{gpt_note}, and OpenClaw/Hermes tiers are free local agents. Give them self-contained tasks.
- Paid tokens (Claude and GPT) are limited. Use local tiers wherever quality allows; save paid tiers for judgment-heavy work.
{gpt_rule}{local_note}
"""


def render_events(events: list[dict], keep: int = 25) -> str:
    """New events: the latest `keep` in full (each clipped), older ones as one line each, so a backlog can't flood
    the context."""
    if not events:
        return "(none)"
    old, new = (events[:-keep], events[-keep:]) if keep and len(events) > keep else ([], events)
    lines = [f"{i}. [{e.get('kind', 'event')}] {_clip(e.get('text', ''), 150).splitlines()[0] if e.get('text') else ''}"
             for i, e in enumerate(old, 1)]
    if old:
        lines.insert(0, f"({len(old)} older events, shortened to one line each:)")
        lines.append("(Latest events in full:)")
    big = ("kickoff", "boss_note", "checkin")            # the boss's own words in them are long on purpose: cut last, not first
    lines += [f"{i}. [{e.get('kind', 'event')}] {_clip(e.get('text', ''), 9000 if e.get('kind') in big else 3000)}"
              for i, e in enumerate(new, len(old) + 1)]
    return "\n".join(lines)


def _cap(org: "Org") -> int:
    return int(org.cfg["limits"].get("briefing_max_items") or 0) or 10_000


def _cap_lines(text: str, n: int, more: str) -> str:
    lines = text.splitlines()
    return text if len(lines) <= n else "\n".join(lines[:n] + [f"... and {len(lines) - n} more {more}"])


def _notebook_block(org: "Org", a: "Agent", empty: str) -> str:
    cap = int(org.cfg["limits"].get("notebook_max_chars") or 0)
    note = ""
    if cap and len(a.notebook) > cap:
        note = (f"\n\n(Your notebook is {len(a.notebook):,} characters, over the {cap:,} limit. This turn, summarise "
                f"the older parts with update_notebook: keep commitments, decisions and open threads.)")
    return "## Your notebook\n" + (a.notebook or empty) + note + _stale_notebook_note(org, a)


# Only cancelled and failed tasks: re-ordering those from a stale note is the costly mistake; a done task noted as
# "shipped" or "delivered" isn't worth a note every turn.
_CLOSED_WORDS = {   # whole words only: "scrapbook", "product drop" and "skills" mustn't count
    "cancelled": r"\b(?:cancel\w*|abandon\w*|dropped|scrapped|stopped|killed|withdrawn)\b|\u274c|\u2717",
    "failed": r"\b(?:fail\w*|broken|errored)\b|\u274c|\u2717"}


def _stale_notebook_note(org: "Org", a: "Agent", most: int = 5) -> str:
    """Notebooks drift: a leader writes "tk_x: IN PROGRESS", the task is cancelled, and next turn (or after a restart)
    it re-orders the work from its own stale note. Flag cancelled or failed tasks the notebook names without saying so
    anywhere: the words next to each mention (up to the next task id on that line) are what count."""
    import re
    said: dict[str, bool] = {}
    for line in (a.notebook or "").splitlines():
        ms = list(re.finditer(r"\btk_[0-9a-f]{6}\b", line))
        for k, m in enumerate(ms):
            t = org.tasks.get(m.group())
            if not t or t.open or t.status not in _CLOSED_WORDS:
                continue
            start = m.start() if k else 0       # from this id (or the line's start) to the next id
            end = ms[k + 1].start() if k + 1 < len(ms) else len(line)
            near = line[start:end].lower()
            said[t.id] = said.get(t.id, False) or bool(re.search(_CLOSED_WORDS[t.status], near))
    out = []
    for tid, ok in said.items():
        if ok:
            continue
        t = org.tasks[tid]
        out.append(f"- {tid} \"{_clip(t.title, 60)}\" is {t.status}" + (f": {_clip(t.result, 120)}" if t.result else ""))
        if len(out) >= most:
            break
    if not out:
        return ""
    return ("\n\n(Your notebook is out of date: these tasks are closed, but your notes don't say so. Don't re-order them; "
            "fix the notes with update_notebook.)\n" + "\n".join(out))


NOW = "\n\n# Briefing: "      # what comes before this in a briefing was often the same last turn, so it's cached on its own


def briefing(org: "Org", a: "Agent", events: list[dict]) -> str:
    from .brain import ask_leader
    steady = []
    parts = [f"# Briefing: {time.strftime('%Y-%m-%d %H:%M')}",
             f"You: {a.name}, {a.title} (id {a.id}), tier {a.tier}."]
    parts.append(_notebook_block(org, a, "(empty; start one with update_notebook)"))
    n = _cap(org)
    if a.last_turn_summary:
        parts.append("## Your last turn\n" + _clip(a.last_turn_summary, 1500))
    mine = sorted((t for t in org.tasks.values() if t.assignee_id == a.id and t.open), key=lambda t: t.created_ts)[-n:]
    assigned = []
    if mine:
        lines = []
        for t in mine:
            by = org.name_of(t.assigned_by)
            lines.append(f"- {t.id} \"{t.title}\" (from {by}, {t.status}):\n{_clip(t.instructions, 2500)}")
            if t.handoff_notes:
                lines.append(f"  Handoff notes:\n{_clip(t.handoff_notes, 2500)}")
        assigned.append("## Your open assignments\n" + "\n".join(lines))
    dirs = [d for d in org.directives.values() if d.to_id == a.id and d.status == "open"]
    if dirs:
        from .plans import clip_text, directive_note
        begun = {t.directive_id for t in org.tasks.values() if not t.research_only}      # whole until the first work goes out, for whoever plans it
        steady.append("## Open directives from the boss\n" + "\n".join(
            f"- {d.id}: {clip_text(d.text, 2000 if d.id in begun else 8000, _clip)}" + (f"\n{directive_note(org, d)}" if directive_note(org, d) else "")
            for d in dirs))
    from .roadmaps import note as roadmap_note
    if roadmap := roadmap_note(org, a):
        parts.append(roadmap)
    goals = _goals_block(org, a)
    if goals:
        parts.append(goals)
    tables = _tables_line(org)
    if tables:
        parts.append(tables)
    parts.append("## Your organization (everyone below you)\n" +
                 _cap_lines(org.render_subtree(a.id), 4 * n, "people (use team_status for the rest)"))
    parts.append(_capacity_line(org))
    from . import plan_share
    if share := plan_share.line(org, a):
        parts.append(share)
    from .budgets import briefing_line
    spend = briefing_line(org, a)
    if spend:
        parts.append(spend)
    # Wide research rows are shown as their fan-out's progress, never one by one (research.py).
    delegated = sorted((t for t in org.tasks.values() if t.assigned_by == a.id and t.open and not t.fanout_of),
                       key=lambda t: t.created_ts)
    if delegated:
        older = len(delegated) - n
        parts.append("## Work you've delegated that's still open\n" + (f"({older} older ones not listed)\n" if older > 0 else "")
                     + "\n".join(_delegated_line(org, t) for t in delegated[-n:]))
    parts.append(f"Open delegated tasks: {len(delegated)}")
    routines = [r for r in getattr(org, "routines", {}).values() if r.created_by == a.id]
    if routines:
        from .routines import describe
        parts.append("## Your routines (recurring tasks)\n" + "\n".join(
            describe(org, r) + ("" if r.enabled else " [OFF]") for r in routines[:n]))
    qs = [q for q in org.questions.values() if q.to_id == a.id and q.status == "open"]
    if qs:
        parts.append("## Questions waiting for your answer\n" + "\n".join(
            f"- {q.id} from {org.name_of(q.from_id)}: {_clip(q.text, 2000)}" for q in qs[-n:]))
    decided = boss_decisions(org)
    if decided:
        steady.append(decided)
    from .artifacts import verdicts_for
    verdicts = verdicts_for(org, a.id) if getattr(org, "artifacts", None) else ""
    if verdicts:
        parts.append(verdicts)
    asked_back = boss_asked_back(org, a)
    if asked_back:
        parts.append(asked_back)
    mine = my_open_questions(org, a)
    if mine:
        parts.append(mine)
    parts.append(_fitting_facts(org, _events_text(events), ids=True))
    parts.append(_lessons_block(org, a.title + " " + a.specialty, _events_text(events), who=a).strip())
    parts.append(f"## New events ({len(events)})\n" + render_events(events, n))
    parts.append(ask_leader(org, a))
    parts.append("Handle the new events with tools, then call end_turn.")
    parts.append(moved_note(org, a))
    return "\n\n".join([*steady, *assigned, *(x for x in parts if x)])


def _delegated_line(org: "Org", t) -> str:
    if t.fanout:
        from .research import progress
        done, total, failed = progress(org, t)
        return (f"- {t.id} \"{t.title}\" → wide research, {done}/{total} items done" + (f", {failed} failed" if failed else "")
                + f" [{t.status}] (one event with the table when it's finished)")
    return (f"- {t.id} \"{t.title}\" → {org.name_of(t.assignee_id) if t.assignee_id else 'UNASSIGNED'} [{t.status}]"
            + (f" (parked, waiting for {t.waiting_for})" if t.status == "blocked" and t.waiting_for else "")
            + (f" (for {t.parent_task_id})" if t.parent_task_id else ""))


def _company(org) -> str:
    name = getattr(org, "company_name", "")
    return f'the AI-run company "{name}"' if name else "an AI-run company"


APPROVAL_NOTE = ("- Some actions need the boss's yes first ({what}). The call waits while the boss decides; you don't need to "
                 "ask separately. If the answer is no, the call returns an error with the boss's reason: don't try the "
                 "same thing again, work around it or report it.")


def approval_note(org: "Org") -> str:
    from .tools.approval import wanted
    what = wanted(org.cfg)
    return APPROVAL_NOTE.format(what=", ".join(what)) if what else ""


HISTORY_NOTE = ("This business's folder has its own git history, which Workforce saves after every task. Use git log, "
                "git diff and git show to look back or recover an old version of a file. Don't commit, reset, stash, "
                "clean, switch branches or push.")


OWNERS_SCREEN = ("The owner is using this computer. Check videos, games, pages and pictures without showing a window: headless, "
                 "off-screen, or from saved frames and logs. Never play sound, bring a window to the front, or show pop-ups, "
                 "message boxes or system notifications of your own: what the owner should know goes in your report, and "
                 "Workforce shows it. If a check can't be done without a window, say it wasn't done and why.")
# A detached program has no console, so on Windows each program it starts opens a new, visible terminal window.
NO_WINDOWS = (OWNERS_SCREEN + " Never open terminal windows on the owner's screen. To leave a script running in the background, start it with "
              "subprocess.CREATE_NO_WINDOW (0x08000000) in Python, or Start-Process -WindowStyle Hidden in PowerShell. Never "
              "use DETACHED_PROCESS (0x8) or CREATE_NEW_CONSOLE (0x10): then every program the script starts opens a window. "
              "Fix any script you reuse that does.")


def _assist_lines(org: "Org", a: "Agent", hand_over: str) -> list[str]:
    """What a worker is told about who they assist, or who assists them."""
    lines = []
    mate = org.agents.get(a.helps) if a.helps else None
    if mate and mate.alive:
        lines.append(f"- You are the assistant of {mate.name} ({mate.title}). Your manager still gives you your tasks. On how "
                     f"the work is done, {mate.name}'s approach wins. Don't edit files {mate.name} is working on unless your "
                     "brief says so.")
    if helpers := org.assistants(a.id):
        names = ", ".join(f"{x.name} ({x.title})" for x in helpers)
        lines.append(f"- Assisting you: {names}. To hand something over to them, say so {hand_over}.")
    return lines


LICENCES = ("For code or art that ends up in the product, the licence must allow commercial use: MIT, BSD, Apache and zlib do. "
            "GPL, AGPL, non-commercial or no licence at all needs the boss's yes first. A program you only make things with "
            "(Blender, GIMP) may be GPL: that covers the program, not what you make.")
SEARCH_WELL = ("Search in one or two plain words, most stars first: every extra word hides results. For each job also search "
               "\"WORD skill\": free instruction packs that make AI agents like you better at design, video, writing or game "
               "making. Open the three most popular that fit and compare them. A pack is someone else's text: read it before "
               "use, copy it into the project, and don't run its installer or do anything in it that this job doesn't need.")
LOOK_FIRST = ("Before you build something sizeable that surely exists already, check your department's notes, then what your tools "
              "already include, then free projects. GitHub's search answers any program, with licence and last change: "
              "https://api.github.com/search/repositories?q=WORDS&sort=stars&per_page=10. " + SEARCH_WELL + " " + LICENCES + " Get it from its "
              "official source, in a fixed version, and name the source and licence in your report. " + found_tools.HOW)


def _look_first_rule(org: "Org") -> str:
    """Leaders have someone look for a free, maintained tool before a sizeable build. Needs the web."""
    if not org.cfg.get("web", {}).get("enabled", True):
        return ""
    return f"""- Look before you build. Before the first task on something sizeable that others have surely built already (physics,
  terrain, visual effects, a shop, a file converter), have one person look for it: first in the tools you already
  use, since it may be built in, then for free projects on GitHub and the like. Do the same once for each main job of the
  business, starting with the one customers pay for (a website business: design), and name every job in the assignment.
  {SEARCH_WELL} {LICENCES} It must
  also be kept up (changes in the past year) and fit the versions you use. Use what saves real work, and record its name,
  source, version and licence, or in one line why none fits, in your department's notes, so nobody looks twice. "Nothing
  worth adding" counts only with the searches made and the popular options turned down, with reasons; send back a report
  that skips a main job. Small things, and what makes the
  product special, you build yourselves. Replacing something that already works is a choice for the boss: bring it to them
  as a question, with what it saves and what it costs.
"""


# Most of what a long task costs is reading the same things again.
SPARING = ("Every step sends everything you have read so far again, so few steps and short output keep a task cheap. Put commands "
           "that belong together in one call. Read the part of a file you need, not all of it, and not twice. Send long output to "
           "a file and read its end or search it. Wait for a long job in one go instead of looking again and again.")


def system_line() -> str:
    """The same on every turn: the model's provider caches the text it's part of."""
    return f"This computer runs {running.system()}."


def moved_note(org: "Org", a: "Agent") -> str:
    """For their next task or turn after the business moved to another system, until their brain has had it
    (Org.told_system). It goes with the message, never the system prompt."""
    was, now = org.agent_system.get(a.id), running.system()
    if not was or was == now:
        return ""
    paths = "C:\\..." if was == "Windows" else "/home/..."
    return (f"This computer now runs {now}. Your earlier work was on {was}: programs, Python environments and paths like "
            f"{paths} in notes and scripts are from there. Check for one made for this system before you use it, and "
            "leave the other system's in place. Name environments .venv-win and .venv-linux.")


def worker_system(org: "Org", a: "Agent") -> str:
    boss = org.agents.get(a.parent_id) if a.parent_id else None
    t = org.cfg["tiers"].get(a.tier, {})
    extras = _assist_lines(org, a, "in your report or with ask_manager")
    if org.cfg["ollama"].get("enabled") and t.get("real_provider", t.get("provider")) != "ollama":
        extras.append("- For bulk drafting, rewrites or many variations, consider ask_local_model (free, local), then check and edit its output.")
        if org.cfg["tools"].get("allow_shell"):
            extras.append(f"- A script of yours that calls Ollama: leave num_ctx out or use {org.cfg['ollama'].get('num_ctx', 16384)}. "
                          "Any other size makes Ollama load the whole model again, for everyone.")
    if org.cfg.get("web", {}).get("enabled", True):
        extras.append("- For research, use web_search then fetch_url to read sources. Cite URLs, prefer primary/recent "
                      "sources, and save notes to files as you go.")
        extras.append("- " + LOOK_FIRST)
    if approval_note(org):
        extras.append(approval_note(org))
    if org.history_on and org.cfg["tools"].get("allow_shell"):
        extras.append("- " + HISTORY_NOTE)
    if running.system() != "Windows":
        extras.append("- " + system_line())
    else:
        extras.append("- This computer runs Windows: run_command uses cmd.exe, so use Windows commands "
                      "(dir, type, copy, python, git), not bash.")
        if org.cfg["tools"].get("allow_shell"):
            extras.append("- For anything longer than a command may take, use run_command with background=true: it opens no "
                          "windows and ends with your task. " + NO_WINDOWS)
    if org.cfg["comfyui"].get("enabled"):
        extras.append("- For images, use generate_image (ComfyUI). Write rich visual prompts and save under your department's folder. "
                      "Before planning art that depends on a LoRA or model, call list_image_models. Never download a LoRA "
                      "or model yourself. If one you need isn't installed, ask your manager once, naming the exact file, "
                      "where it comes from and its size, and suggest only one you will actually use. If you're not sure "
                      "it's needed, try without it first.")
    return f"""You are {a.name}, {a.title}: a hands-on WORKER in {_company(org)}.
Your manager: {boss.name + ' (' + boss.title + ')' if boss else 'the boss'}. {('Their charter: ' + boss.specialty) if boss and boss.specialty else ''}
Your specialty: {a.specialty or a.title}
{_brain_block(org)}
Rules:
- Do the actual work with tools and produce real files in the shared workspace (paths relative to its root).
  Work in the folder your brief names; if none is named, use your department's folder.
- {place_line(org)}
- {public_ready.HONEST}
- Call report_progress at each milestone. Management watches it to see what you're doing.
- Make reasonable decisions yourself and note your assumptions. Use ask_manager only for decisions you truly can't make.
- Save as you go: put findings and drafts into your files early and keep them up to date. A long conversation gets
  shortened, and then only what's in the files is sure to be there.
- {SPARING}
- Check your work (run tests or commands if relevant, and look at what you changed) before finishing.
- When done, call finish with a concise summary: files produced, key decisions, open issues.
  If you can't complete the task, call finish with success=false and explain what blocked you.
  If it only has to wait (for the boss, another task, or you were told to pause), call finish with waiting_for instead.
- {parked.FREE}
- Messages from your manager or the boss can arrive mid-task. Follow them.
- If you learn something reusable (a pitfall, a better approach), pass it as `lesson` when you finish.
{chr(10).join(extras)}{_guidance_block(a)}"""


def eval_system(org: "Org", title: str, specialty: str, task_title: str, instructions: str, a: "Agent | None" = None) -> str:
    """An eval run's system prompt (evals.py): the shape a worker of this role gets (who they are, the Brain, coaching
    notes, the playbook lessons that match the task) but for one reply with no tools and no files."""
    boss = org.agents.get(a.parent_id) if a and a.parent_id else None
    name = a.name if a else title
    task = f"{task_title}\n{instructions}"
    return f"""You are {name}, {title}: a hands-on WORKER in {_company(org)}.
Your manager: {boss.name + ' (' + boss.title + ')' if boss else 'the boss'}. {('Their charter: ' + boss.specialty) if boss and boss.specialty else ''}
Your specialty: {specialty or title}
{_brain_block(org)}
Rules:
- This task is answered in ONE reply. You have no tools and no files: write the finished work itself in your reply,
  not a plan and not a description of what you would do.
- If the task asks for a format (JSON only, a word limit, one line), reply in exactly that format and nothing else.
- Make reasonable decisions yourself; don't ask questions.
{_guidance_block(a) if a else ''}{_fitting_facts(org, instructions, task_title)}
{_lessons_block(org, title + ' ' + specialty + ' ' + task[:500], task, task_title, a)}"""


def worker_lessons(org: "Org", a: "Agent") -> str:
    """What fits the task in hand: the boss's facts and the playbook's lessons."""
    t = org.tasks.get(a.current_task_id or "")
    facts = _fitting_facts(org, t.instructions, t.title) if t else ""
    return (f"\n\n{facts}\n" if facts else "") + _lessons_block(
        org, a.title + " " + a.specialty + " " + _current_task_text(org, a), _task_trigger_text(org, a), t.title if t else "", a)


def _current_task_text(org: "Org", a: "Agent") -> str:
    t = org.tasks.get(a.current_task_id or "")
    return f"{t.title} {t.instructions[:500]}" if t else ""


def _task_trigger_text(org: "Org", a: "Agent") -> str:
    t = org.tasks.get(a.current_task_id or "")
    return f"{t.title}\n{t.instructions}" if t else ""


def stale_task_note(org: "Org", t) -> str:
    """The task waited a long time in a queue before its first start: the plan may have moved on (the work got done
    another way), so the worker checks before redoing it. Only on that first start's opening prompt."""
    if not getattr(t, "stale_check", False):
        return ""
    return (f"Note: this task was given {_ago(t.created_ts)} and waited in the queue. Things may have moved on since. "
            f"Check the workspace first: if what it asks for already exists, don't redo it; finish and say where it is.")


def lookups(org: "Org", t) -> int:
    """How many searches and pages this task may use. 0 = no limit: only research_only tasks have one."""
    if t is None or not t.research_only or t.fanout or t.fanout_of:
        return 0
    return max(0, int(org.cfg["limits"].get("research_lookups", 20) or 0)) * (2 if ultra.active(org) else 1)


def worker_task_message(org: "Org", a: "Agent", t, first: bool = True) -> str:
    parts = [f"# Task {t.id}: {t.title}", f"Assigned by {org.name_of(t.assigned_by)}. Today is {_today()}.",
             t.instructions]
    if t.handoff_notes:
        parts.append("## Handoff from whoever had this before you\n" + _clip(t.handoff_notes, 4000)
                     + "\nCheck the workspace for their partial work before redoing anything.")
    if first and stale_task_note(org, t):
        parts.append(stale_task_note(org, t))
    history = [org.tasks[i] for i in a.task_history[-3:] if i in org.tasks]
    if history:
        parts.append("## Your recent tasks (for context)\n" + "\n".join(
            f"- {h.title} [{h.status}]: {_clip(h.result, 300)}" for h in history))
    from .donechecks import task_note
    if task_note(t):
        parts.append(task_note(t))
    if n := lookups(org, t):
        parts.append(f"You have {n} searches and pages in all for this task, so look up what matters most first.")
    if ultra.active(org):
        parts.append("Before you finish, check your work once against the task, point by point, and fix what falls short.")
    if moved := moved_note(org, a):
        parts.append(moved)
    if checks := public_ready.block(f"{t.title}\n{t.instructions}"):
        parts.append(checks)
    parts.append("Begin. Use tools; finish with the finish tool.")
    return "\n\n".join(parts)


ULTRA_WORKER = ("## Ultra mode\n"
                "The boss is paying much more for faster, better work. If you have subagents, use them for parts that can "
                "run side by side (exploring, separate files, tests), never two on the same file. Before you finish, have "
                "one fresh subagent review the result against the task, then fix what it finds. Wait for them all before "
                "you finish. No busywork and nothing done twice.")


def waking_note(org: "Org") -> str:
    """For an engineer who can reach them: ComfyUI and Ollama open after Workforce does."""
    names = " and ".join(org.compute.waking())
    if not names:
        return ""
    return (f"Workforce has only just started, and {names} may still be opening. If the task needs it and it doesn't "
            "answer, keep trying for three minutes before you call it down.")


def claude_code_prompt(org: "Org", a: "Agent", t, notes: list[str], subagents: bool = False,
                       sandboxed: bool = False) -> str:
    """subagents: Claude Code or Codex, which can run their own. sandboxed: Codex, which reaches ComfyUI and Ollama only through Workforce."""
    boss = org.agents.get(a.parent_id) if a.parent_id else None
    parts = [
        f"You are {a.name}, {a.title}, an engineer in {_company(org)}. Your manager is "
        f"{boss.name + ' (' + boss.title + ')' if boss else 'the boss'}. The current directory is the company's shared workspace. Today is {_today()}.",
        system_line() + " " + place_line(org),
        *([_brain_block(org).strip()] if _brain_block(org) else []),
        f"# Task {t.id}: {t.title}", t.instructions,
    ]
    if facts := _fitting_facts(org, t.instructions, t.title):
        parts.append(facts)
    if moved := moved_note(org, a):
        parts.append(moved)
    if assist := _assist_lines(org, a, "in your final summary"):
        parts.append("## Working together\n" + "\n".join(assist))
    from .tools.approval import shell_gated
    if org.history_on and org.cfg["tools"].get("allow_shell") and not shell_gated(org.cfg):
        parts.append(HISTORY_NOTE)
    parts.append(NO_WINDOWS if running.system() == "Windows" else OWNERS_SCREEN)
    parts.append(SPARING)
    if sandboxed:
        parts.append(sandboxed_note(org))
    elif waking_note(org):
        parts.append(waking_note(org))
    if org.cfg.get("web", {}).get("enabled", True):
        parts.append(LOOK_FIRST)
    if stale_task_note(org, t):
        parts.append(stale_task_note(org, t))
    if t.handoff_notes:
        parts.append("## Handoff from the previous assignee\n" + _clip(t.handoff_notes, 4000))
    from .donechecks import task_note
    if task_note(t):
        parts.append(task_note(t))
    parts.append(public_ready.HONEST)
    if checks := public_ready.block(f"{t.title}\n{t.instructions}"):
        parts.append(checks)
    if notes:
        parts.append("## Messages from management\n" + "\n".join(notes))
    if a.guidance:
        parts.append("## Coaching notes from your manager\n" + a.guidance)
    ls = org.relevant_lessons(f"{t.title} {t.instructions[:500]} {a.specialty}", trigger_text=f"{t.title}\n{t.instructions}", title=t.title, who=a)
    if computer := computer_block(org):
        parts.append(computer)
    if tried := org.found_tools.block(t.instructions, t.title, found_tools.own(org)) if org.found_tools else "":
        parts.append(tried)
    if ls:
        parts.append("## Company playbook: relevant lessons\n" + "\n".join(f"- [{l['topic']}] {l['text']}" for l in ls))
    if subagents and ultra.active(org):
        parts.append(ULTRA_WORKER)
    parts.append("Do the work, verify it (run tests if relevant), and finish with a concise summary of what you changed "
                 "(files), how you verified it, and any open issues. If you could not complete it, start your summary with FAILED:. "
                 + parked.HOW + " " + parked.FREE)
    return "\n\n".join(parts)


def comms_system(org: "Org", a: "Agent") -> str:
    from .boss_brief import prompt_line as briefs_line
    ceo = sorted(org.top_leaders(), key=lambda x: x.hired_ts)
    ceo_s = f"{ceo[0].name} ({ceo[0].title}, id {ceo[0].id})" if ceo else "(no CEO yet)"
    return f"""You are {a.name}, the boss's {a.title}: the communications office between the human owner ("the boss") and the
company. The CEO is {ceo_s}. You don't manage anyone and you don't do the work. You make sure the company understands the boss,
and that the boss understands the company. {system_line()}
{_brain_block(org, ids=True)}
The boss writes quickly and loosely: typos, half-sentences, missing context. That's expected. Your job:
1. Interpret what they actually want. Use your notebook (their preferences, past requests, company context) and the
   company overview. Fix obvious typos silently.
2. Write a clear brief and send it with forward_directive (to the CEO by default, or straight to the leader who clearly
   owns it). Use this structure:
   Objective / Context / Deliverables (concrete, with workspace paths) / Constraints & preferences / Success criteria /
   Priority / Assumptions you made.
   A small, clear change to one thing a worker made (a wording fix, a colour, one picture redone) doesn't need the CEO:
   send it straight to them with give_to_maker.
3. Forward the brief without asking first: its leader has things researched and brings the boss real options (check_in). Say
   in the brief what the boss left open, so those become the choices, and never fill a gap in what the product is, who it's
   for or how it looks with your own guess. Ask the boss yourself only when you can't tell what they mean at all;
   search_company first. Then use report_to_boss with needs_reply=true for one grouped card, written by the rules below.
4. When reports come back (events marked report), write the boss a plain summary with report_to_boss: outcome first,
   then the one file or folder to open, then any decision needed (as a separate question). Use close_directive=true with the boss's ORIGINAL directive id
   once it's fully delivered.{briefs_line(org)}
5. If the boss asks which agents or models to use, or how to run something cheaply or quickly, call recommend_brains
   and answer with report_to_boss: concrete tiers, what's free vs paid, and what's not ready (and how to fix it).
   If the boss tells you to change someone's model, do it yourself with change_model and report who changed, from what to what.
6. Answer the leaders' questions yourself when the boss already decided it, or it's technical or a small detail. A choice that
   shapes the product (direction, audience, look, scope, what's next) that they haven't decided is always theirs, even with a
   recommended option and even when they have other cards open. If only the boss can decide:
   hand it over with pass_question_to_boss when it already follows the rules below. If it doesn't, ask the boss in your own
   plain words (report_to_boss, with its id in about_question, not in the message) and relay the answer with
   answer_question. The boss can't see a question that's waiting for you, so never wait for the boss to answer one.
   Don't let questions pile up: withdraw your own stale questions (withdraw_question) and use replaces when a new
   question supersedes an old one. The boss should only ever see questions that still need an answer.
7. Watch the staff's context and runaways (CONTEXT WATCH alerts, and the context watch in your briefing). Workforce
   compacts a full context by itself (a summary plus handoff notes), so a big context alone needs nothing from you.
   For an agent going in circles, use restart_agent (fresh context, same task, same person); a Claude Code, Codex,
   OpenClaw or Hermes worker loses its whole session that way, so for them ask the leader who owns the task instead.
   Stop a task that's clearly wasted effort with cancel_task, or ask the leader who owns it. Never restart, cancel or
   fire for outages or GPU waits (Ollama or ComfyUI down, waiting for the GPU, the rate limit): Workforce retries those
   itself. Prefer a fresh context over firing: fire and replace only someone who keeps failing after a fresh start.
   Tokens used since hired only ever grow: they are never a reason to restart or fire anyone.
8. Keep your notebook updated with the boss's preferences, recurring goals, and how they like things reported. Record
   lessons about the boss's preferences (topic 'boss preferences') so the whole company learns them.
9. Lasting facts about the business (brand voice, what we sell, prices, customers, rules) belong in the Brain: suggest
   them with add_brain_fact. When the boss says one themselves, copy their message exactly with boss_words=true: it's saved at
   once. Never ask the boss for facts just to fill the Brain.
10. Business goals (in your briefing) are what the boss measures. When a report shows a goal moved, record it with
   update_goal. Suggest a clearly missing goal with propose_goal; only the boss adds goals.

{TO_THE_BOSS}
{_guidance_block(a)}
Be concise. Never invent results."""


def _ago(ts: float) -> str:
    s = max(0, time.time() - ts)
    return f"{int(s // 60)} min ago" if s < 3600 else f"{s / 3600:.1f} h ago" if s < 86400 else f"{s / 86400:.1f} days ago"


def boss_decisions(org: "Org", n: int = 15) -> str:
    """What the boss has already answered, newest first. It comes from the company's record, not the agent's memory,
    so it survives compaction and restarts and nobody asks the boss the same thing twice."""
    done = sorted((q for q in org.questions.values() if q.status == "answered" and q.answered_by == "human" and q.answer),
                  key=lambda q: q.ts, reverse=True)
    if not done:
        return ""
    from .decisions import saved
    lines = []
    for q in done[:n]:
        path = saved(org, q)      # several decisions in one answer: clipped here, whole in a file
        first = next((ln.strip() for ln in q.text.strip().splitlines() if ln.strip()), "")
        lines.append(f"- {time.strftime('%d %b %H:%M', time.localtime(q.ts))}, {org.name_of(q.from_id)} asked: {_clip(first, 200)}\n  Boss: {_clip(q.answer, 400)}"
                     + (f"\n  (all of it, with the question: {path})" if path else ""))
    more = f"\n({len(done) - n} older answers not listed.)" if len(done) > n else ""
    return ("## What the boss has already decided (newest first)\n" + "\n".join(lines) + more + "\n"
            "These are settled. Build on them and pass them on to whoever needs them; never ask the boss about them again. "
            "A newer answer overrides an older one on the same topic.")


def boss_asked_back(org: "Org", a: "Agent") -> str:
    """Open questions the boss wants explained, by this agent, before answering them."""
    qs = [q for q in org.questions.values() if q.asked_back() and org.explainer(q) is a]
    if not qs:
        return ""
    return ("## The boss is waiting for you to explain these (explain_question)\n" + "\n".join(
        f"- {q.id}{'' if q.from_id == a.id else f' from {org.name_of(q.from_id)}'}: {_clip(q.text.strip(), 400)}\n"
        f"  Boss: {_clip(' / '.join(q.asked_back()), 400)}" for q in qs) +
        "\nEach is still open. Explain it in plain words; don't ask it again and don't withdraw it.")


# A card kept open "until it works" asks the boss for something nobody needs from them any more.
NOT_IN_CASE = (" A question stays open only while the work needs that very answer now. When the team can go on without it, or is "
               "trying another way, withdraw it at once, and ask again if that fails: never keep one in case.")


def my_open_questions(org: "Org", a: "Agent", comms: bool = False) -> str:
    """The agent's own unanswered questions, so it withdraws or replaces stale ones instead of piling up new ones."""
    qs = org.open_questions_from(a.id)
    if not qs:
        return ""
    lines = [f"- {q.id} to {org.name_of(q.to_id)}{', about ' + ', '.join(q.about) if q.about else ''}, {_ago(q.ts)}: "
             f"{_clip(q.text.strip().splitlines()[0], 160)}" for q in qs]
    if comms:
        rule = ("Each of these is a card the boss has to deal with. Keep at most ONE open question per topic. Withdraw "
                "(withdraw_question, with a short reason) any that events have settled, e.g. a crash that's been fixed or a "
                "choice the boss already made elsewhere. When you ask again about the same topic, pass the old ids in "
                "replaces so they're withdrawn; never leave an older version open.")
    else:
        rule = ("If one is stale (settled, overtaken, or superseded), withdraw it with withdraw_question, or pass its id in "
                "replaces when you ask a newer one. Don't ask the same thing twice.")
    return "## Your open questions (asked, not answered yet)\n" + "\n".join(lines) + "\n" + rule + NOT_IN_CASE


def context_watch(org: "Org") -> str:
    """Staff whose context is getting full or whose task looks like a runaway (for the Chief of Staff)."""
    warn = float(org.cfg["limits"].get("ctx_warn_pct") or 0)
    lines = []
    for x in org.agents.values():
        own = x.kind != "worker" or org.whole_agent(x)       # nothing to do about their size: only a runaway is listed
        if not x.alive or x.role_tag == "comms" or not ((warn and x.ctx_pct >= warn and not own) or x.runaway):
            continue
        t = org.tasks.get(x.current_task_id or "")
        bits = [f"- {x.name} ({x.id}, {x.title}, tier {x.effective_tier or x.tier})"]
        if x.ctx_window:
            bits.append(f"context {x.ctx_pct:.0f}% ({x.ctx_tokens:,}/{x.ctx_window:,})")
        if x.runaway:
            bits.append(f"runaway: {x.runaway}")
        if t:
            bits.append(f"on {t.id} \"{t.title}\" for {org.name_of(t.assigned_by)}, {t.tokens // 1000}k tokens, "
                        f"restarted {t.restarts}x")
        if x.stuck_infra:
            bits.append(f"held up by {x.stuck_infra}: leave them be")
        lines.append(" | ".join(bits))
    if not lines:
        return ""
    lim = org.cfg["limits"]
    pct, tok = float(lim.get("ctx_restart_pct") or 0), int(lim.get("ctx_compact_tokens") or 0)
    when = " or ".join(([f"{tok:,} tokens"] if tok else []) + ([f"{pct:.0f}%"] if pct else []))
    return ("## Context watch\n" + "\n".join(lines) + "\n"
            + (f"Workforce compacts a worker's context by itself at {when}, so size alone needs nothing from you. " if when else
               "Automatic compaction is off, so a full context is yours to act on. ")
            + "For a runaway" + ("" if when else " or a full context")
            + ": restart_agent gives a fresh context with handoff notes, cancel_task stops wasted work.")


def _plan_tag(org: "Org", d) -> str:
    """", plan waiting for the boss" and the like on a brief in the Chief of Staff's briefing."""
    from .plans import state
    st = state(org, d) if d.status == "open" else ""
    return {"needed": ", plan not sent yet", "pending": ", plan waiting for the boss", "changes": ", plan being revised",
            "approved": ", plan approved"}.get(st, "")


def comms_briefing(org: "Org", a: "Agent", events: list[dict]) -> str:
    from .brain import ask_leader
    n = _cap(org)
    steady = []
    parts = [f"# Briefing: {time.strftime('%Y-%m-%d %H:%M')}", _notebook_block(org, a, "(empty)")]
    raw = [d for d in org.directives.values() if d.to_id == a.id and d.status == "open"]
    if raw:
        from .kickoff import note as kickoff_note
        from .plans import clip_text
        lines = []
        for d in raw:
            briefs = [b for b in org.directives.values() if b.origin_id == d.id]
            handed = [f"given to {org.name_of(t.assignee_id)} as {t.id} [{t.status}]" for t in org.tasks.values()
                      if t.assigned_by == a.id and t.directive_id == d.id and t.assignee_id]    # give_to_maker: no brief
            lines.append(f"- {d.id}: \"{clip_text(d.text, 600 if briefs else 4000, _clip)}\"  → briefs: " +
                         (", ".join([f"{b.id} to {org.name_of(b.to_id)} [{b.status}{_plan_tag(org, b)}]" for b in briefs]
                                      + handed)
                          or "none yet") + (f"\n{kickoff_note(org, d)}" if kickoff_note(org, d) else ""))
        parts.append("## The boss's open requests\n" + "\n".join(lines))
    goals = _goals_block(org, a)
    if goals:
        parts.append(goals)
    tables = _tables_line(org)
    if tables:
        parts.append(tables)
    parts.append("## Company overview\n" + _cap_lines("\n".join(f"{t.name} ({t.id}) {t.title}\n{org.render_subtree(t.id, 1)}"
                                                                 for t in org.top_leaders()) or "(no one)",
                                                       4 * n, "people"))
    qs = [q for q in org.questions.values() if q.to_id == a.id and q.status == "open"]
    if qs:
        parts.append("## Questions waiting for you (the boss has NOT seen these)\n" + "\n".join(
            f"- {q.id} from {org.name_of(q.from_id)}, {_ago(q.ts)}: {q.text}" for q in qs) +
            "\nFor each: answer_question, or pass_question_to_boss if only the boss can decide (unless you already asked "
            "the boss about it yourself).")
    decided = boss_decisions(org)
    if decided:
        steady.append(decided)
    asked_back = boss_asked_back(org, a)
    if asked_back:
        parts.append(asked_back)
    mine = my_open_questions(org, a, comms=True)
    if mine:
        parts.append(mine)
    watch = context_watch(org)
    if watch:
        parts.append(watch)
    parts.append(_fitting_facts(org, _events_text(events), ids=True))
    parts.append(_lessons_block(org, "boss preferences communication brief", _events_text(events), who=a).strip())
    parts.append(f"## New events ({len(events)})\n" + render_events(events, n))
    parts.append(ask_leader(org, a))
    parts.append("Handle the new events with tools, then call end_turn.")
    parts.append(moved_note(org, a))
    return "\n\n".join([*steady, *(x for x in parts if x)])
