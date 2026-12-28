# How it works

Workforce runs a company of AI agents. You give directions. Leaders plan, hire and supervise. Workers do the hands-on
work. This page explains how they work together, when they stop to ask you, and what happens when something goes wrong.

The short version:

- You write a request. The **Chief of Staff** turns it into a clear brief for the **CEO**.
- Leaders split the work and give tasks to workers.
- You are asked to choose or approve at the points that matter. Everything else carries on.
- Workforce notices stuck agents, failed tasks and outages, and deals with most of them itself.
- **Budgets** put a hard limit on spending.

Settings below are written like `limits.plan_approval` and live in `config.yaml`; choices made in Settings are saved in `preferences.yaml`, which wins. For what each button does, see
[Every feature](features.md). The dashboard starts in a **Simple** view with fewer tabs; **Advanced** shows everything
(see [Header](features.md#header)).

## Contents

- [Leaders](#leaders)
- [Workers](#workers)
- [Questions to you](#questions-to-you)
- [Supervision](#supervision)
- [Plan approval](#plan-approval)
- [Stalls](#stalls)
- [Automatic recovery](#automatic-recovery)
- [Improvement plans](#improvement-plans)
- [Firing](#firing)
- [Infrastructure isn't the worker's fault](#infrastructure-isnt-the-workers-fault)
- [Budgets](#budgets)
- [Talking to the company: the Chief of Staff](#talking-to-the-company-the-chief-of-staff)
- [Context watch and restarts](#context-watch-and-restarts)
- [Running several businesses](#running-several-businesses)
- [Internet research](#internet-research)
- [Extra sources: YouTube and news feeds](#extra-sources-youtube-and-news-feeds)
- [Eval sets](#eval-sets)
- [Self-improvement](#self-improvement)
- [Records tables](#records-tables)

## Leaders

Leaders are the CEO, heads of departments and managers. They don't do hands-on work.

- **They work in turns.** Something wakes a leader: a request, a report, a question or an alert. The leader acts, then
  goes back to sleep.
- **Each turn starts fresh.** The leader reads a briefing: its job, its **notebook** (its memory between turns), its
  team, its open tasks and the work it handed out. So a leader can run for days without its memory overflowing.
- **What they can do:**
  - Staff: hire, fire, move people, promote a worker to leader, or add a layer of leaders over existing teams.
  - Work: assign, reassign, cancel and complete tasks; answer questions; send messages.
  - Research one question across many items (see [Wide research](#wide-research-research_many)).
  - Report to you and ask you questions.
  - Track your [goals](features.md#goals), keep [records](#records-tables), and set up [routines](features.md#routines).
  - Ask your approval for a plan (see [Plan approval](#plan-approval)) and send [check-ins](features.md#check-ins).
- **How big the company can get.** A leader can hire sub-leaders, who build their own teams. The depth limit is
  `hiring.max_depth` (5 levels below the CEO). Each leader has at most `hiring.max_reports` (6) direct reports.
  [Ultra mode](features.md#ultra-mode) raises that to `hiring.ultra_max_reports` (12).
- **Departments and assistants.** Each leader below the top runs a department. A worker can also have an assistant who
  helps without either becoming a manager. See [Org chart and cards](features.md#org-chart-and-cards).
- **Requests** go to the CEO by default. You can also give a **direct order** to any leader; the top leader is told.
- **A level above the CEO:** hire a new top-level leader from the dashboard and **Move** the CEO under it.

## Workers

A worker takes one task at a time and works until it reports the result. Depending on your settings, it can:

- Read, write, edit and search files in the business's folder.
- Run commands there (`tools.allow_shell`). Long ones can run in the background until their task ends.
- Use local models (Ollama) and make images (ComfyUI). See [GPUs and images](gpu-and-images.md).
- Search the web and read pages (see [Internet research](#internet-research)).
- Search what the business already has (tasks, answers, files, saved facts and lessons) before redoing it.
- Report progress, ask its leader a question and wait for the answer, and read and update
  [records tables](#records-tables).

Some workers run a complete agent program instead (Claude Code, Codex, OpenClaw or Hermes). Their output appears in the
dashboard, and firing them stops the program. On Windows, pausing one of these takes effect at its next step; the
program itself can keep running until then.

The business folder keeps a history on your computer, saved after every task, so you can get back earlier versions of
files (`history.enabled`; see [Files](features.md#files)).

## Questions to you

- **Where they appear.** In the [Questions panel](features.md#questions-panel) and in the
  [Inbox](features.md#inbox), which collects open questions from every business.
- **They should make sense on their own.** You haven't seen the work, so staff are told to say what is being decided, why
  it matters, what each option leads to and which they recommend, in about 120 words. A question over 220 words is sent
  back to be rewritten. Small, easily undone choices are decided by the team and reported.
- **Ask back.** Press **Explain this**, or type your own question. The original question stays open until you answer it.
- **Old questions are cleared up.** Staff can withdraw a question or replace it with a newer one, so it leaves your list.
  A worker whose question is withdrawn carries on with its best judgment. Answering one question never closes others.
- **Pictures.** A card can show images, including before and after pairs. Click one to see it full size. Staff are told
  never to ask you to approve art or visual changes without showing them.
- **Questions that sit with the Chief of Staff.** If a leader's question stays there for `limits.question_pass_s`
  (1,800 seconds), the Chief of Staff is reminded. After as long again it comes to you as asked. 0 turns this off.
- **Your answers are kept.** Answers to forms with several decisions are saved in `docs/boss-decisions/` in the business
  folder. Staff can read them but not change them.

### The decision inbox

The [Inbox](features.md#inbox) shows how to answer. A few rules decide how a card is read:

- Options written like `A) …`, `B: …` or `A · …` become buttons. One is marked recommended only when the question
  clearly says so. If it's unclear, nothing is marked.
- Several numbered questions, each with its own options, become a form with one row per item. If the numbering is
  unclear there is no form, and you answer in the text box.
- Text you type with your choices is passed to whoever asked. It is never dropped.
- **Dismiss** still moves the work on: the asker is told, a plan needs a new version, and a proposal counts as declined.

## Supervision

An agent is flagged **stuck** when:

- nothing happens for `limits.stuck_after_s` (180 seconds; 900 for OpenClaw, Hermes and GPT engineers) while it is
  working,
- it makes the same call `limits.repeat_call_limit` (3) times in a row,
- its AI provider keeps returning errors,
- it reaches its step limit: `limits.max_steps_per_task` (60) for a worker's task, `limits.max_steps_per_turn` (25) for a
  leader's turn, or
- it is a leader that [stalls](#stalls).

Its leader is alerted and can send it a message, give the work to someone else, or fire and replace it. A top-level
agent's alert comes to you. A worker that runs out of steps first gets one automatic retry (see
[Automatic recovery](#automatic-recovery)). With `limits.auto_replace_stuck: true`, Workforce replaces stuck agents
itself.

A leader flagged for repeating itself stays flagged until a whole turn passes without repeating.

## Plan approval

For a big request, the leader who owns it writes a short plan and waits for your Go before any work goes out. See
[Plan approval](features.md#plan-approval) for the card and buttons.

- **When.** `limits.plan_approval` is `off`, `big` (default) or `always`. `big` means a request from you longer than
  `limits.plan_min_chars` (400 characters), or one with **Ask for my approval before starting** ticked. A tick counts even when the setting
  is `off`.
- **Who plans.** The leader who owns the request. A request sent through the Chief of Staff is planned by the leader who
  receives the brief.
- **The plan** has 3 to 8 steps, and can add risks and a cost estimate. You answer **Approve plan**, **Request changes** or
  **Stop request**. A reply that isn't clearly a yes or a stop is treated as a change note. So "yes but swap steps 2 and 3" is a
  change.
- **While you decide,** no work goes out for that request. The one exception is read-only research (at most 3 tasks at
  once). Tasks you hand out yourself are never held back.
- **Stop** closes the request and cancels anything already given out for it.
- Plans and your answers survive a restart and appear in the [Audit](features.md#audit) log.

Two related pauses work the same way:

- **Check-ins.** By default (`limits.check_in_every: 12`), staff research first and then bring you a few real options to
  choose from: at the start of a new business, and again after about 12 finished tasks. A new business's first request
  gets this instead of a plan. See [Check-ins](features.md#check-ins). Set it to 0 to turn it off.
- **Roadmaps.** A roadmap or business plan, and each real change to it, comes to you for approval
  (`limits.roadmap_approval`, on by default). See [Roadmap approval](features.md#roadmap-approval).

You can also have a new business ask a few quick questions before any research (`limits.kickoff_questions`, off by
default). See [Kickoff questions](features.md#kickoff-questions).

## Stalls

A leader **stalls** when a request is still open, nothing is moving for it (no open tasks, no unanswered question,
nobody busy), and the leader ends its turn without reporting or handing out the next step.

- Workforce wakes it again and tells it to report or assign the next tasks. If an action was refused during its last
  turn, the note repeats why.
- After `limits.stall_retries` (2) wake-ups, it is flagged stuck. The alert also goes to the Chief of Staff, which can
  tell the leader what to do. A leader on a local model also gets a suggestion to move to a stronger tier; nothing is
  upgraded automatically.
- Waiting for your answer on a plan, roadmap or first questions is not a stall.

A second check covers the whole company. If a request is open but nothing has happened for
`limits.directive_idle_after_s` (300 seconds; 0 = off), the responsible leader is woken once. If nothing moves after the
same time again, you get an alert. Requests older than `limits.directive_stale_after_s` (3 days) are left alone.

## Automatic recovery

When a worker's task fails for a reason of its own (not an [outage](#infrastructure-isnt-the-workers-fault)), Workforce
looks at why before it wakes the leader.

| What went wrong | What Workforce does |
|---|---|
| A bad tool call or badly formatted answer, or an empty result | Tries once more, with a tip |
| Ran out of steps | Tries once more, with advice to plan and take bigger steps |
| Too hard: the worker says so, it failed before, the worker keeps failing, or the task is very large | Tries once more on a stronger model |
| Unclear instructions | No retry. The leader gets the task back with the worker's question |
| A missing file or permission | No retry. The leader gets the task back and is asked for it |

- The stronger model is used only if it has room: the Claude plan is under `limits.spill_max_plan_pct` (60%) and budgets
  are under 80%, or for GPT staff, the ChatGPT plan is available. With an API key, Claude also needs
  `limits.spill_with_api_key: true`. Only that one task runs on the stronger model. Without room, a simple mistake still
  gets a plain second try.
- At most `limits.auto_recover_max` (1) automatic retry per task. The failed try still counts on the worker's record.
- Each retry is noted in the feed, the task's notes and the audit log.
- Turn it off with `limits.auto_recover: false`.

## Improvement plans

Workforce gives people a fair chance before anyone fires them for their work.

1. **It starts** when a worker or leader fails `limits.pip_after_failures` (3) of their own tasks in a row while their
   health is below `limits.pip_health_below` (50). Outages, unclear instructions and missing files don't count. A success
   resets the count. (Health is explained in [The numbers](features.md#the-numbers-health-busy-success-context-cost).)
2. **What happens.** Notes about what went wrong, with goals, are added to their coaching notes. Their leader and the
   feed are told, and their card shows a **PIP** badge.
3. **The test** is their next `limits.pip_test_tasks` (3) tasks. Most must succeed (2 of 3).
   - **Passed:** the plan closes and its notes are removed.
   - **Failed:** the leader is told to replace them, on a stronger tier if one is set up. With
     `limits.auto_replace_after_pip: true`, Workforce does it itself.

A leader can still fire someone who isn't on a plan, but is reminded that a plan is the normal path.

## Firing

- A **replacement** takes over the fired agent's open work (with notes about where it was), its notebook, its team and
  its coaching notes (but not an improvement plan).
- Firing **without** a replacement returns the work, unassigned, to you and moves the team up a level.

## Infrastructure isn't the worker's fault

Some failures come from your setup, not from the agent: Ollama or ComfyUI being down, waiting for the graphics card, or
the Claude or ChatGPT plan reaching its limit. Workforce treats these differently:

1. The task is marked **blocked**, not failed. It doesn't hurt the worker's record or health.
2. The leader is told but not woken, so no usage is spent on it.
3. It is retried automatically when the service is back. For a plan limit, after the reset time if the plan gives one;
   otherwise after 10, 20, then 30 minutes. After 3 retries the task fails, still not counted against the worker.
4. Leaders can't fire or re-tier someone only because of an outage. If there is a real problem too, they must say what it
   is. You can always fire anyone.
5. Leaders also can't move someone between tiers just to avoid waiting for the graphics card, or back and forth more than
   twice in 30 minutes.

When the Claude plan hits its limit, GPT can cover until it resets, if you have set it up (`codex.backup`). See
[Brains and tokens](brains-and-tokens.md).

### When Ollama or ComfyUI stops

If Ollama or ComfyUI stops answering, Workforce tries to start it again. The job waits up to
`limits.local_outage_wait_s` (120 seconds) and shows that it is waiting. Only then is it marked blocked. It runs again
once the service is back.

### Reserving the GPU

To use your graphics card for something else, click **Reserve GPU…** in the Compute strip and choose how long (or call
`POST /api/gpu/reserve` with `{minutes, why}`). Until it ends:

- New local model and image jobs wait. Jobs already running finish, then the models are unloaded.
- Nothing is started automatically, so you can stop Ollama or ComfyUI yourself.
- Blocked tasks aren't retried.

Work resumes when the time is up, or when you press **End reservation**.

## Budgets

A budget stops spending when it runs out. You can give one to any person (it covers them and everyone below them) and
one to the whole business. Set a person's in their **Budget** panel. Set the business's by clicking **Claude today** in
the header.

Each budget has:

- **Tokens** (the units AI use is measured in).
- **Dollars** (optional). This matters mainly with an API key, which is billed per use.
- **Period:** day, week, month or total. Daily, weekly and monthly budgets restart at midnight, on Monday and on the
  1st. Total never restarts.

What happens:

1. **At 80%:** one alert, and the team leader is told to use cheaper or local models where it can.
2. **At 100%:** everyone the budget covers is paused, running agent programs are stopped, and hiring in that team is
   frozen. Nothing fails; tasks wait. You get a question: raise by 50%, raise by 100%, or keep paused. Raising the budget
   in the panel above what has been spent also resumes the team.
3. **New period:** the count restarts and people paused by the budget resume. People you paused stay paused.

Claude and GPT use counts. Local models are free, so they don't, unless you set `limits.budget_counts_local: true`.

Separately, `limits.claude_daily_token_budget` (0 = unlimited) is one daily Claude limit for all businesses. When it is
reached they switch to local models instead of pausing. See [Brains and tokens](brains-and-tokens.md).

## Talking to the company: the Chief of Staff

You don't need to write careful instructions. Your requests go to the **Chief of Staff**, an assistant beside the CEO.
It:

- works out what you meant and writes a clear brief (goal, what to deliver, limits, how to judge success, assumptions)
  for the CEO or the department that owns the work,
- asks you one question, with a suggested answer, only when the doubt would change the result,
- turns the CEO's reports into short plain summaries: the outcome first, then where the files are and what you need to
  decide,
- **changes which model staff use when you ask**, for example "put everyone on Claude Opus". You can name people, or all
  Claude, GPT or local staff, or everyone. It tells you what each had before. This is the same choice as the model menu
  on a person's profile,
- hands a small, clear fix straight back to the worker who made the thing, without going through the CEO,
- withdraws its questions that events have already settled, and
- watches for agents that are running away with their memory or tokens (see below).

You can still give a direct order to any leader. To turn the Chief of Staff off, set `comms.enabled: false`.

Each business also sends you a short update while there is work. See [Briefings](features.md#briefings).

## Context watch and restarts

An agent's **context** is what it can hold in mind at once. A long task fills it up. Workforce shows how full it is as a
bar on the agent's card (amber from 70%, red from 90%). OpenClaw and Hermes manage their own, so they show none.

- **Automatic tidy-up.** At `limits.ctx_restart_pct` (85%), Workforce replaces a worker's conversation with a summary of
  the work so far, and it carries on with the same task. This happens at most `limits.max_ctx_restarts` (3) times per
  task; after that the Chief of Staff is told. Workers are asked to save findings to files as they go.
- **Fresh context by hand.** Press **⟳ Fresh context** in a person's panel. This isn't firing: same person, same record.
  Claude Code, OpenClaw and Hermes workers are stopped and given the task again with notes.
- **Who is left alone.** Agent programs (Claude Code, Codex, OpenClaw, Hermes) manage their own context and are never
  restarted for size. Leaders start each turn fresh anyway.
- **Leaders' memory is capped.** A notebook is limited to `limits.notebook_max_chars` (6,000 characters). A briefing
  lists at most `limits.briefing_max_items` (25) items of each kind.
- **Chief of Staff watch.** Workers past `limits.ctx_warn_pct` (70%) are listed for it. It is alerted about a likely
  runaway: `limits.runaway_steps` (40) calls without reporting progress, or more than `limits.runaway_token_factor` (5)
  times the usual tokens for a task. It can restart the worker, cancel the task, or ask the leader.
- Optional fixed sizes, `limits.ctx_warn_tokens` and `limits.ctx_compact_tokens`, are off (0) by default.

On a card, **ctx** is how much is in context now. **used** is every token since the person was hired; it only grows and
is never a reason to restart or fire anyone.

## Running several businesses

The business menu at the top left switches between businesses and starts new ones. See
[Business menu](features.md#business-menu) for templates and export.

- **+ New business** makes a separate company with its own CEO, Chief of Staff, staff, tasks, lessons and folder
  (`workspaces/<name>`).
- Every business keeps running while you look at another. The menu shows each one's working, stuck and question counts.
- All businesses share your graphics card (jobs take turns), the daily Claude budget, installed agents and settings.
  Each has its own Local / Auto / Cloud switch.
- **⏸ Pause** stops one business, including its routines and email checks. Work halfway done goes back in the queue. You
  can still read, answer and send messages; they wait until **▶ Unpause**. It stays paused after a restart.
- **Rename** and **Archive** are in the same menu. Archiving stops the staff and keeps the files; restore it any time.
- **Delete** works on an archived business, after you type its name. It removes the business and its files for good. A
  folder you chose elsewhere stays.
- Inside one business, **+ New division** adds another top-level leader.

## Internet research

Workers can search the web and read pages. Long pages are read in pieces.

| `web.search` | Notes |
|---|---|
| `duckduckgo` (default) | Free, no key. Limits how often you search: Workforce spaces searches out, and when refused, staff are told to wait instead of "no results". |
| `searxng` | Your own search server: `docker run -p 8080:8080 searxng/searxng`. Set `web.searxng_url` and turn on the JSON format in its settings. |
| `brave` | Needs `BRAVE_API_KEY`. |

Addresses on your own computer or home network are blocked unless `web.allow_private: true`. `web.enabled: false` turns
web access off. Agent programs use their own web tools.

**Pages that need a real browser.** Some pages are empty until their scripts have run. With
[Crawl4AI](https://github.com/unclecode/crawl4ai) (free, about 1 GB) installed in its own folder, Workforce opens those
in a browser nobody sees. Without it, staff are told the page couldn't be read properly. `web.browser: false` turns it off.
On Windows:

```powershell
py -m venv "$HOME\.workforce\crawl4ai"
```

```powershell
& "$HOME\.workforce\crawl4ai\Scripts\python.exe" -m pip install crawl4ai==0.9.7
```

```powershell
& "$HOME\.workforce\crawl4ai\Scripts\python.exe" -m playwright install chromium
```

On Mac and Linux, use `python3` and `~/.workforce/crawl4ai/bin/python` instead.

**Wikipedia** only answers programs that say how to reach whoever runs them. Put a web page or email address of yours in
`web.contact`. It is sent to Wikipedia and its sister sites, and nowhere else.

**Sites that refuse programs** are left alone. Workforce gives its own name on every request, doesn't solve puzzles, and never
uses your logins. Staff look for the same facts elsewhere, or tell you what they couldn't read.

### Extra sources: YouTube and news feeds

Off until you turn on **Let staff use these sources** in [Settings](features.md#settings) (`reach.enabled`). It applies at once.
Workers then get four more read-only tools: `youtube_search`, `youtube_video`, `youtube_transcript` (from subtitles or
automatic captions) and `read_feed` (RSS and Atom). Leaders don't, and neither do staff running on an agent program
(Claude Code, Codex, OpenClaw or Hermes), which use their own web tools. `web.enabled: false` turns these off too.

**What it uses.** YouTube is read with [Agent Reach](https://github.com/Panniantong/Agent-Reach) (free, MIT) and the yt-dlp
that comes with it, in a folder of its own, `~/.workforce/agent-reach`. The **Install** button in Settings puts it there, at
the version Workforce was tried with. Feeds need nothing extra.

**What it never does.** No logins, cookies or accounts, no posting, and no getting round blocks or "are you a person"
checks. When YouTube asks for a sign-in or says there were too many requests, staff are told to leave it. Workforce calls
only Agent Reach's YouTube reader, never its `setup` (which writes instructions into other AI programs), and gives it a
home folder of its own, so it can't see your settings or saved sign-ins. Its other sources (Reddit, X, LinkedIn, Instagram,
Facebook and more) mostly need your login, so they aren't used.

Installing by hand, on Windows (on Mac and Linux, use `python3` and `bin/python`):

```powershell
py -m venv "$HOME\.workforce\agent-reach"
& "$HOME\.workforce\agent-reach\Scripts\python.exe" -m pip install https://github.com/Panniantong/Agent-Reach/archive/57b2161a271a80f80e36611718e0ce4c14a08823.zip
```

YouTube changes often. Some videos also need [Node.js](https://nodejs.org) or Deno on the computer.

A short research task may use `limits.research_lookups` (20) searches and pages, then reports what it has. 0 = no limit.

### Wide research (`research_many`)

A leader can ask the same question about many items at once, such as price and turnaround for 12 competitor sites.

- Each item is a small task. Up to 30 items and 12 answer columns.
- 4 run at once by default, 8 at most (double in Ultra mode). Local models run at most 2 at once.
- They run on the Junior tier when Claude has room, otherwise on a local model, unless the leader picks a tier.
- The leader's idle workers do them first. Temporary **Research Assistants** fill the rest and are let go afterwards.
  They don't count toward the leader's 6 direct reports.
- The results are saved as a table in `research/` (a `.md` and a `.csv` file). The leader gets only a short summary.
- A failed item gets the usual [automatic retry](#automatic-recovery). If it still fails, the table says why. The whole
  job fails only if every item does.
- A leader runs one at a time. Cancelling it cancels every item.
- While a plan is waiting for your Go, items run as read-only research, at most 3 at once, with no temporary staff.

## Eval sets

An eval set is a few saved test cases for one role, so you can tell whether a change made it better or worse (see
[Evals](features.md#evals)).

- A run asks the model for one answer per case. It creates no tasks and writes no files. Claude Code, OpenClaw and Hermes
  tiers can't be tested this way.
- Answers are checked by rules (contains, doesn't contain, pattern, word limit, JSON keys) or by a judge model using
  your rubric. An unclear judge reply is recorded as an error, not a failure.
- Each run is compared with the previous run that covered the same cases, showing what newly passes or fails.
- One run per business at a time. Cancel stops it. A local model may still finish the reply it was writing.
- Claude runs count toward your budgets.

## Self-improvement

- **Performance reviews.** After every `improvement.review_every_tasks` (8) finished tasks, a leader gets a scorecard of
  its team and may coach, re-tier or replace people.
- **Retrospectives.** When a request is delivered, its leader records lessons (`improvement.retrospectives`).
- **Playbook.** Lessons from staff and from you are saved for the business and also written to `PLAYBOOK.md`. The most
  relevant ones (`improvement.max_lessons_in_prompt`, 8) are added to each agent's instructions.
- **Lesson history.** Every change to a lesson is kept. You can go back to an earlier version or pin a lesson. See
  [Playbook](features.md#playbook).
- **Coaching notes.** Standing advice from a leader or from you. A replacement inherits it.
- **Work piling up.** When `limits.assist_hint_tasks` (3) tasks have waited `limits.assist_hint_wait_s` (15 minutes) for
  one worker, their leader is told and asks you about hiring an assistant.

### Idle staff with no directive

If you have no open request and 2 or more staff have been idle for `limits.self_direct_after_s` (30 minutes), the CEO is
woken. With check-ins on (the default), it brings you options for what to do next and starts nothing new until you
choose. With check-ins off, it picks the next steps itself, spending no money. This happens at most every
`limits.self_direct_every_s` (2 hours), only when the Claude plan has room. Set the first value to 0 to turn it off.

### Notebooks that drift

A leader's notebook can go out of date, for example by saying a cancelled task is "in progress". Its briefing lists such
cancelled or failed tasks and asks it to fix its notes.

### Tasks that waited a long time

A task that waited more than `limits.stale_task_s` (1 hour; 0 = off) before starting comes with a reminder to check
whether the work already exists, so it isn't done twice.

## Records tables

Records such as orders or leads are kept in tables (see [Tables](features.md#tables)).

- **Who does what.** Leaders create tables. Leaders and workers read and add rows. Only you change columns, delete rows or
  tables, and import or export CSV.
- **Limits.** 50 tables, 5,000 rows each, 30 columns, 2,000 characters per cell. Agents see at most 50 rows per query.
- **Values are checked** against the column type when written. Use a dot for decimals.
- **Private columns** show as `(private)` to workers and are left out of the feed, the audit log and company search.
  Their values are stored outside the business folder, in `~/.workforce/private/`.
- **Private is not a lock.** It prevents casual exposure only. An agent that can run commands runs as you and can read any
  file you can.
- **CSV.** Import shows a preview before anything changes. Export protects cells that look like spreadsheet formulas.
