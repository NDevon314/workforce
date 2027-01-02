# Workforce features

What you can see and use in the dashboard. For what happens behind the scenes, read
[How it works](how-it-works.md).

## Contents

- [Simple and Advanced](#simple-and-advanced)
- [Send a request](#send-a-request)
- [Header](#header)
- [Search](#search)
- [Org chart and cards](#org-chart-and-cards)
- [The numbers](#the-numbers-health-busy-success-context-cost)
- [Agent profile](#agent-profile)
- [Messages](#messages)
- [Updates and feed](#updates-and-feed)
- [Briefings](#briefings)
- [Questions panel](#questions-panel)
- [Inbox](#inbox)
- [Check-ins](#check-ins)
- [Kickoff questions](#kickoff-questions)
- [Plan approval](#plan-approval)
- [Roadmap approval](#roadmap-approval)
- [Tasks](#tasks)
- [Routines](#routines)
- [Webhooks](#webhooks)
- [Email inbox](#email-inbox)
- [Documents](#documents)
- [Files](#files)
- [Outputs](#outputs)
- [Shared facts](#shared-facts)
- [Playbook](#playbook)
- [Goals](#goals)
- [Evals](#evals)
- [Tables](#tables)
- [Guardrails](#guardrails)
- [Audit](#audit)
- [Insights](#insights)
- [Models and tiers](#models-and-tiers)
- [Ultra mode](#ultra-mode)
- [Import](#import)
- [Settings](#settings)
- [Business menu](#business-menu)
- [Phone](#phone)

## Simple and Advanced

Choose **Simple** or **Advanced** under **Settings**. Simple is the default. Your choice is saved.

| View | What you get |
| --- | --- |
| Simple | **Inbox**, **Messages**, **Tasks** and **Outputs**. Shorter cards, with **Show details** for the rest. |
| Advanced | Everything, including **Org chart**, **Documents**, **Files** and **More**. |

**More** holds Outputs, Goals, Tables, Shared facts, Playbook, Import, Insights, AI models, Audit and Evaluations.
In this page, **More →** and **Org chart** need Advanced view.

If a link takes you to an Advanced screen while in Simple, **Back to …** returns you.

## Send a request

1. Under **What should your team do?**, describe the result you want.
2. Pick a recipient under **Send to**.
3. Click **Send**, or press Ctrl+Enter (⌘+Enter on a Mac).

**View progress** then shows the tasks for your request. **Wide** makes the panel wider.

| Way to talk | Who gets it | Use it for |
| --- | --- | --- |
| Request to the Chief of Staff (default) | The Chief of Staff, who writes a clear brief and passes it on | New work |
| **Straight to** a top leader | That leader, usually the CEO | A brief you already wrote |
| **Direct order** | A leader lower down. Their top leader is told. | Urgent work for one team |
| [Message](#messages) | One person | A question or a small change |
| **🎯 Coach** | One person, from now on | Habits you want changed |

For something everyone should know, use [Shared facts](#shared-facts) or the [Playbook](#playbook).

When everything is done, a **Finished.** note shows the last report.

## Header

| Item | What it does |
| --- | --- |
| Business name **▾** | Opens the [business menu](#business-menu). A red dot means another business needs a look. |
| **Simple / Advanced** | Switches [view](#simple-and-advanced). |
| **Needs you** | Simple view: suggested facts or lessons waiting for approval. |
| **Ultra** | Turns on [Ultra mode](#ultra-mode). |
| **All businesses** | Every business in one list: what it does, what waits for you, tokens today, Ultra and Pause. **Pause all** stops every business, and **Resume all** starts them again, except the ones you had paused yourself. **Manager** reports across all businesses and is off until you turn it on. You can talk to it at any time: ask how things stand, or say what you want done and press the button it gives you. |
| **Text you haven't sent** | Saved on this computer while you type, and back in its box after a restart. It goes once you send or empty it, or after 30 days. Text with a password or key in it isn't saved. |
| **Scratch cleanup** | Once a day, the scratch of tasks that ended more than three days ago is deleted for good. What open work still mentions stays. |
| **⏸ Pause** | Stops everyone in this business until you unpause. You can still send messages. Its open questions are hidden, with no notifications for them, until you unpause; they're kept. |
| **Search everything** | See [Search](#search). |
| Bell | Past notifications. The number is unread ones. |
| **🔔 Notify me** | In the bell. Alerts on this computer or phone. See [Notifications](phone.md#notifications). |
| **⚙ Settings** | Opens [Settings](#settings). |
| **⏻ Quit** | Saves and closes Workforce, plus Ollama and ComfyUI on this computer. |
| **● live** | Connection to Workforce. |
| **demo mode** | Scripted agents, no keys or GPU needed. |

Advanced view also shows these. Simple view shows most of them only when something needs your attention.

| Item | What it does |
| --- | --- |
| **Staff**, **Working**, **Waiting**, **Stuck**, **Fired**, **Tokens** | Counts for this business. |
| **Claude Code $** | List-price cost so far. |
| **Goals: 2/5 met** | Opens [Goals](#goals). Also says how many are late. |
| **Claude today** | Claude tokens used today, all businesses. Click to set the daily budget and this business's budget. |
| **Plan 5h N%** | Your Claude subscription use. Click to set when to switch to Local. |
| **ChatGPT 5h N%** | Your ChatGPT plan use, when GPT is on. |
| **Auto / Local / Cloud ⚡** | Which brains staff use. See [Brain modes](brains-and-tokens.md#brain-modes-local-cloud-or-let-the-company-decide). |
| **+ New division** | Hires a new top-level leader. |
| Compute strip | One chip per GPU machine, under the tabs. Red means down. **Reserve GPU…** keeps the card free for you. |

Budgets: [how they work](how-it-works.md#budgets). GPU: [reserving it](how-it-works.md#reserving-the-gpu).

## Search

Type in **Search everything**, or press **/** or **Ctrl+K**.

- Finds tasks, files, outputs, requests, questions, feed lines, shared facts, lessons, table rows and staff.
- Every word you type must match. Click a result to open it.
- **↑/↓** move, **Enter** opens, **Esc** clears.
- With several businesses, tick **All businesses**.
- Keys and passwords are hidden from results.

## Org chart and cards

Advanced view. The Chief of Staff sits to the left. Everyone else hangs under their boss. Leaders below the top have
a box for their team. Workers who report to the top leader are the **Core team**.

A worker can have an **assistant**: another worker who helps them without becoming a manager. Ask a leader, or pick
**(as their assistant)** when you hire or move someone. The card says **assists** and a name.

| Control | What it does |
| --- | --- |
| **Colour by** | Status, Health, Utilization, Success rate or Token cost. A legend explains the colors. |
| **−**, **+**, percentage, **Fit** | Zoom. Ctrl+wheel and pinch work too. Drag empty space to move. |
| **Metrics** | Shows the [numbers](#the-numbers-health-busy-success-context-cost) on every card. |
| **Expand all**, **Hide workers** | Open every team, or show only leaders. |
| **▾** on a leader | Folds that team. |
| **Former staff (N)** | Who was fired, why, and by whom. |

A card shows the name, title, model, current activity and task. Click the model to change it. **⚠** means stuck.
A **PIP** badge means an [improvement plan](how-it-works.md#improvement-plans). **🔎** names are temporary research
helpers. Click a card to open the [profile](#agent-profile).

## The numbers: health, busy, success, context, cost

Turn on **Metrics** to see them on cards. Profiles show them too.

| Number | Meaning |
| --- | --- |
| **♥ Health** (0–100) | 75+ healthy, 50–74 watch, under 50 at risk. |
| **⚡ Busy** | Share of the last 10 minutes spent thinking, acting or blocked. |
| **✓ Success** | Done ÷ (done + failed). 90%+ green, 70–89% amber, under 70% red. |
| **⏱ Avg task** | Average time from created to done, last 30 tasks. |
| **Done/hr** | Tasks a team finished in the last hour. |
| **Context bar** | How full the agent's memory window is. Amber from 70%, red from 90%. |
| **Tokens** | Everything used since hired. It is not context. |
| **Cost** | Claude list price. On a subscription it is only an estimate. |

Health starts at 100 and drops:

| Cause | Points |
| --- | --- |
| Stuck now | 40 |
| In error | 50 |
| Failure rate | rate × 60 |
| Each earlier time stuck | 8, up to 30 |
| More than 3 tasks queued | 10 |

Team health is the members' average, minus 10 per stuck member. Company health is the staff average, minus 5 per
stuck agent. Waiting on Ollama, ComfyUI or a Claude limit does not count against anyone.

## Agent profile

Click a card. Close with **×** or Esc.

| Button | For | What it does |
| --- | --- | --- |
| **⏸ Pause / ▶ Resume** | All | Holds or restarts this person. |
| **↻ Retry** | Agents in error | Clears the error and tries again. |
| **✉ Message** | All | Opens a [conversation](#messages). |
| **＋ Assign task** | Workers | Gives a task, with optional [done checks](#done-checks). |
| **➜ Give directive** | Leaders | Sends work straight to them. |
| **+ Hire report** | Leaders | Hires under them. |
| **⧉ Insert layer above team** | Leaders | Adds a leader between them and chosen reports. |
| **Budget** | All | Token and dollar cap for them and their team. Alert at 80%, pause at 100%. |
| **⇧ Promote** | Workers with no open tasks | Makes them a leader. |
| **🎯 Coach** | All | Edits standing instructions, up to 2,500 characters. |
| **Change model** | All | Picks a model for this person. |
| **⟳ Fresh context** | Workers | Restarts the current task from handoff notes. |
| **⇄ Move** | All | Moves them and their team. |
| **♻ Fire & replace** | All | The replacement inherits work, notes and budget. |
| **✕ Fire** | All | No replacement. A leader's team moves up. |

The profile also shows:

- **Model**, with **Details** and **Change default tier**.
- Charter or specialty, activity, record, context, tokens, budget and hire date.
- Performance numbers, and any improvement plan.
- Coaching notes, open tasks and task history.
- Leaders: delegated work, **Notebook** (their memory) and last turn.
- A live activity log.

## Messages

Talk with one person at a time. Enter sends, Shift+Enter adds a line.

- They answer right there, even while busy.
- A question starts no work. If you ask for work, a dashed line says what happened to it.
- **Give as work** hands your message over as a task.
- A chat cannot approve anything. Use the buttons on the card.
- Paused staff get your message when resumed.
- Your answers and follow-up questions on cards appear here too.

To have work tracked from the start, [send a request](#send-a-request) instead.

## Updates and feed

The feed lists requests, briefs, reports, questions, alerts, staff changes and new lessons.

- Filter with **Updates**, **Staff & alerts** or **All**.
- Click a line to expand it.
- **tasks** opens the [task tree](#directive-task-tree).
- **+ Save fact** turns a line into a [shared fact](#shared-facts).
- Drag the divider above the feed to resize it.

## Briefings

A short update: **Done**, **Now** and **Next**. It may add **Waiting on you** and **Look at** (new files).

- Arrives every 2 hours while there is work. The first comes after 20 minutes.
- **Brief me now** writes one at once.
- Change the interval in the [business menu](#business-menu): off, hourly, 2 hours, 4 hours or daily.

## Questions panel

Click **Questions for you**. Only open questions are listed.

Each card shows who asked, the question, any pictures, one-tap choices and an answer box.

| Button | What it does |
| --- | --- |
| A choice | Answers in one tap. |
| **Answer** | Sends what you typed. |
| **Ask** | Sends your own question back. The card stays open. |
| **Explain this** | Asks for plain words. The card stays open. |

If your answer reads like a question, you're asked which you meant. After you answer, a receipt appears with
**View answer**.

**Picture viewer.** Click a thumbnail. Click to zoom, **+**/**−** to zoom further, **0** to reset. Arrows or swipe to
page. Esc closes. It also has **Show in folder**, **Copy path** and **Open full size**.

**File links.** File paths in questions and updates are clickable.

## Inbox

Open questions from every business, grouped by business. Check the business and sender before answering.

- A question with several decisions becomes a form. **Send these answers** sends it.
- Words typed in the box go along with your picks.
- Your words always count. The asker replies with what they understood.
- **✓ Accept recommended** shows every answer first, then sends them. It skips questions with no single
  recommendation. It also skips Workforce's own questions, such as budgets and approvals.
- **Review skipped** lists what was left out and why. Those still need you.
- Open questions are newest first within each business. The business with the newest question appears first. Follow-ups keep the original question time.
- **Skip this question** appears in Inbox, the Questions for you panel and the side list when allowed.
  Read the effect before confirming. Skip never sends typed text. A successful skip clears the draft.
  Skipping a plan leaves it unapproved, a proposal is declined and a gated action is refused. Budget stops require a decision.
  Old or repeated questions are dimmed.
- **Open in …** jumps to that business.
- **Answered** shows past decisions. You can search them.

This is not the [Email inbox](#email-inbox).

## Check-ins

The team researches, then asks you to choose a direction: audience, look, scope or what's next.

- One card, 1 to 4 choices, each with 2 to 4 options and a recommendation.
- Tap choices, type codes such as "1B 2A", use your own words, or say "go with your picks".
- A new business starts with one. Until you choose, only research goes out.
- Your choice normally starts the work, unless a plan approval is also required.
- Later check-ins come after about 12 finished tasks (`limits.check_in_every`; `0` turns them off).
- Your choices are saved in [Shared facts](#shared-facts).

## Kickoff questions

Off unless you set `limits.kickoff_questions: true`. A new business then asks 4 to 6 quick questions before any
research. Answer the form, type codes, use your own words or say "go with your picks". Unanswered items use the
recommended choice. Tick **Skip the options, just start** when creating a business to skip this and the first
check-in.

## Plan approval

Tick **Ask for my approval before starting** when you send a request. Long requests (over 400 characters) ask by
default.

The plan lists the steps, a risk and a cost estimate.

| Button | Result |
| --- | --- |
| **Approve plan** | Work goes out. |
| **Request changes** | Say what to change. A new version comes back. |
| **Stop request** | The request closes. |

While you decide, building waits. The team can have up to three read-only research tasks open for that request.
Settings: [how plan approval works](how-it-works.md#plan-approval).

## Roadmap approval

A roadmap or business plan file sets out the larger work. It, and every real change to it, needs your yes. New
building waits. Research, drafting and work already under way carry on.

| First version | Revision | Result |
| --- | --- | --- |
| **Approve roadmap** | **Approve these changes** | Work goes out. |
| **Request changes** | **Request changes** | The team rewrites it. |
| **Stop this work** | **Keep the old version** | Stops the work, or restores the approved file. |

A revision card lists each change as Before and After, Added, Removed or Moved. Your buttons apply to the whole
revision.

To review an existing one, open it in [Files](#files) and click **Ask me to approve**. To turn this off, set
`limits.roadmap_approval: false` and restart.

## Tasks

Columns: Unassigned, Queued, In progress, Blocked, Done, Failed or cancelled.

- Blocked means a service or limit is in the way. It retries by itself.
- Click a card for the brief, result, handoff notes and which request it serves.
- **Cancel task** asks why, then stops it.
- A **research 7/12** chip means many items researched in parallel. Open it to see each one.

### Done checks

Rules a task must pass before it counts as done. If a check fails, the worker tries again, up to 2 times. Then it
fails to their leader. Add them with **＋ Assign task**, one per line:

| Check | Passes when |
| --- | --- |
| `exists site/index.html` | The file or folder exists. |
| `glob art/batch3/*.png 18` | At least 18 files match. |
| `image_min art/batch3/*.png 2400x3000` | Every match is at least that size. |
| `pdf_pages_min book/book.pdf 30` | The PDF has at least 30 pages. |
| `text_contains README.md ## Install` | The file contains that text. |

### Directive task tree

Shows one request: what you asked, its plan, tokens spent, and every task nested by who handed it to whom. Open it
from a feed line, a task card, **Insights** or **Audit**.

## Routines

A task that repeats on a schedule. It sits at the top of **Tasks**. Leaders can set them up too. In Simple view the
section is hidden until a routine exists.

1. Click **+ Add routine**.
2. Give a title, person, schedule and instructions.
3. Click **Run now** to try it.

| Schedule | Runs |
| --- | --- |
| `daily 09:00` | Every day |
| `weekdays 08:30` | Monday to Friday |
| `weekly mon 10:00` | Once a week |
| `every 4 hours`, `every 30 minutes` | At that interval (15 minutes minimum) |
| `manual` | Only by **Run now** or webhook |

Untick **on** to pause, **×** to delete. A run is skipped if the last one is still open or the person is paused.
Missed runs are not made up.

## Webhooks

Let another service start a routine.

1. On the routine, click **Enable webhook**.
2. Click **Copy URL**. The full URL is shown only once.
3. Paste it into the other service.

Treat the URL like a password. **Webhook…** makes a new URL, turns it off, or queues calls instead of skipping them.
Your computer must be reachable from the service. See [Security](security.md#webhooks-and-the-email-inbox).

## Email inbox

Turns new mail into tasks. Open **Tasks → Routines → Email inbox** (Advanced view if you have no routines yet).

1. Enter the IMAP server, account, folder and password. Use an app password where your provider offers one.
2. Choose who handles mail.

Unread mail is checked every 2 minutes and marked read once its task exists. Replies are never sent by themselves.
You choose **Send**, **Edit** or **Don't send**. Without an SMTP server, approved replies are saved to `outbox/`.
Clear the IMAP server to stop.

## Documents

Advanced view. Plans, pitches, design, art and reports from your team.

- **Needs your review** lists what is waiting.
- Open one to **Comment**, **Ask for a change** or **Approve**.
- Select text, then **Quote selection**, to point at a passage.
- **What changed since you last read it** shows the differences.
- Some are answered on their question card: **Review on card**.

## Files

Advanced view. The business's folder.

| Where | Buttons |
| --- | --- |
| Folder | **Upload** (or drop files), **New folder**, **New file**, **Zip**, **Deleted**, **Copy path**, **↻** |
| File | **Download**, **Edit**, **Earlier versions**, **Rename**, **Move**, **Copy path**, **Delete** |
| Roadmap file | **Ask me to approve** |

- **Earlier versions**: pick one, then **Put back** or **Download version**.
- **Deleted** keeps items for 30 days, with **Restore**.
- **Show in folder** and **Open folder** appear only on the computer running Workforce.
- Drag a file onto a folder to move it.

## Outputs

Everything your team made with Workforce, newest first. Nothing here waits for you.

- Open a picture, page, PDF or document to preview it.
- **Approve**: marks it final.
- **Ask for changes**: your words go back to whoever made it.
- **Set aside**: parks an option you didn't pick. **Put back** restores it.
- Filter by status, person, task or **Images only**.
- **⚠** means a [guardrail](#guardrails) found something.

## Shared facts

**More → Shared facts**. Short facts that everyone in this business reads before working.

- **Add a fact**: pick a topic and write up to 300 characters.
- **Pin** keeps it at the top. **Edit** and **Delete** change it.
- Staff can suggest facts. Nobody sees one until you click **Approve**. **Reject** deletes it.
- **Replaces: …** on a suggestion means approving also removes those facts.

It fills by itself, without questions to you:

- What you choose on a question with options is saved as a fact.
- The team may save a short request or answer you wrote. It's your whole message, starting with "The boss said".
- If you never said what the business makes or who it's for, the team writes down its best guess, marked **Team's
  assumption**. Anything you say wins over it. **Edit** makes it your own fact; **Delete** removes it, and the team doesn't
  guess that again.

What mentions a password or a login is never saved like this, and neither is a line from a chat.

Everything else the team suggests still waits for your **Approve**.

## Playbook

**More → Playbook**. Lessons about how to work.

- **Add a lesson**: a topic, the text and optional trigger words.
- **Edit**, **Edit triggers**, **Retire**.
- **History** shows every version, with **Revert** and **Pin**. Pinned lessons are never auto-edited.
- Each agent gets at most 8 relevant lessons per task.

**Lessons for all businesses.** **Share** on a lesson gives it to every business. Staff can suggest one; it waits for
**Approve** or **No thanks**. **Stop sharing** takes it back.

**Memory clean-up.** When the graphics card is idle, a free local model merges duplicate lessons and shortens long
notebooks. Needs Ollama. **Clean up now** runs it at once. **Undo last clean-up** reverses it.

## Goals

**More → Goals**. Measurable targets, such as "10 sales in January".

- **+ Add goal**: what, how measured, target, progress, due date, owner.
- **Update**, **Mark met**, **Reopen**, **Edit**, **Delete**.
- Overdue goals turn red.
- Leaders see them and report progress. They can only suggest new ones; you decide.

## Evals

**More → Evaluations**. Saved test cases you rerun to see whether a change helps or hurts.

1. **+ New eval set**: name, job title and target.
2. **+ Add case** or **+ From a finished task**. Choose a check: contains, doesn't contain, regex, word limit, JSON
   keys, or judged by a model.
3. Click **Run**. **Cancel run** stops it.

Run history shows pass rate, change since last time and new failures. Claude runs count against your budgets.
Leaders can suggest cases.

## Tables

**More → Tables**. Records such as orders or leads that you and the team both update.

- **+ New table**: one column per line as `name:type`. Types: `text`, `number`, `date`, `bool`,
  `choice(a|b|c)`, `link`.
- Click a cell to edit, a header to sort. **Filter rows…** narrows the list.
- **+ Add row**, **+ Column**, **Rename**, **Delete table**.
- **Import CSV** previews before adding. **Export CSV** downloads everything.
- Add `:private` to hide a column from workers. Leaders still see it. Do not store passwords or card numbers.

Details: [Records tables](how-it-works.md#records-tables).

## Guardrails

At the bottom of **Shared facts**. Checks customer-facing files (site, shop, listings, web pages) for trademarks and
brands, unproven or medical claims, personal data and leftover placeholders.

- **Warn** tells the writer. **Block** refuses the save.
- Switch each rule on or off, **Add a rule**, or list allowed words.
- **Try some text** checks text before anyone writes it.
- A leader can ask you for an exception: **Allow** or **Keep blocked**.

Rules can miss things or flag innocent text. Read the file yourself before you publish.

## Audit

**More → Audit**. Who did what: hires, firings, coaching, model changes, requests, answers, budgets, tables and more.
Filter by person or action. **⬇ CSV** downloads it.

## Insights

**More → Insights**.

| Section | Shows |
| --- | --- |
| Tiles | Company health, staff, busy, success, open tasks, stuck, Claude today, local share |
| **Departments** | Numbers per team. Click a column to sort, a row to open the leader. |
| **Directives** | Progress on each request. |
| Top performers, Needs attention | Who is doing best and worst. |
| **Tiers** | Use and success per tier. |
| **Model advisor** | Type a job, click **Ask**, get a local and a Claude suggestion. |

## Models and tiers

A **tier** is a role's level. It sets the default model.

| Tiers | Used for |
| --- | --- |
| `executive`, `manager`, `local_lead`, `gpt_lead` | Leaders |
| `senior`, `junior`, `local`, `gpt_senior` | Workers |
| `coder`, `openclaw`, `hermes`, `gpt_coder` | Workers that run an agent program |

Three ways to change what someone runs on:

1. Click the model name on their card, or **Change model** on their profile. **Use default** returns to the tier's model.
2. Tell the Chief of Staff, for example "give the designer Haiku" or "put everyone on Claude on Opus". It reports who
   changed, from what to what.
3. Use **Change default tier** under **Model → Details** to change their level.

**More → AI models** shows what each role runs and whether a newer model is out. **Switch**, **Not now**, **Go back**
and **Check now** are there. Nothing switches by itself.

More: [Brains and tokens](brains-and-tokens.md).

## Memory

Work starts only when the computer has room for it. Nothing to set up.

- 3 GB stays free for your own programs. On Windows the last tenth of what it can promise stays free too, because below that it
  makes its page file bigger. What it added isn't counted as room for more work: the size from a calm moment is the most that
  counts, until the computer restarts.
- A card job too big to fit beside your own programs still goes, alone, after ten minutes with 3 GB of room. One that would fit
  once engineers are done goes after half an hour at the latest. Windows may make its page file bigger for it.
- Engineers leave some room for moments when their commands take more. If several peak together, the page file can still grow
  by a GB or two. A job on the card whose size isn't known yet keeps 1.5 GB more free.
- An engineer's program counts as 0.5 GB and a job on the graphics card as 6 GB, until ten runs have shown what they really take.
- A job on the graphics card that waits for memory leaves the card to others. What ComfyUI still has loaded counts as room for it.
- When there is no room, new engineers and big jobs wait in line. Their card says **Waiting until the computer has enough
  free memory**, and the **Compute** line shows how many wait. They go on by themselves. Closing big programs helps.
- While engineers wait, a model that ComfyUI or Ollama hasn't used for five minutes is unloaded if that lets one start, at most
  every half hour.
- Engineers and long jobs take turns. When engineers have waited five minutes, the next job or picture on the card lets up to three
  start first. A card job that waits for memory gets what comes free before new engineers, for 20 minutes at a time.
- What already runs is never stopped for this. Staff who only use a cloud model as their brain keep working.
- An engineer can still start a big program without announcing it. The free 3 GB is there for that.
- On a Mac, work waits when macOS itself reports that memory is critically low.

## Ultra mode

To switch it off everywhere at once, click **Ultra**, then **Turn Ultra off in every business**. The business menu has the same button.

The **Ultra** button lets one business use more tokens for stronger models, more parallel work and extra checks. It asks
you to confirm and stays on until you turn it off. Budgets, approvals and plans still apply.

- **Stronger models.** Staff on Haiku use Sonnet and staff on Sonnet use Opus. Opus stays Opus. Staff on local models move
  to Claude when you're signed in with a Claude plan. The lighter GPT staff use the GPT lead's model and think harder.
- A model you picked for someone yourself stays.
- When the stronger model reaches its own limit, staff go back to their usual one. The card shows what each person runs on.

On **Automatic**, Ultra uses most of each 5-hour session of your Claude plan, keeps some for normal work and your own chats,
and rests when the week's limit is used too early. [How it shares the plan out](brains-and-tokens.md#ultra-mode).

It does nothing in Local mode. **Ultra (resting)** means your Claude plan is nearly used up or a budget is spent.
The reason is shown beside it.

## Import

**More → Import**. Bring in earlier work.

| Source | What you can do |
| --- | --- |
| Claude Code sessions | **Continue as a task**, **Lessons…**, **Copy transcript**, **Start a business** |
| Nimbalyst share links | **Preview**, then the same |
| claude.ai exports | **Upload export**, then **Copy to workspace**, **Lessons…** or **Start a business** |

See [Importing earlier work](importing.md).

## Settings

**⚙ Settings** in the header.

**Where your businesses are saved** is at the top. It shows the folder, its size and the free space. To move it:

1. Click **Change folder**, pick a drive or type a folder, then **Check folder**.
2. Click **Start copying**. Staff keep working while it copies.
3. Click **Restart to finish**. The last changes are copied and checked, then the new folder is used.

The old copy stays until you click **Delete old copy**, and a link is left where the folder was, so old paths still work.
You can move back the same way. exFAT and FAT32 drives are refused, and so are network folders and, on Windows, network
and removable drives. If a move fails, the old folder stays in use. If the drive is missing when Workforce starts, it
says so and doesn't open.

**How Workforce works for you** holds everyday choices. Each saves as soon as you change it; some take effect after a
restart.

| Group | Choices |
| --- | --- |
| What staff ask you | How often they bring you choices, which plans you approve, whether you approve the roadmap. |
| Staff | Web access, people's names for new staff, GPT engineers carrying on after a restart. |
| Your phone | Quiet hours for notifications. |
| Backups | How often to back up, how many copies to keep. |
| This computer | Start at sign-in, stay awake, close Ollama and ComfyUI with Workforce. |

Most are saved in `preferences.yaml`, next to `config.yaml`, and win over it. The two backup choices are saved with your
backup folder, and start at sign-in is a start-up file on the computer.

The rest of the page is in sections that fold out:

| Section | What you do there |
| --- | --- |
| Agents and models | Install or update agent programs, sign in with ChatGPT, download local models, switch on YouTube and news feeds. |
| Claude API key | Optional. Without it, use a signed-in Claude Code or local models. |
| Computers and graphics cards | Start and test Ollama and ComfyUI. |
| Phone and remote access | Set a password, turn on access, sign out all devices. |
| [Approvals](#approvals) | Choose what must wait for your yes. |
| Backups | Choose a folder, back up now, restore. |
| Advanced settings | Edit and check `config.yaml`. Restart to apply. |

Guides: [installing](installing.md), [GPUs](gpu-and-images.md), [phone](phone.md).

**YouTube and news feeds** (under Agents and models) is off by default. On, workers can search YouTube, read what is said
in a video and read RSS feeds. It never uses logins, cookies or accounts. YouTube needs Agent Reach: press **Install**.
[What it does and doesn't do](how-it-works.md#extra-sources-youtube-and-news-feeds).

Backups are off until you choose a folder, ideally on another drive; then each business that changed is copied
there once a day, and the newest 7 copies are kept (you can make it once a week, or keep more or fewer). Restoring makes a new, paused business, with its email turned
off, and leaves the others alone. Keys and passwords saved in Workforce, and private table columns, are left out.
Anything typed into a business's own files is copied, so keep the backup folder private. Files the history skips
(over 50 MB, or listed in the business's `.gitignore`) are not copied; Settings says how many.

### Approvals

Off by default. You can gate: shell commands, cancelling tasks or routines, sending data to websites (no tool does
this yet), hiring, firing, and paid Claude tiers.

A gated action shows a question with **Approve**, **Deny** and **Approve always** (that exact action, this business).
No answer within 15 minutes means it does not run. If shell is gated, Claude Code workers get no shell.

## Business menu

Click the business name.

| Item | What it does |
| --- | --- |
| A business | Switches to it. |
| **⏸ Pause / ▶ Unpause** | Stops or restarts everyone in it. |
| **+ New business** | A separate company with its own staff and folder. |
| **New business from template…** | Starts from a template `.zip`. Everyone starts paused. |
| **Briefings from …** | Sets how often [briefings](#briefings) come. |
| **Rename** | Renames it. |
| **Export … as template** | Downloads staff setup, notes, budgets, routines, lessons and goals. Workspace files are optional. |
| **Archive** | Stops staff and keeps files. |
| **Restore**, **Delete** | On archived ones. Delete removes files for good. |

Businesses run side by side and share your GPUs and Claude budget.
See [Running several businesses](how-it-works.md#running-several-businesses).

## Phone

Narrow screens get a bottom bar. Simple view has **Updates**, **Inbox**, **Tasks**, **Messages** and **Outputs**.
Tap **Updates** to send a request. Advanced view has **Docs**, **Org** and **More** instead of **Outputs**.

See [Use Workforce on your phone](phone.md).
