# The dashboard

Open it at http://127.0.0.1:8765, or in the desktop window. On a phone it switches to a phone layout; see
[Using Workforce from your phone](phone.md).

## Layout

- **Header:**
  - the business menu at the top left (see [Running several businesses](how-it-works.md#running-several-businesses))
  - staff, working, waiting, stuck and fired counts
  - tokens and Claude Code cost
  - questions waiting for you
  - the brain mode switch and the Claude usage meter (see [Brains and tokens](brains-and-tokens.md))
  - **⏻ Quit** (see [Stopping Workforce](installing.md#stopping-workforce))
  - GPU machine status, and who holds each card that Ollama and ComfyUI share
  - **+ New division**, to hire a top-level leader
- **Org chart:** a collapsible tree of any depth. Each card shows status, tier and brain, current activity and task, progress, a thin context bar (how full its context window is; amber from 70%, red from 90%), tokens, and time since last activity. Stuck cards pulse red. Fired agents are listed under *Former staff*.
- **Agent drawer** (click a card): live activity log, assignments, notebook and task history. Actions:
  - pause/resume, message
  - give a directive (leaders only), hire report, insert a layer above the team, budget
  - move, promote
  - ⟳ Fresh context (workers): restart the current task with handoff notes instead of the long conversation
  - fire, or fire & replace with a choice of tier
- **Messages:** talk with one person at a time; they answer there, and work you ask for goes on their list (see [Messages](features.md#messages))
- **Tasks:** a board with columns Unassigned, Queued, In progress, **Blocked (not their fault)** (waiting on Ollama, ComfyUI or the Claude limit; retried by itself), Done, and Failed / cancelled. Click a task to see its brief, result and handoff notes, or cancel it.
- **Files:** manage the company workspace:
  - browse folders, preview text and images (ComfyUI output)
  - upload with the Upload button or by dropping files onto the list; download files, or any folder as a zip
  - new folder, new file, rename, move (or drag a file onto a folder), and edit text files in place
  - delete to *Deleted*, where items can be restored for 30 days
  - *Show in folder* opens File Explorer at that file (on the PC running Workforce); *Copy path* copies the full path of a file or of the folder you're in
- **Right panel:**
  - the directive box, with a choice of target (the Chief of Staff by default, the CEO, or a direct order to any leader)
  - questions for you at the top, newest first: who asked and when, the question in bold, the details folded to three lines (Show more), one-tap buttons when it offers A/B/C options or a "reply approve all", and an answer box. The feed is one line per item (time, who, a coloured icon for the kind), click to expand. The directive box sends to the Chief of Staff by default ("Send to Zoe"). "⇔ Wide" widens the panel; it's remembered
  - the red "Questions for you" bubble in the header (and the count on the phone's Talk button) opens a panel with only
    the open questions, from any tab: one card each, with the answer box and one-tap buttons. Answered cards drop out as
    you go. If other businesses have questions too, a link there switches to them. Close it with ×, Esc or Back
  - the feed of directives, reports, [briefings](features.md#briefings), alerts and HR events, with filters and **Brief me now**

## Seeing what's going on

- **Org chart.** Choose what the card colours show with *Colour by*: status, health, utilization, success rate or cost. Every card
  shows a health score, how busy the agent is, and its success rate. Leader cards also roll up their department: staff,
  busy %, success %, open work, stuck count.
- **Insights tab.** Company KPIs, and a sortable departments table: health, utilization, success, throughput per hour,
  paid vs local tokens, stuck count. Also directive progress bars, tier economics, an agent leaderboard, and the brain advisor.
- **Feed.** Briefs, reports, alerts and HR events, with filters.
