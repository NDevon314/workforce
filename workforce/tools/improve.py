"""Self-improvement tools: lessons, coaching, re-tiering, and the Chief of Staff's forwarding."""
from __future__ import annotations

from .. import model_picker
from ..models import PAUSED
from .base import WHY_CLAUDE, A, B, S, ToolError, id_list, make_registry

LESSON_TOOLS, ltool = make_registry()
COACH_TOOLS, ctool = make_registry()
COMMS_TOOLS, mtool = make_registry()
ALL_BUSINESSES = ("Optional. true suggests the lesson for all the boss's businesses; the boss approves it first. Only for how "
                  "the boss likes things or how to work well in any trade, worded without this business's names, "
                  "products or customers.")

ABOUT_COMPUTER = ("Optional. true when it's a lasting fact about the computer all the boss's businesses run on: a drive the boss "
                  "chose for files, a program or job that crashes it, a limit of its graphics card. Every business reads it at "
                  "once. Only what you saw happen or the boss said, in one sentence, and nothing about this business's work.")


def said_yes(v) -> bool:
    """A true/false argument as models send it: the text "false" is a no."""
    return v is True or str(v).strip().lower() in ("true", "yes")


def _org_err(fn):
    async def wrapped(rt, args):
        from ..org import OrgError
        try:
            return await fn(rt, args)
        except OrgError as e:
            raise ToolError(str(e))
    wrapped.__name__ = fn.__name__
    return wrapped


@ltool("record_lesson",
       "Add a reusable lesson to the company playbook, so everyone does better next time "
       "(a pitfall, a technique that worked, a preference of the boss). One or two sentences, concrete.",
       {"topic": S("Short topic, e.g. 'image prompts', 'python tests', 'boss preferences'."), "lesson": S("The lesson."),
        "triggers": A("Optional words that bring this lesson up, e.g. ['comfyui', 'png']. With triggers it is shown only "
                      "when one appears in a task's title or brief (or a leader's events), keeping prompts short. "
                      "Leave out for lessons that apply broadly."),
        "all_businesses": B(ALL_BUSINESSES), "about_this_computer": B(ABOUT_COMPUTER)},
       ["topic", "lesson"])
@_org_err
async def record_lesson(rt, args):
    if said_yes(args.get("about_this_computer")) and rt.org.shared:
        e = rt.org.shared.add_fact(rt.org, rt.agent.id, args["lesson"])
        return "The boss stopped sharing that one: nothing was added." if e["status"] != "active" else "Every business reads it now."
    l = rt.org.record_lesson(rt.agent.id, args["topic"], args["lesson"], triggers=args.get("triggers"))
    return f"Recorded lesson {l['id']}" + (f" (triggers: {', '.join(l['triggers'])})." if l.get("triggers") else ".") + (
        " Suggested for all businesses; the boss decides." if said_yes(args.get("all_businesses"))
        and rt.org.suggest_shared_lesson(rt.agent.id, args["topic"], args["lesson"], args.get("triggers")) else "")


@ltool("add_brain_fact",
       "Suggest a lasting fact about this business for the Brain, the short list of facts every agent reads (brand "
       "voice, what we sell, prices, target customers, house rules). The boss approves it before anyone sees it, "
       "except with boss_words or assumption. "
       "Only facts the boss told you or that are settled, not plans or guesses. One fact per call, under 300 characters. "
       "A suggestion of yours that's out of date: withdraws.",
       {"fact": S("The fact, e.g. 'Prices run $20-40; never discount below $15.'"),
        "category": S("What it's about.", enum=["brand", "product", "rules", "pricing", "customers", "other"]),
        "withdraws": S("Id (bf_…) of your own waiting suggestion that this fact corrects. With an empty fact it's only taken back."),
        "replaces": A("Ids (bf_…) of facts this one makes untrue, e.g. when the boss changed direction. They're removed when "
                      "the boss approves this one."),
        "boss_words": B("true when the fact is a short request the boss wrote (not in a chat), or their answer to a question, copied exactly: "
                        "it's saved at once, as the whole message. Of replaces it takes only the team's own assumption."),
        "assumption": B("true when the boss hasn't said it and it's your best reading. Only for category product (what the "
                        "business makes) or customers (who it's for), once the work makes it clear. Saved at once, marked as the "
                        "team's assumption, in place of the last one on that topic.")},
       ["fact"])
@_org_err
async def add_brain_fact(rt, args):
    from .. import brain
    from ..brain import add, withdraw
    replaces = id_list(args.get("replaces"))
    words, guess = said_yes(args.get("boss_words")), said_yes(args.get("assumption"))
    if words or guess:
        if words and guess:
            raise ToolError("The boss wrote it (boss_words) or they didn't (assumption): not both.")
        if str(args.get("withdraws") or "").strip():
            raise ToolError("withdraws is for your waiting suggestions: take it back in a call of its own.")
        if guess and replaces:
            raise ToolError("An assumption only takes the place of the last one on its topic, by itself. Leave replaces out.")
        c = (brain.add_words(rt.org, rt.agent.id, args["fact"], args.get("category") or "other", replaces) if words
             else brain.assume(rt.org, rt.agent.id, args["fact"], args.get("category") or "other"))
        left = [x for x in brain.active(rt.org) if words and x.get("assumed")]
        return f"Everyone reads it now ({c['id']}): {c['text']}" + "".join(
            f"\nStill there: {x['text']} ({x['id']}). If the boss's words say otherwise, send this again with it in replaces."
            for x in left)
    if old := str(args.get("withdraws") or "").strip():
        c = withdraw(rt.org, rt.agent.id, old, args.get("fact") or "", args.get("category") or "", source=rt.agent.title,
                     replaces=replaces)
        if c is None:
            return f"Took back {old}. The boss doesn't see it any more."
    else:
        c = add(rt.org, args["fact"], args.get("category") or "other", source=rt.agent.title, by=rt.agent.id, suggested=True,
                replaces=replaces)
    unmarked = " Nothing was marked to be replaced." if set(replaces) - set(c.get("replaces", [])) else ""
    if c["status"] == "active":
        return f"That fact is already in the Brain ({c['id']}).{unmarked}"
    if unmarked:
        return f"That fact is already waiting for the boss ({c['id']}).{unmarked} To change that, withdraws it in the same call."
    return f"Suggested {c['id']}. It reaches everyone's prompts once the boss approves it."


@ctool("coach",
       "Give someone in your organization standing coaching notes (replaces their previous notes). They see them in every "
       "task. Use this after reviews or failures: concrete do/don't instructions that fix the pattern you saw.",
       {"agent_id": S("Who."), "guidance": S("The coaching notes (bullet points).")}, ["agent_id", "guidance"])
@_org_err
async def coach(rt, args):
    rt.org.coach(rt.agent.id, args["agent_id"], args["guidance"])
    return "Coaching notes updated."


@ctool("set_tier",
       "Move someone in your organization to a different tier without firing them: upgrade a struggling worker to a stronger "
       "brain, or downgrade a reliable one to a cheaper/free tier to save Claude tokens.",
       {"agent_id": S("Who."), "tier": S("New tier."), "reason": S("Why."), "why_claude": WHY_CLAUDE},
       ["agent_id", "tier", "reason"])
@_org_err
async def set_tier(rt, args):
    a = rt.org.set_tier(rt.agent.id, args["agent_id"], args["tier"], args["reason"])
    return f"{a.name} now runs on {a.tier}."


@mtool("forward_directive",
       "Send a clear brief to the CEO (default) or a specific leader, written from the boss's raw message. "
       "Structure it: Objective, Context, Deliverables, Constraints & preferences, Success criteria, Priority, Assumptions.",
       {"brief": S("The full brief."), "origin_directive_id": S("The boss's raw directive id (auto-filled if only one is open)."),
        "to_id": S("Optional: a specific leader instead of the CEO.")}, ["brief"])
@_org_err
async def forward_directive(rt, args):
    d = rt.org.forward_directive(rt.agent.id, args["brief"], origin_id=args.get("origin_directive_id"), to_id=args.get("to_id"))
    return f"Forwarded as {d.id} to {rt.org.name_of(d.to_id)}."


@mtool("give_to_maker",
       "Give a SMALL change straight to the worker who made the thing, without going through the CEO: a wording fix, a colour, "
       "one file redone. Only when the boss's request is short, clear, and about one worker's own work. They report back to "
       "you; their leader is told. Anything bigger, unclear, or touching several people's work: forward_directive.",
       {"what": S("What to change, exactly: the file or thing, and how it should be afterwards."),
        "path": S("The file it's about, if there is one: it goes to whoever made it."),
        "agent_id": S("Or the worker, when it isn't about one file."),
        "origin_directive_id": S("The boss's directive id (auto-filled if only one is open).")}, ["what"])
@_org_err
async def give_to_maker(rt, args):
    if not args.get("path") and not args.get("agent_id"):
        raise ToolError("Give the path of the file, or the agent_id of who made it.")
    t = rt.org.to_maker(rt.agent.id, args["what"], args.get("agent_id") or "", args.get("path") or "",
                        args.get("origin_directive_id"))
    paused = (" They are paused, so it waits until they are resumed: tell the boss."
              if rt.org.agents[t.assignee_id].status == PAUSED else "")
    return (f"{rt.org.name_of(t.assignee_id)} has it as {t.id}. Their result comes to you: tell the boss then, and close "
            f"the directive.{paused}")


@mtool("change_model",
       "Change which model staff run on, when the boss asks for it ('put everyone on Claude on Opus 5.6', 'give the designer "
       "Haiku'). Only then, and only for the people and the model the boss meant; it works like the model menu on their "
       "profiles. The result says what each had before: pass that on to the boss, and note it if it's only for now.",
       {"who": A("Agent ids, or one of: 'claude' (everyone who runs on Claude), 'gpt', 'local', 'everyone'."),
        "model": S("The model, e.g. 'Opus 5.6', 'Sonnet 5.6', or 'default' for their role's usual one."),
        "origin_directive_id": S("The boss's directive id (auto-filled if only one is open).")}, ["who", "model"])
@_org_err
async def change_model(rt, args):
    got = rt.org.change_models(rt.agent.id, id_list(args["who"]), args["model"], args.get("origin_directive_id"))
    return model_picker.outcome(got, rt.org.brain_mode == "local", ids=True)


@mtool("company_overview", "The whole organization: every department, who's in it, status and open work.")
async def company_overview(rt, args):
    return "\n".join(f"{t.name} ({t.id}) {t.title}\n{rt.org.render_subtree(t.id, 1)}" for t in rt.org.top_leaders()) or "(empty)"


@ltool("recommend_brains",
       "See which local and cloud brains are ready right now (Ollama machines and models, OpenClaw/Hermes, Claude API, "
       "Claude Code) and get a recommendation of which tiers to use for a piece of work. Use it before hiring, and when the "
       "boss asks which agents or models to use.",
       {"task": S("What the work is, in a sentence.")}, [])
async def recommend_brains(rt, args):
    from ..recommend import recommend, render
    return render(recommend(rt.org, args.get("task", "")))
