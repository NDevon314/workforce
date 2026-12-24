# How it works

Workforce runs a company of AI agents. Leaders plan, hire and supervise; workers do the hands-on work. This page covers
how they think, how they're supervised, and what happens when something goes wrong.

- [Leaders](#leaders)
- [Workers](#workers)
- [Supervision](#supervision)
- [Plan approval](#plan-approval)
- [Stalls](#stalls)
- [Firing](#firing)
- [Infrastructure isn't the worker's fault](#infrastructure-isnt-the-workers-fault)
- [Budgets](#budgets)
- [Talking to the company: the Chief of Staff](#talking-to-the-company-the-chief-of-staff)
- [Running several businesses](#running-several-businesses)
- [Internet research](#internet-research)
- [Self-improvement](#self-improvement)
- [Eval sets](#eval-sets)
- [Records tables](#records-tables)

## Leaders

Leaders (CEO, VPs, managers) are event-driven:
- Each event wakes the leader for a bounded *turn*. Events include a directive, an assignment, a report from below, a question, or a stuck alert.
- Every turn starts from a fresh **briefing**: its charter, its **notebook** (its memory between turns), its live subtree, its open assignments, and the work it has delegated.
- The leader acts with tools, then calls `end_turn`. Because context never grows without bound, a leader can run for days.
- Leaders don't do hands-on work. Their tools:
  - staffing: `hire` (not for a job a direct report already has), `fire` (hires a replacement only with
    `replace=true`, then `new_tier` picks its tier), `insert_layer`, `move`, `promote`
  - work: `assign_task`, `reassign_task`, `cancel_task`, `complete_task`, `answer_question`, `send_message`, `ask_boss`,
    `explain_question`, `withdraw_question`, `research_many` (see [Wide research](#wide-research-research_many))
  - oversight: `team_status`, `read_file`, `list_files`, `search_company`, `update_notebook`, `end_turn`
  - reporting to you: `report_to_boss`
  - business goals: `update_goal` (progress), `propose_goal` (asks you A) Add / B) Don't)
  - records: `table_create`, `table_list`, `table_query`, `table_add_row`, `table_update_row` (see
    [Records tables](#records-tables))
  - plans: `submit_plan` (asks you A) Go / B) Change it / C) Stop before a big directive's work goes out; see
    [Plan approval](#plan-approval))
- **Any depth.** A leader can hire sub-leaders, who build their own teams, up to `hiring.max_depth`, with at most `max_reports` direct reports each.
  - `insert_layer` puts a new head over existing teams.
  - To add a level above the CEO, hire a new top-level leader from the dashboard and **Move** the CEO under it.
- **Questions.** Each leader (and the Chief of Staff) sees its own open questions (id, age, first line) in every
  briefing. Any agent can take one back with `withdraw_question` and a short reason, or pass `replaces: [ids]` to
  `ask_boss`, `ask_manager` or `report_to_boss` (with `needs_reply`) so older questions on the same topic are withdrawn
  in the same step. A worker waiting on a withdrawn question carries on with its best judgment. Answering one question
  never closes the asker's other questions; the agent decides. With two questions of its own already waiting for you, a
  leader puts related ones on one card, and a question you already answered isn't asked again in the same words.
- **Questions that stand alone.** You haven't seen the work, so the rules for writing to you (`TO_THE_BOSS` in `prompts.py`)
  ask for what is being decided, why it matters, what each option leads to and a recommendation, in about 120 words and
  without internal labels or ids. A question from `report_to_boss` over 220 words is sent back to be rewritten. Small,
  easily reversed choices are made by the team and reported.
- **Asking back.** "Explain this" or your own question goes on the question's `thread` and the question stays open. The
  leader who asked is woken to answer with `explain_question`; for a worker, the system or someone fired it's the Chief of
  Staff. It stays in their briefing until it's explained. The thread is never read as the question's options or your answer. Anything you asked that nobody explained before you
  answered is passed on with the answer (`decisions.with_notes`): on the answer itself, or, where Workforce reads the
  answer itself (a plan's Go), as a separate `boss_note` event to whoever asked.
- **Asking you about someone else's question.** The Chief of Staff links it with `about_question` (`Question.about`), not
  with an id in the text. Your answer then names the question to pass it on to.
- **Pictures.** `report_to_boss` and `ask_boss` take `images: [workspace paths]` and `pairs: [[before, after]]` (files
  named `x_before.png` / `x_after.png` pair up by themselves). Image paths named in the text are attached too. Each path
  must be an image file inside the business's workspace. The card shows thumbnails above the answer buttons; click one
  for full size, ←/→ (or swipe) to page through. With `approval_of_images: true` the images are required, and the
  agents' rule is never to ask you to approve art or visual changes without them, describing each change against its
  picture. A leader's images reach the Chief of Staff, who passes them on. A question sent with `replaces` and no
  pictures of its own keeps the pictures of the question it replaces.
- **Business goals.** The [goals](features.md#goals) you set for a business are in the briefing: the CEO and Chief
  of Staff see every open goal (most urgent first, overdue ones flagged, at most 8 lines), other leaders see the goals
  their team owns. Leaders pick work that moves them and report progress with `update_goal`; a number that reaches
  its target marks the goal met. Only you add, drop or delete goals.
- **Directives** go to the CEO by default. You can also give a *direct order* to any leader; the top executive is told for awareness.

## Workers

Workers take tasks one at a time and run a tool loop until they call `finish`. Their tools:
- files: `list_files`, `read_file`, `write_file`, `edit_file`, `search_files`
- shell: `run_command`, run inside the workspace
- local models: `ask_local_model`, `list_local_models` (Ollama)
- images: `generate_image`, `list_image_models`, `list_workflows` (ComfyUI). Leaders can also call `list_image_models`
  and `list_workflows`, to plan art around what's installed. See [GPUs and images](gpu-and-images.md).
- research: `web_search`, `fetch_url` (see [Internet research](#internet-research)), and `search_company` to find
  what the business already has (tasks, answers, files, Brain facts, lessons) before redoing it
- communication: `report_progress`, `ask_manager` (blocks until answered, with a timeout), `withdraw_question`
- records: `table_list`, `table_query`, `table_add_row`, `table_update_row`, once the business has a table (they can't
  make one; see [Records tables](#records-tables))

Claude Code, OpenClaw and Hermes workers run as subprocesses instead. Their output streams into the dashboard, and they're killed when fired. Pause sends SIGSTOP/SIGCONT.

## Supervision

An agent is flagged *stuck* when any of these happens:
- no activity for `stuck_after_s` while thinking or acting
- the same tool call `repeat_call_limit` times in a row
- persistent provider errors
- hitting its step cap
- a leader stalling on an open directive (see [Stalls](#stalls))

The alert goes to its direct leader's inbox (for a top-level agent: to you, and for a [stall](#stalls) to the Chief of Staff too). The leader then messages it, reassigns the work, or fires and replaces it, possibly on a stronger tier. A worker that hits its step cap first gets one automatic retry (see [Automatic recovery](#automatic-recovery)); it's only flagged stuck if that fails too. With `auto_replace_stuck: true` the system replaces stuck agents itself.

## Plan approval

A new business's first directive counts as big however short it is. It waits for a [check-in](features.md#check-ins)
(`workforce/checkins.py`) instead of a plan: `check_in` needs finished research behind it, only research goes out before the
answer, and a choice clears `plan_state`. Plain picks are read by the program. An answer in the boss's own words goes whole to the
leader who asked, who calls `settle_check_in` or brings other options. Later ones are counted per request in `Org.complete` and enforced in `Org.assign`.
With `limits.kickoff_questions: true` it also asks a few questions before any research (`workforce/kickoff.py`).

A big directive gets a plan you approve before any work goes out. See [Plan approval](features.md#plan-approval) for
what you see.

- **When.** `limits.plan_approval`: `off`, `big` (default) or `always`. `big` is a directive from you longer than
  `limits.plan_min_chars` (400), or sent with `plan: true` (the **Plan first** box). A ticked box counts even when the
  setting is `off`. The requirement is decided when the directive is created and kept on it (`plan_state`).
- **Who plans.** The leader who owns the directive. A directive to the Chief of Staff is marked `brief`: the briefs it
  forwards from it start as `needed`, so the leader who gets each brief plans it.
- **Prompts.** The directive's notification and the leader's briefing carry one line under the directive: "Plan first:
  submit_plan, then wait for the boss's Go" (or "Plan sent…", "Boss wants plan changes: …", "Approved plan: …").
  They are kept short for local models with small contexts.
- **`submit_plan(directive_id, steps, risks?, cost_estimate?)`.** 3 to 8 steps of at most 160 characters each (numbers
  and bullets are stripped). It asks you `Plan for "<directive>" (<id>): - step … A) Go / B) Change it: <your note> /
  C) Stop`. The question records the directive in `plan_for`, and the directive moves to `pending`. A revised plan
  sent before you answer withdraws the older card.
- **The gate.** `Org.assign` refuses work from an agent for a directive in `needed`, `pending` or `changes`, with a
  message naming what to do. The only exception is `research_only: true`, for read-only research (at most 2 open at
  a time per directive; sub-tasks of a research task are research too). Those tasks get a "Research only: build, buy,
  send or publish nothing" preamble. While any of a leader's own directives waits on a plan, its other work must name
  a directive it owns or one behind an assignment it holds: a task with no directive, or for someone else's, is
  refused and the leader is asked for `directive_id`. Work you assign yourself, and leaders with nothing waiting on a
  plan, are never gated. A plan question that's withdrawn or expired puts the directive back to `needed`.
- **Prompt size.** `submit_plan` is offered to a leader only while plan approval is on, or one of its open directives
  asked for a plan ("Plan first"), so a business with it off doesn't spend context on it.
- **Your answer.** A, "Option A", or only approving words ("Yes, go ahead", "go for it", "Looks good", "lgtm")
  approve. C, or a stop word leading the answer ("No, stop", "Cancel that", "drop it"), stops. B, any change word
  (change, instead, but, except, revise, add, remove, swap, replace, don't, rather, first, ...), and anything else is a
  change request, with your words (minus a leading "B) Change it:") as the note. So "yes but swap steps 2 and 3" is a
  change, and "drop the checkout step" is a change, not a stop.
  - **Go** sets `approved` and sends the leader the steps to follow.
  - **Change** sets `changes` with your note; the leader revises and calls `submit_plan` again.
  - **Stop** sets `stopped`, cancels any open (research) tasks for the directive and closes it. Your original
    directive closes too when no other brief from it is still open, and the Chief of Staff is told.
- **Saved.** The plan (steps, risks, cost, version, question id, your note) is on the directive in `state.json`.
  A leader's plan question stays open over a restart, so the answer still lands. Audit actions: `plan_submit`,
  `plan_answer`.

A business's roadmap waits for your Go the same way, whatever wrote the file (`workforce/roadmaps.py`, see
[Roadmap approval](features.md#roadmap-approval)). The files are compared with the version you approved when a task
finishes, before an agent hands out work, and every 30 seconds. The approved and the sent text are kept in
`.workforce/roadmaps/`.

## Stalls

A leader is also caught when it *stalls*: it holds an open directive, nothing is moving for it (no open tasks in its
team, no briefs out with other leaders, no question waiting for an answer, nobody below it busy), and it ends its turn
without reporting or assigning the next tasks. An empty reply (a local model ending its turn with nothing) counts too.
Workforce wakes it again with a note: report to its boss or the Chief of Staff, or assign the next tasks. After
`limits.stall_retries` (default 2) wake-ups it's flagged stuck. A leader on a local model also gets a suggestion to move
it to a stronger tier; nothing is upgraded automatically.

A directive whose plan is waiting on your answer counts as moving: neither check below wakes its leader while you
decide. One that still needs a plan (never sent, or sent back with your changes) gets a wake-up asking for
`submit_plan` instead of "report or assign".

A whole-company check covers what slips past that: if a directive is open but there are no open tasks, no open
questions and nobody busy for `limits.directive_idle_after_s` (default 300; 0 = off), the leader holding the oldest
such directive is woken once. If nothing moves after another interval, one alert goes to your feed. Directives older
than `limits.directive_stale_after_s` (3 days) are left alone.

When the Chief of Staff sends the boss's directive straight to someone below the CEO, the CEO is told too, so it
doesn't keep waiting for an approval that was already given.

A wake-up also repeats what the leader's last turn tried and was **refused** (an assignment without its directive, a
report sent back): a model can end its turn saying "assigned" after a refusal and then wait for work nobody has. The
refusal is in the stuck alert too, as the likely cause. Only refusals that still matter are repeated: one followed by
a success of the same tool in that turn, the boss's own No (or no answer) to an approval, and an unknown tool are left
out, and the note ends "Do what each refusal says; repeat a call only if the refusal tells you how." A stall is never
filed as an infrastructure outage because of words in a refusal.

A stuck top leader's alert also goes to the Chief of Staff, which can write to any leader (never to itself) to say what
to do next. It wakes the Chief of Staff only for a stall or a repeated call (something a message can fix), and not
when `limits.auto_replace_stuck` is on: a failing brain or a crash would just fail again when the message wakes it, a
paid loop. When the Chief of Staff writes to a leader below a top leader, the top leader gets a quiet FYI.

A leader flagged for **repeating the same call** stays flagged until a whole turn passes without repeating, not until
its next call differs. Otherwise the guidance that wakes it would clear the flag, the same repeat would alert its boss
again, and the two would take turns for ever. The alert goes out once; the same holds for a department lead and the CEO.

Quiet notes (an FYI, which wakes nobody) sit in an inbox unread and do not count as work in progress: they never switch
off the stall check, the idle check or the self-direction check. Inbox events saved before the flag existed still count.

## Automatic recovery

When a worker's task fails for a reason of its own (not infrastructure, see below), Workforce looks at the failure
before it wakes the leader. It reads the result text and a few other signals, and picks one move:

| What went wrong | How it's spotted | What Workforce does |
|---|---|---|
| A bad tool call or a badly formatted answer | "invalid arguments", "JSON", a crash on a missing field, an empty result | Tries once more, with the failure and a tip as handoff notes |
| Ran out of steps | "Ran out of steps", "max turns" | Tries once more, with a tip to plan and work in bigger steps |
| Too hard | The worker says so, the task failed before, the worker failed 2 of its last 3 tasks, or a big brief (2,500+ characters) ran out of steps | Tries once more on the tier's stronger brain (for example local to junior, or junior to senior) |
| Unclear instructions | "unclear", "not sure which", "please clarify" | Doesn't retry. The leader gets the task back with the worker's question |
| A missing file or permission | "No such file", "Permission denied", "couldn't find the file" | Doesn't retry. The leader gets the task back and is asked for the file or the permission |

Some rules:
- The stronger brain is only used when the Claude plan has room: the same check as sending local work to Claude
  (subscription sign-in, or an API key with `spill_with_api_key`, the plan under `spill_max_plan_pct`, and the daily
  budget under 80%). Only that one task runs on it; the worker keeps their own tier. Without room, a bad tool call
  still gets a plain second try, and anything else goes to the leader with the reason.
- At most one automatic retry per task (`limits.auto_recover_max`). If the second try fails too, the leader hears
  about it, with a note saying what was already tried.
- The failed try still counts on the worker's record.
- Every move is written at the top of the task's handoff notes, in the feed ("Auto-recovery: ..."), and in the audit
  log.
- Turn it off with `limits.auto_recover: false`.

## Improvement plans

Workforce gives people a fair chance before anyone fires them for their work.

1. **When a plan starts.** Someone fails 3 of their own tasks in a row (`limits.pip_after_failures`) while their
   health is under 50 (`limits.pip_health_below`). Failures that aren't their fault don't count: infrastructure,
   unclear instructions, and missing files or permissions. A success resets the count.
2. **What happens.** Workforce adds a section to their coaching notes: what went wrong on their last failed tasks,
   and goals that fit those failures. Their own coaching notes stay. Their leader gets a note (without waking them up),
   the feed gets a line, and their card shows a **PIP** badge.
3. **The test.** Their next 3 tasks (`limits.pip_test_tasks`). Most must succeed: 2 of 3.
   - **Passed:** the plan closes, the plan's section leaves their coaching notes, and the feed congratulates them.
   - **Failed:** their leader is told to replace them, with a ready-made call such as
     `fire(agent_id="ag_123", reason="Failed their improvement plan", replace=true, new_tier="junior")`. The new tier
     is the next stronger one. With `limits.auto_replace_after_pip: true`, Workforce does the replacement itself.
4. **Firing without a plan.** A leader can still fire someone who isn't on a plan, but the fire result reminds them
   that a plan is the normal path. Firing someone for infrastructure problems is refused, as before.

A replacement doesn't inherit the plan or its section of the coaching notes. Performance reviews show who is on a plan
and how they're doing.

## Firing

- A replacement inherits the fired agent's open work (with handoff notes from its last actions), its notebook, its
  team, and its coaching notes (without any improvement-plan section).
- Firing without a replacement returns the work, unassigned, to the boss, and moves the team up a level.

## Infrastructure isn't the worker's fault

Some failures come from the setup, not the agent:
- Ollama or ComfyUI being down, or ComfyUI needing a restart (it answers HTTP 500 after a GPU crash)
- waiting for the shared GPU, or for a local model to load
- the Claude plan's rate limit
- an OpenClaw or Hermes run that ends because Ollama is unreachable

Workforce recognizes these from the error text and handles them differently:
1. The task is marked **blocked**, not failed. It counts as "blocked by infrastructure", not as a failure: fail rate, times stuck and health
   are unchanged, and there's no auto-replace.
2. The leader is told it isn't the worker's fault and is not woken for it, so no Claude usage is spent on it. The feed
   gets a line too.
3. The task is retried by itself when the service is back: Ollama or ComfyUI on the next health check that finds it up,
   the rate limit after `limits.infra_retry_claude_s` (default 600 s), anything else after `limits.infra_retry_s` (60 s).
   After `limits.infra_max_retries` (3) it fails, still not counted against the worker.
4. Leaders can't fire or replace someone whose recent failures or stuck reason are only infrastructure, or when their
   reason is infrastructure ("Ollama was unreachable"). They get, for example: "Ike's failures were Ollama being
   unreachable, not Ike: retry when it's back". For a real problem with the agent's own work, they pass
   `override_reason`, which is shown in the feed. You can always fire anyone from the dashboard.
5. Leaders can't change someone's tier "to avoid the GPU" (the scheduler already makes Ollama and ComfyUI take turns), or
   move the same person back and forth between tiers more than twice in 30 minutes. Each move to a Claude tier spends
   Claude usage.


### When Ollama or ComfyUI stops

A local model request or image job that finds Ollama or ComfyUI not answering doesn't fail at once. Workforce starts it
again, the same way it does at launch (at most once every 10 minutes), and the job waits up to
`limits.local_outage_wait_s` (120 s) showing "Waiting for Ollama to come back". Only then does it fail as blocked.

A leader whose turn failed because of an outage keeps its messages and is retried by itself once the service is back,
on the same test as blocked tasks. Workers come back through their blocked task.

### Reserving the GPU

To use the graphics card for something else (a benchmark, a game, a render), click **Reserve GPU…** in the Compute
strip, or `POST /api/gpu/reserve {minutes, why}`. Until it ends:
- New local model and image jobs wait and show "the GPU is reserved (why) until HH:MM". Running jobs finish first,
  then the models are unloaded and ComfyUI's memory is freed.
- Nothing is auto-started, so you can stop Ollama or ComfyUI yourself.
- Blocked tasks and held-up leaders aren't retried.

When it ends (time's up, or **End reservation**), work resumes by itself.

## Budgets

A budget stops spending when it runs out. You can give one to any person (it covers them and everyone below them)
and one to the whole company. Set them in the agent drawer (**Budget**) or, for the company, by clicking **Claude today**
in the header.

Each budget has:

- **Tokens**: how many tokens the team may use.
- **Dollars** (optional): only an API key costs dollars, so this is only useful with one.
- **Period**: day, week, month, or total. Day, week and month start again at zero at midnight, on Monday, and on the
  1st. Total never starts again.

What happens:

1. **80%**: one alert in the feed, and the leader sees it in their next briefing. Their briefing always shows the
   budgets over them and how much is used.
2. **100%**: everyone the budget covers is paused, the same pause as the **⏸ Pause** button. Their open tasks wait;
   nothing fails. Hiring into the team is frozen. You get an alert and a question with three buttons:
   - **A) Raise the budget by 50% and resume**
   - **B) Raise it by 100% and resume**
   - **C) Keep paused**

   Your answer is applied straight away. You can also change the budget in the drawer: raising it above what's been
   spent resumes the team and removes the question.
3. **New period**: the count starts again at zero and the people the budget paused resume. People you paused yourself
   stay paused.

Only paid brains (Claude) count. Local models are free, so they don't use up a budget. To count them too, set
`limits.budget_counts_local: true` in `config.yaml`.

Budgets saved by older versions of Workforce keep working: they become "total" budgets, counted from what the team has
already used.

Each agent also keeps a record: tasks done and failed, times stuck, tokens, and Claude Code cost. The separate daily
Claude budget moves every business to local brains instead of pausing anyone; see
[Brains and tokens](brains-and-tokens.md).

## Talking to the company: the Chief of Staff

You don't need to write good prompts. Your directives go to the **Chief of Staff**, a communications office beside the
CEO. It:
- interprets what you meant, using its notebook of your preferences
- writes a structured brief (objective, deliverables, constraints, success criteria, assumptions) and sends it to the CEO
  or to the department that owns the work
- gives a small, clear change to one thing straight to the worker who made it, without the CEO (`give_to_maker`). Their
  leader is told, the result comes back through the Chief of Staff, and anything that needs a plan still goes to the CEO.
  The request shows as "given to" that worker in its briefing; a second copy is refused, as is anything longer than a
  short request. If the worker is fired without a replacement, or a leader cancels the task, the Chief of Staff is told
  and the task is closed, so it can give the change to someone else or take it to the CEO
- asks you one question that makes sense on its own, with a proposed default, only when an ambiguity would really change the outcome
- withdraws its questions that events have settled, and replaces an old question with a new one instead of adding
  another. Withdrawn questions leave your panel; the feed shows "Withdrawn" with the reason
- turns the CEO's reports back into plain summaries: outcome first, where the files are, what needs your decision

- watches every agent's context and stops runaways (see below)

You can see each brief in the feed. You can still give a direct order to any leader from the directive box or the drawer.
To turn the Chief of Staff off, set `comms.enabled: false`.

## Context watch and restarts

A long task fills an agent's context window. Workforce watches it as a share of the brain's own window. (It used to
cut a worker's context at a fixed 60K tokens as well. On a 200K brain that wiped the work a third of the way in: a
researcher lost the pages it had read three times in one task, and Claude Code, which starts near 45K, was stopped and
started over on almost every task. The redone work cost far more than the bigger context.)

1. **Tracking.** After each model call, Workforce records the input tokens of that call (`ctx_tokens`) as a share of the
   brain's context window (`ctx_pct`, `ctx_window`). The window is the tier's `context_window` if set, else Ollama's
   `num_ctx` for local tiers (`ollama.num_ctx`, 16K by default), else 200K for Claude. Claude Code runs report it from
   their usage. OpenClaw and Hermes manage their own context, so they show none. The values are in `/api/state`, and
   cards and the drawer show a thin context bar: amber from 70%, red from 90%.
2. **Compaction.** A worker on Workforce's own tool loop is compacted in place, without stopping the run. Before its next
   step, the worker's own brain (or whatever is standing in for it) writes a summary of the work so far: what was
   written, the facts it found with their sources, and what's left. If that brain doesn't answer (its provider is
   down, or a plan limit), the free local model writes a shorter one. That summary plus handoff notes (the task, the
   progress they reported, their last actions and their questions) replace the conversation, and the worker carries on
   with the same task. Workers are told to save findings to their files as they go, since only files are sure to
   survive.
3. **Restart with a fresh context.** `restart_agent` (a leader and Chief of Staff tool, `POST /api/agents/{id}/restart`,
   or **⟳ Fresh context** in the drawer) compacts a running tool-loop worker the same way. Claude Code, OpenClaw and
   Hermes workers are stopped instead and given the same task again with handoff notes. A restarted Claude Code task
   starts a fresh session, never `--resume`, even when its brief names a session to resume. It isn't a firing: same
   person, same tier, same record.
4. **Leaders and the Chief of Staff** start every turn from a fresh briefing, so `restart_agent` only resets their meter.
   What could grow without end is capped instead:
   - The notebook: `update_notebook` refuses more than `limits.notebook_max_chars` (6,000 characters) and asks for a
     summary. An older, longer notebook gets a note in the briefing to summarise it that turn.
   - The briefing lists at most `limits.briefing_max_items` (25) of their open assignments, delegated tasks and
     questions (the newest), and the org chart up to 100 lines. With more new events than that, the older ones are
     cut to one line each.
5. **The Chief of Staff monitors.** A worker past `limits.ctx_warn_pct` (70%) is listed in its briefing's **Context
   watch**; it isn't woken for that, because the compaction below needs nothing from it. It's alerted when a worker
   looks like a
   runaway: `limits.runaway_steps` (40) model calls without reporting progress (Workforce's own tool loop only; Claude
   Code, OpenClaw and Hermes can't report progress), or more than `limits.runaway_token_factor` (5) times the median
   finished task's tokens. Its briefing has a **Context watch** list. It can `restart_agent`, stop wasted work with
   `cancel_task`, or ask the leader who owns the task. It never restarts, cancels or fires for outages or GPU waits:
   those are retried by themselves (see above), and restarting someone held up by infrastructure is refused. It prefers a
   fresh context to firing: fire and replace only someone who keeps failing after a fresh start.
6. **Safety net.** At `limits.ctx_restart_pct` (85% of the window), Workforce compacts the worker itself and notes it in
   the feed, at most `limits.max_ctx_restarts` (3) times per task. After that the Chief of Staff is told instead. Claude
   Code, Codex, OpenClaw and Hermes workers keep their own context in check, so they're never restarted for its size
   (a restart throws their whole session away), and neither are leaders. `limits.ctx_warn_tokens` and
   `limits.ctx_compact_tokens` add a fixed size in tokens, whichever comes first; both are off (`0`) by default.

On a card, **ctx 61K** is the context now; **2.8M used** is every token the agent has used since it was hired (hover
for that). The second only grows, and isn't a sign of a big context. There's no cap on it: lifetime totals are never a
reason to restart, compact or fire anyone. Only the live context (`ctx`) is capped.

## Running several businesses

The business menu at the top left (next to the Workforce logo) switches between businesses and starts new ones:

- **+ New business** creates a separate company with its own CEO, Chief of Staff, staff, tasks, playbook and workspace
  folder (`workspaces/<name>`). You can give it a first directive right away.
- Every business keeps running while you look at another. The menu shows each one's working, stuck and
  question counts, and a red dot on the menu button means another business needs your attention.
- All businesses share your GPU machines (one queue, so two busy businesses don't overload a graphics card, and image
  jobs and local models take turns on a shared card), the
  Claude daily budget (when it's reached, every business switches to Local), installed agents and settings. Each has its
  own brain mode switch.
- **⏸ Pause** stops one business: in the header for the one on screen, or next to any business in the menu. Nobody in it
  works, its routines, inbox checks and memory clean-ups wait, and it uses no Claude and no graphics card. Work that was
  halfway goes back in the queue. You can still read everything, answer questions and send messages; they wait until
  **▶ Unpause**. A request to approve a risky action closes, and is asked again if it's still needed. A picture ComfyUI is
  already drawing finishes. It stays paused when you restart Workforce. The other businesses carry on.
- Workforce opens on the business you had open last.
- **Rename** and **Archive** are in the same menu. Archiving stops a business's staff and keeps its files and memory;
  restore it from the menu's *Archived* list any time.
- **Delete** is next to an archived business. It removes the business and its files for good, after you type its name. A
  workspace folder you chose somewhere else stays where it is; only the business leaves the list.
- Businesses are listed in `workspaces/companies.json`. Your original workspace is the first business.

Inside one business, **+ New division** still adds another top-level leader (a division with its own head).

### The decision inbox

The [Inbox](features.md#inbox) collects the open questions to you from every running business (`decisions.py`).

- **Reading the options**: lines like `A) …`, `B: …` or `A · …`, and several on one line. An option is recommended only
  when it opens the label or a remark in it, such as "(recommended" or "- recommended: …". "No longer recommended"
  doesn't count. "B) CAD - recommended: A" marks A, the letter it names. If it's unclear ("recommended: A or B"),
  nothing is marked, because accepting acts on it.
- **Several decisions**: numbered lines (`1)`, `1.`, `1:`, `Q1.`, `#1`, `### 1.`) that have their own options are items. An
  item without options needs typed input. Numbered lines followed by one set of options are just context. If there's a
  second set of options that no number accounts for, or the numbering restarts, there's no form and no buttons. The server decides this once, for the Inbox, the question cards and phone
  notifications.
- **A note with the answers**: text in the card's box when you send the form (or accept the recommended choices) goes
  with them as `The boss added, in their own words: …`. It's never dropped: where Workforce reads the answer itself
  (a plan's Go, an approval), the note goes to whoever asked as its own message, and it's in the audit log
  (`boss_note`). On a kickoff form it wins over a choice, unless it's only codes or "go with your picks", which are
  read as an answer.
- **What the asker gets**: codes such as "1A 2B" mean nothing to an agent later, so each answer is spelled out, one line
  per item. The question and the full answer are saved in `docs/boss-decisions/<question id>.md`, and the message to the asker
  and later briefings give that path. Agents' file tools refuse to write there. If a shell command changes the file, it's
  put back from the stored answer before anyone is pointed to it, `read_file` always shows the stored answer, and
  searches skip these files. Questions answered before this existed have no file. Briefings show 400 characters of each past answer. A higher limit would repeat
  long answers every turn, too much for a local model with a 16k context. A path is one line, and nothing is lost.
- **Dismissing** always moves the work on: the asker is told, a plan needs a new version, and proposals count as declined.
- **Questions Workforce writes itself** (plans, proposals, exceptions, approvals, budgets, email drafts) end with their
  options. Only that last block is read, so text inside a drafted email or a plan step can't pass for a real option.
- **Accepting** goes through the same path as answering the card yourself, so a goal is added, a plan gets its Go, and
  the asker hears back. Anything that can't be accepted is skipped with the reason.
- **Asked again**: a question counts as replaced when the same agent has a newer open one that names it, or whose first
  line shares most of its words. Agents that use `replaces` have already withdrawn the old one.

## Internet research

Workers have `web_search` and `fetch_url`. Fetched pages are cleaned to readable text, and long pages can be read in chunks.

| Search backend (`web.search`) | Notes |
|---|---|
| `duckduckgo` (default) | Free, no key. Can be rate-limited. |
| `searxng` | Self-hosted, private, unthrottled: `docker run -p 8080:8080 searxng/searxng`. Set `web.searxng_url` and enable the JSON format in its settings. |
| `brave` | Needs `BRAVE_API_KEY`. |

Fetching private or LAN addresses is blocked unless `web.allow_private: true`. OpenClaw and Hermes workers use their own web tools.

### Wide research (`research_many`)

A leader can ask one question across many items at once: "price and turnaround for each of these 12 competitor
sites", "trademark conflicts for each of these 20 names". It calls
`research_many(question, items, columns?, assignee_tier?, max_parallel?)` instead of writing a task per item.

- **One parent, one child per item.** The parent task belongs to the leader. Each child gets a short brief: answer
  for this item only, a few searches, cite sources, and finish with one JSON object holding exactly the `columns`
  plus `notes` and `sources`. Children carry the parent's directive. At most 30 items (blanks and repeats are
  dropped) and 12 columns; `columns` defaults to `["answer"]`.
- **Tier.** `assignee_tier` if given (a worker tier). Otherwise `junior` while Claude has room (the same rule as
  [spilling to Claude](brains-and-tokens.md#claude-takes-over-when-the-local-models-are-backed-up): subscription or `spill_with_api_key`, under `spill_max_plan_pct`, under 80% of the
  daily and team budgets), else junior's local fallback (`local`).
- **Parallelism.** `max_parallel` rows at a time: 4 by default, 8 at most. Local tiers run at most 2 at a time, since
  local models take turns on the GPU anyway. Rows past the cap wait, then start as others finish.
- **Who runs the rows.** The leader's own idle workers on that tier first. The rest of the slots go to temporary
  **Research Assistant** workers, hired for the fan-out and let go (quietly, not counted as a firing) once it's over
  or cancelled. They show as one 🔎 line on the leader's card, not as cards of their own, and never on improvement
  plans. Temps are hired as the leader's own hires (worker tiers, org depth and the team's budget all apply, also when
  a fan-out has to find staff again later), but they sit outside `hiring.max_reports`: they never take one of the
  leader's slots, and the leader's own hires are never refused because of them. A leader has at most 8 temps at once.
  If nobody can be hired (a budget freeze, say), the rows run one after another on one of the leader's workers on
  that tier. Rows go to workers with nothing else queued first; a row still waiting behind someone's other work after
  2 minutes moves to a free worker of the fan-out. Starting is refused while the leader's team is over its budget;
  with `hire` in `tools.require_approval`, `research_many` waits for your yes like a hire.
- **Before the plan is approved.** When the directive it serves is still waiting for its
  [plan](features.md#plan-approval), the rows are read-only research (`research_only`, with the "build nothing yet" note), at most 2 run at a time, and no
  one is hired: the leader's idle workers run them, or one worker runs them one after another.
- **Web off.** With `web.enabled: false` leaders aren't offered `research_many`, and it refuses if called.
- **Failures.** A failed row gets the usual [automatic recovery](#automatic-recovery) first (a retry, or a stronger
  tier); infrastructure outages are retried as for any task. A row that would be escalated (unclear brief, missing
  input) just fails: its reason, question included, goes into the table's notes. Rows don't count toward
  performance reviews, and their send-backs and blocked notices stay out of the leader's inbox. A row whose answer isn't valid JSON keeps its raw text in `notes` and counts as "not in
  the asked format"; it never fails the whole thing.
- **Merging.** When every row has finished, failed or been cancelled, the rows go into `research/<slug>.md` (a table)
  and `research/<slug>.csv` in the workspace (`<slug>` comes from the question; a repeat gets `-2`, `-3`). The parent
  completes with a short summary: rows, how many failed and which, and the file paths. The leader is told the way it
  is for any finished task. It fails only when every row failed.
- **The leader's context stays small.** Rows never reach the leader one by one: its briefing shows the fan-out as one
  line ("wide research, 7/12 items done"), and the final event holds only the summary and the path. The answers are
  in the file.
- **Guards.** One running fan-out per leader. Cancelling the parent cancels every row and lets the temporary staff
  go. The CSV quotes cells that start with `=`, `+`, `-` or `@`, so web text can't run as a spreadsheet formula.

## Eval sets

An eval set is a few saved test cases for one role ([dashboard](features.md#evals)). Running it tells you whether a
change helped or hurt, before you trust it.

- **One call per case, outside the company.** A run doesn't create tasks or wake anyone. For each case Workforce
  builds the system prompt a worker in that role would get (who they are, the Brain, the staff member's coaching notes
  when the target is a person, and the playbook lessons that match the task), adds the case's title and instructions,
  and asks the tier's brain for one reply with no tools. Nothing is written to the workspace. Claude Code, OpenClaw and
  Hermes tiers can't be evaluated this way (they work in the files); the chat tiers can.
- **The GPU.** A local model call goes through the same GPU queue as every other local call, so a run waits its turn
  and never collides with image work.
- **Grading.** Contains / contains none, regex, word limit and JSON keys are checked by Workforce itself. A judge check
  asks the `junior` tier to grade the answer against your rubric and reply pass or fail with a reason; it's skipped
  (not failed) when Claude has no room, by the same rule that decides when work may spill to Claude. The answer goes
  to the judge between two marker lines with a random tag (so the answer can't fake its own end), and the judge is
  told it's data, not instructions. Only the judge's own leading JSON object (or, with no object, a leading PASS or
  FAIL) decides. When that object is valid JSON only its `pass` value counts, so "pass: true" inside the reason is
  never read as the verdict. A reply that is unclear or contradicts itself scores **judge unclear**: an error, not a
  fail, so it never shows up as a regression. Regexes are checked for catastrophic backtracking when saved; at grading
  time only the first 4,000 characters of an answer are searched, with the `regex` package's 1-second time limit (it
  lets the rest of Workforce keep running meanwhile). Without that package the search runs in a separate Python that
  is stopped after 3 seconds. "regex too slow" is an error, not a fail.
- **One at a time.** A business runs one eval at a time; starting another while one runs is refused. So that one slow
  run can't hold the slot for hours: a model call has 15 minutes once it's running (the wait for a GPU slot isn't
  counted), and a local call that waits over 30 minutes for a GPU slot stops the run as **GPU busy**; a local run
  doesn't start while the GPU is reserved and stops if a reservation starts; and the run stops at the first call that
  fails because the brain looks down (can't connect, timed out, overloaded). A stopped run keeps its reason; the cases it didn't reach are skipped.
- **Cancelling.** Cancel (or deleting the set) stops the run at once. A Claude Code call in flight is killed with its
  child processes (this is true for every Claude Code brain call that is cancelled, not only evals). An Ollama call
  is only abandoned: Workforce stops waiting, but Ollama finishes generating that reply on its side, so the GPU stays
  busy until it does.
- **Budgets.** Claude tokens count toward the daily Claude budget and the company budget (no agent or team is
  charged). A Claude run is refused in local mode or when the company budget is used up, and stops mid-way if that
  happens during the run (the remaining cases are marked skipped).
- **Comparison.** Each finished run is compared with the latest earlier finished run of the same set that covered
  at least the same cases, whatever tier that was: the change in pass rate, the cases that passed before and fail now
  (regressions), and the ones that newly pass. Cancelled, stopped and failed runs are never compared, and after you
  add a case there's no comparison until a run that has it. Cases skipped or errored in either run aren't counted as
  flips.
- **Saved.** Sets and cases are saved with the business state. The last 20 runs per set are in
  `.workforce/eval_runs.json`.

## Self-improvement

- **Performance reviews.** Every `improvement.review_every_tasks` completed tasks, a leader gets a scorecard of their
  team, with suggestions:
  - coach people who fail often
  - move reliable people from paid to free tiers
  - upgrade or replace people who keep getting stuck

  Leaders act with `coach`, `set_tier`, `fire` and restructuring.
- **Retrospectives.** When a directive is delivered, the owning leader records lessons and adjusts the org.
- **Playbook.** Lessons from workers (`finish(lesson=...)`), leaders and you are stored in the company playbook, which is
  also saved as `PLAYBOOK.md` in the workspace. The most relevant lessons are injected into each agent's prompt for every
  task, so the company gets better at the kinds of work it does often.
- **Lesson history.** Every change to a lesson appends a version `{v, ts, by, action, text, triggers, why}` (`by` is an
  agent id, `human` or `consolidation`; `action` is create, edit, merge, merged_into, drop, retire, revert, restore
  or undone). Merges record which lessons went in, and a merged-away lesson keeps its history and points to its
  successor. The history lives in `.workforce/lesson_history.json`, apart from `state.json`, written atomically (a
  temporary file, then a rename), at most 30 versions per lesson (the first and the newest 29). You can revert one
  lesson to any version (it comes back into the playbook if it was merged away) or pin it. The memory clean-up skips
  pinned lessons and lessons reverted in the last 7 days (`reverted_lessons` in `state.json`, like
  `retired_lessons`). Agents' prompts are unchanged: they see the lesson's current text as before.
- **Coaching notes.** Standing instructions a manager (or you, from the drawer) gives someone. They persist, and a
  replacement inherits them.

### Idle staff with no directive

When you haven't given a business a directive and 2 or more of its staff have had nothing to do for 30 minutes, the CEO
is woken to pick the next steps toward a finished, sellable product from its own plan and hand them out. It's told to
build real things, spend nothing, and ask you only if something truly can't move without you. This happens at most
every 2 hours, and only while the Claude plan has room. When the business has open [goals](features.md#goals), the
note names the most urgent one (overdue first, then the soonest due). Settings: `limits.self_direct_after_s` (0 turns it off) and
`limits.self_direct_every_s`.

### Notebooks that drift

A leader's notebook is its memory between turns, and it can go stale: it says a task is "in progress" after you or a manager cancelled it, and the leader re-orders the work from its own note, even after a restart. Each briefing now lists cancelled or failed tasks that the notebook names without saying so (the words next to each mention count, on any line), with the reason, and asks the leader to fix its notes instead of re-ordering the work. Up to 5 are listed at a time.

### Tasks that waited a long time

A task can sit in a worker's queue for hours while the plan moves on. For example, an artist's queued "make 7 more
pages" can become pointless once a bigger batch already drew those pages. When a task starts more than an hour after it was
given, the worker is told so and asked to check the workspace first: if what the task asks for already exists, it
doesn't redo it and finishes by saying where the work is. This note comes only with the first start, not after a done-check send-back, a retry or a context compaction. Setting: `limits.stale_task_s` (3600; 0 turns it off).

## Records tables

Business records (orders, leads, a page manifest) live in tables instead of markdown lists
([dashboard](features.md#tables)).

- **Storage.** Each table is one JSON file, `.workforce/tables/<slug>.json`, kept out of `state.json` (which is
  rewritten often). Private columns' values go to `~/.workforce/private/<business>/<slug>.json` instead, keyed by row
  id and the column's id (so renaming a column can't orphan them); the table file keeps `(private)` in their place.
  Every file is written through a temporary file and `os.replace`, under a lock per table. A save writes three times
  so no private value is lost however it fails: the private file with the old and new values together, then the
  table file, then the private file with only the new values. If the table file can't be written, the private file
  is put back, the change is undone in memory too, and the API answers 503. The table file decides which private
  cells exist: a cell you cleared stays cleared even if a crash skipped the last write, and the leftover value is
  pruned on the next load. One edge remains: a crash between the first two writes of an edit that changed a public
  and a private field together can reload with the new private value and the old public one. Nothing is lost or
  leaked. Tables are read from disk once, when the business first needs them.
- **Older files.** A table file whose private column still holds a real value (from an older build, or edited by
  hand) is fixed on load: the value moves to the private file and the table file is saved again with the
  placeholder. Private files keyed by column name are re-keyed by column id. Deleted tables in
  `.workforce/tables/deleted/` are scrubbed the same way when the business starts; their private values move to
  `~/.workforce/private/<business>/deleted/`.
- **Numbers** are stored without losing digits: an integer, a decimal that a float holds exactly, or else the digits
  themselves (a 19-digit order number, `0.12345678901234567891`), still compared and sorted as numbers. A comma is
  read only as a thousands separator between groups of three digits; `1,5` is refused with "use a dot for decimals".
  A number may have at most 50 digits either side of the point (`1e1000000` would take seconds to expand); that,
  NaN and infinity are refused as "not a number we can store", before any work is done on them.
- **Errors on private columns** never repeat the value ("Invalid value for salary (a private column, so the value
  isn't shown). Expected a number…"): errors reach agents, their logs and the dashboard.
- **Rows.** A row is `{id, values, created_ts, updated_ts, created_by, updated_by}`. Every value is checked against
  its column's type when it's written; a bad one is refused with a message that says what's wrong and how to write it
  (`price is a number column: 'cheap' isn't a number.`). Caps: 50 tables, 5,000 rows each, 30 columns, 2,000
  characters per cell.
- **Who does what.** Leaders and workers read and write rows; only leaders make tables, and only you change columns,
  delete rows or tables, and import or export CSV. The table tools are left out of the model's tool list until the
  business has a table, and a worker never gets `table_create`: about 450 tokens a small local model doesn't carry
  for nothing. Once tables exist, every leader's briefing gets one line with their names and row counts.
- **Queries.** `table_query` takes filters (`col=value`, `!=`, `>`, `>=`, `<`, `<=`, `~` for "contains"; numbers
  and dates compare as numbers and dates, text ignores case; `col=` finds empty cells; separated by `,`, `;` or
  ` and `, except inside a quoted value such as `customer="Smith, Jones"` or a number such as `price>1,000`; an
  unquoted `name=Smith and Jones` is split, and the error says to quote it), a sort (`-col` for descending;
  empty cells always last) and a limit of at most 50 rows. The answer is a compact text table, each cell cut to 60
  characters and the whole thing to about 4,000, so it fits beside a 16k-context local model's briefing.
- **Private columns.** A column marked private is masked as `(private)` for workers, who also can't filter or sort by
  it; leaders see it. Private values are never written to the feed, the audit log (`(private)` stands in), the agents'
  activity logs (a `table_add_row` or `table_update_row` call is logged with private fields masked, and with every
  field masked when the table or a column can't be found, and a leader's
  table results are logged masked too, so they don't reach `state.json` or handoff notes), `events-recent.jsonl` (dashboard
  events name the table and its row count, nothing else) or company search, which reads only the other columns. A
  row's name in the audit log comes from its first non-private value. Claude Code workers started in the workspace get
  `--disallowedTools Read(./.workforce/**),Edit(./.workforce/**),Write(./.workforce/**)`, so their file tools can't
  open Workforce's own files.
- **The limit of that.** Masking stops casual exposure: a worker isn't shown the values and doesn't find them in the
  files it normally reads. It is not a sandbox. An agent with a shell (`run_command`, Claude Code's Bash) runs as your
  Windows user and can read anything that user can, including `~/.workforce/private`.
- **CSV.** Export quotes text that starts with `=`, `+`, `-` or `@` with a leading `'`, the same way wide research
  does, so a cell can't run as a spreadsheet formula. Import is two steps: a preview (nothing changes; bad rows are
  listed) and a confirm with the preview's token, which expires after 30 minutes. A leading `'` before a formula
  character is removed again on import. For a new table the types are guessed (numbers with a leading `+` or `0`, or
  over 15 digits, stay text), and the preview can be run again with `types` to change any of them.
