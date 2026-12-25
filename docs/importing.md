# Importing earlier work

The **Import** tab brings earlier work into the company: Claude Code sessions, Nimbalyst share links and claude.ai
conversations.

- [Importing Claude Code, Nimbalyst and claude.ai sessions](#importing-claude-code-nimbalyst-and-claudeai-sessions)
- [Start a business from a session](#start-a-business-from-a-session)
- [Nimbalyst?](#nimbalyst)

## Importing Claude Code, Nimbalyst and claude.ai sessions

- **Claude Code sessions** are read from the transcripts Claude Code saves on the computer running Workforce
  (`~/.claude/projects`, or `%USERPROFILE%\.claude\projects` on Windows; `CLAUDE_CONFIG_DIR` moves it). Nimbalyst runs
  Claude Code underneath, so Claude sessions started in Nimbalyst appear in the same list (Nimbalyst's own board data isn't imported).
  Sessions are grouped by project folder, newest first, with a search box. For each one:
  - **Continue as a task** sends it to the company as a directive: the original goal, where it left off, the files it
    touched and the project folder. It includes a `[resume-claude-session: <id> cwd: <folder>]` line. A Claude Code (coder)
    worker whose task carries that line runs `claude --resume <id>` in that folder, so it continues the exact session with
    its history. Only the first coding task of that directive resumes it. A restarted task starts a fresh session in the
    same folder.
  - **Lessons…** suggests lessons from the corrections you made in the session (and how it ended). Tick and edit them, then
    save them to the playbook.
  - **Copy transcript** saves a readable Markdown copy under `imports/claude-code/` in the workspace.
- **Nimbalyst share links:** paste a link from Nimbalyst's Share menu
  (`https://share.nimbalyst.com/share/…#key=…`) and choose **Preview**. Nimbalyst encrypts a share on the sharer's
  computer, and the `#key=…` part of the link is the key. Workforce downloads the encrypted share from Nimbalyst and
  decrypts it on the computer running Workforce. The key is never sent to Nimbalyst or anywhere else, and Workforce
  doesn't log or save it; only the share id is kept. A shared session (or file) offers the same actions as a local
  session: **Continue as a task** (with the transcript copied to `imports/nimbalyst-share/`; it can't be resumed with
  `claude --resume`, since the session isn't on this computer), **Lessons…**, **Save transcript** and **Start a business**.
  This needs Workforce to reach `share.nimbalyst.com`. Deleted or expired shares, and a link copied without its key, get a
  plain error.
- **claude.ai conversations:** on claude.ai, open Settings, then Privacy, and choose Export data. Upload the `.zip` you're
  emailed, or the `conversations.json` inside it (up to 300 MB). For each conversation you can choose **Copy to
  workspace** (saved in `imports/claude-ai/`), **Lessons…** or **Start a business**.

Keys are redacted from what is shown or saved. Session ids are checked before any file is read, and session transcripts
are only opened from inside the Claude projects folder.

## Start a business from a session

Every Claude Code session, Nimbalyst share and claude.ai conversation on the Import tab has a
**Start a business** button. Workforce creates a new business, copies the full (redacted) transcript into its
`imports/` folder, and briefs its Chief of Staff to turn it into a plan that fits Workforce:

- `BUSINESS_PLAN.md`: the goal and offer, 30- and 90-day targets, risks and a cheap first test, and what it needs from
  you (money, accounts, decisions)
- an org design: departments, leaders, teams and each role's tier, checked against what's installed
  (`recommend_brains`) and within your hiring limits and Claude budget
- a phased roadmap with first tasks per department

By default the business reports the plan and waits for your approval before hiring beyond its CEO and Chief of
Staff; choose *Start working right away* to skip that. For a Claude Code session, the brief also carries the resume
line, so the original coding work can continue as part of the plan.

## Nimbalyst?

Nimbalyst is a desktop app for running and steering Claude Code and Codex sessions side by side. It complements Workforce rather than replacing it: it's a cockpit for a human, not an orchestrator where agents hire and manage agents. Open the company workspace folder in it to read, edit and review what your agents produce.
