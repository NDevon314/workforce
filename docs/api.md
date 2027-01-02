# HTTP API

The dashboard talks to Workforce over this HTTP API, on the same port (8765 by default). This page lists every route.

- **Signing in.** Requests from the computer running Workforce need none. Other devices must sign in first; see
  [Security](security.md). Open without sign-in: `/login`, `/api/auth/login`, `/api/auth/status`, `/static/`,
  `/manifest.webmanifest`, `/sw.js` and `POST /hooks/{routine_id}`.
- **Which business.** Send `X-Company: <id>` or `?company=<id>`. Without it you get the default business. An archived or
  unknown id gets a 409 with `code: "unknown_company"` (except under `/api/companies`).
- **Errors.** `{"detail": "..."}` with a 4xx status. A few setup routes answer 200 with `{ok: false, error}`.
- **Other websites.** Every request that changes something, and the live connection, is refused when it comes from another website (403).

Topics: [Live state](#live-state-and-settings), [Businesses](#businesses), [Staff](#staff),
[Work and messages](#work-and-messages), [Questions](#questions-and-decisions), [Briefings and notifications](#briefings-and-notifications),
[Routines and triggers](#routines-webhooks-and-email), [Knowledge](#brain-goals-lessons-and-memory), [Files](#files-documents-and-outputs),
[Tables](#tables), [Eval sets](#eval-sets), [Search and audit](#search-and-audit), [Guardrails](#guardrails),
[Import](#import), [Setup](#setup-and-installs), [Models](#model-updates), [Remote access](#sign-in-and-remote-access).

## Live state and settings

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/state` | full snapshot |
| WS | `/ws` | snapshot, then batched live events |
| GET | `/api/metrics` | agent, department, directive, tier and company metrics |
| POST | `/api/settings` | `{brain_mode?: auto/local/cloud, local_only?, ultra?, ultra_auto?, claude_daily_token_budget?, claude_plan_local_pct?}`; answers with the settings (below) |
| POST | `/api/budget` | `{tokens, cost_usd?, period?}`: the company budget (as for a team, under [Staff](#staff)) |
| GET | `/api/recommend?task=` | brain advisor: capacity, tier readiness, recommendations |
| POST | `/api/gpu/reserve` | `{minutes, why?}` holds local model and image jobs that long (0 ends it); see [Reserving the GPU](how-it-works.md#reserving-the-gpu) |
| POST | `/api/quit` | `{keep_helpers?}` saves everything and closes Workforce, and Ollama and ComfyUI unless `keep_helpers` |
| GET | `/api/whats-new` | `{version, unseen, entries: [{version, date, items}]}` from `CHANGELOG.md` |
| POST | `/api/whats-new/seen` | the owner has seen this version's news |
| GET | `/`, `/static/...`, `/sw.js`, `/manifest.webmanifest` | the dashboard's own files |
| GET | `/docs`, `/redoc`, `/openapi.json` | FastAPI's generated reference |

The settings (also `settings` in `/api/state`) include `ultra` (`{on, auto, resting, why}`) and the two plan meters,
`claude_plan` and `gpt_plan`: `{seen_at, status, windows: {five_hour, seven_day: {pct, resets_at}}}`. `pct` is null when
there is no current reading. `gpt_plan` also has `limited_until` (when the plan's limit stops stopping GPT, or 0) and
`on` (false while GPT is switched off or Codex is signed out), and `pace`: `{line, eased}`, the percentage of the week GPT may
have used by now and whether it's eased off, or null where no pace is kept.

## Businesses

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/companies` | `{current, companies, view, last_open}` |
| POST | `/api/companies` | `{name, brief?, skip_questions?}` starts a business; `skip_questions` skips the first questions |
| POST | `/api/companies/{cid}/opened` | open on this business next time |
| POST | `/api/companies/{cid}/rename` | `{name}` |
| POST | `/api/companies/{cid}/pause` · `/unpause` | stop or restart all its work; remembered across restarts |
| POST | `/api/companies/{cid}/archive` · `/restore` | close it, or bring it back (the only running business can't be archived) |
| POST | `/api/companies/{cid}/delete` | `{name}`: delete an archived business for good; `name` must match |
| POST | `/api/view` | `{view: "simple" or "advanced"}`: which dashboard view to remember |
| GET | `/api/companies/{cid}/export?include_files=1` | the business as a template `.zip` ([Company templates](#company-templates)) |
| POST | `/api/companies/import` | a new business from a template `.zip` |

## Staff

| Method | Path | Body / answer |
|---|---|---|
| POST | `/api/hire` | `{title, kind?: leader/worker, tier?, specialty?, name?, parent_id?, first_task?}` |
| POST | `/api/insert_layer` | `{over: [ids], title, specialty?, tier?}`: a new leader above those people |
| POST | `/api/agents/{id}/fire` | `{reason?, replace?, tier?}` |
| POST | `/api/agents/{id}/move` | `{new_parent_id}` (null = top level) |
| POST | `/api/agents/{id}/promote` | `{title, tier?}` |
| POST | `/api/agents/{id}/pause` · `/resume` | resume also retries an agent in error |
| POST | `/api/agents/{id}/restart` | `{reason?}`: restart the current task with fresh context and handoff notes (not a firing) |
| POST | `/api/agents/{id}/tier` | `{tier, reason?}`: change tier without firing |
| GET | `/api/agents/{id}/models` | `{choices: [{id, label, hint, selected}], current}` |
| POST | `/api/agents/{id}/model` | `{choice}`: a choice `id` from that list (`""` = the role's default). Answers with the agent |
| POST | `/api/agents/{id}/guidance` | `{text}` sets coaching notes |
| POST | `/api/agents/{id}/budget` | `{tokens, cost_usd?, period?: day/week/month/total}`: team budget (them and everyone below); blank tokens and cost removes it |
| GET | `/api/agents/{id}/log` | full activity log |

## Work and messages

| Method | Path | Body / answer |
|---|---|---|
| POST | `/api/directives` | `{text, to_id?, plan?}`; `plan: true` asks for [a plan first](#plan-approval). Returns the directive |
| GET | `/api/directives/{id}/tree` | every task done for a directive ([Directive task tree](#directive-task-tree)) |
| POST | `/api/agents/{id}/task` | `{title, instructions?, done_checks?}`: assign a task yourself; checks as a list or one per line |
| POST | `/api/tasks/{id}/cancel` | `{text}` (the reason) |
| GET | `/api/chats` | `{chats: [{agent_id, last, unread, read, typing, note, can_send}]}` ([Messages](features.md#messages)) |
| GET | `/api/chats/{agent_id}` | the same fields plus `msgs: [{id, by: boss/agent/workforce, text, ts, ...}]` |
| POST | `/api/chats/{agent_id}` | `{text}` writes to them; the answer arrives as a `chat` event on `/ws` |
| POST | `/api/chats/{agent_id}/read` | `{ts}` marks answers up to then as read |
| POST | `/api/chats/{agent_id}/work` | `{message_id}` hands one of your messages over as work |
| POST | `/api/agents/{id}/message` | `{text}`: a one-way note. The dashboard uses `/api/chats` |

## Questions and decisions

| Method | Path | Body / answer |
|---|---|---|
| POST | `/api/questions/{id}/answer` | `{answer, note?}` (`note`: up to 2,000 characters). Returns `receipt`, one line on what the answer did |
| GET | `/api/decisions` | open questions to you in every business ([Decision inbox](#decision-inbox)) |
| GET | `/api/decisions/history?business=&search=&offset=&limit=&qid=` | answered, cancelled and expired questions: `{count, questions}`; `limit` 30 by default, at most 100 |
| POST | `/api/decisions/accept_recommended` | answer several with the recommended option |
| POST | `/api/decisions/answer` | answer one |
| POST | `/api/decisions/ask_back` | ask about one without answering it |
| POST | `/api/decisions/dismiss` | withdraw one |

## Briefings and notifications

| Method | Path | Body / answer |
|---|---|---|
| POST | `/api/briefings` | `{every: off/1h/2h/4h/daily}`: how often this business briefs you |
| POST | `/api/briefings/now` | write a briefing now; returns the feed item (409 while one is being written) |
| GET | `/api/notifications?count=` | `{unread, items}` for every business; `count=true` gives the number only |
| POST | `/api/notifications` | `{text, company, view?}`: record a notice |
| POST | `/api/notifications/read` | `{through}`: mark notices up to that id as read |
| GET | `/api/push/status?device_id=` | `{available, devices, this_device, public_key or reason}` |
| POST | `/api/push/subscribe` | `{device_id, subscription, label?}`: save this device's Web Push subscription |
| POST | `/api/push/unsubscribe` | `{device_id}` or `{endpoint}` |
| POST | `/api/push/test` | `{device_id}`: send a test notification |

## Routines, webhooks and email

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/routines` | recurring tasks, plus example schedules |
| POST | `/api/routines` | `{title, brief, assignee_id, schedule}` (see below) |
| PATCH | `/api/routines/{id}` | `{enabled?, schedule?, title?, brief?, assignee_id?, hook_queue?}` |
| DELETE | `/api/routines/{id}` | delete it (tasks it gave out stay) |
| POST | `/api/routines/{id}/run` | give the task out now (refused while its last task is open or the assignee is paused) |
| POST | `/api/routines/{id}/webhook` | turn the webhook on or make a new token: `{path, token, header, routine}`. The token is shown only here |
| DELETE | `/api/routines/{id}/webhook` | turn the webhook off |
| POST | `/hooks/{routine_id}` | the webhook itself ([Webhooks](#webhooks)) |
| GET | `/api/inbox` | watched email inbox: settings and status. Says whether passwords are set, never what they are |
| POST | `/api/inbox` | `{imap?: {host, port, user, folder, handler_id}, smtp?: {host, port, security, user, from_addr}, imap_password?, smtp_password?}`. Passwords go to `secrets.env` only; an empty `host` turns that part off |
| POST | `/api/inbox/check` | check mail now: `{tasks: [ids], ...status}` |

Schedules: `daily 09:00`, `weekdays 08:30`, `weekly mon 10:00`, `every 4 hours`, `every 30 minutes`, or `manual`
(only Run now or its webhook).

## Brain, goals, lessons and memory

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/brain` | `{facts, categories, max_chars, in_prompts}` ([Brain](#brain)) |
| POST | `/api/brain` | `{text, category?, source?, pinned?}` adds a fact |
| PATCH | `/api/brain` | `{id, text?, category?, pinned?, approved?}`; `approved: true` lets a suggested fact into prompts |
| DELETE | `/api/brain?id=` | delete a fact or reject a suggestion |
| GET | `/api/goals` | `{goals, statuses, summary: {met, total, overdue}, in_prompts, today}` |
| POST | `/api/goals` | `{text, metric?, target?, current?, due?, owner_id?, notes?}`; no `target` makes a yes/no goal; `due` is `YYYY-MM-DD` |
| PATCH | `/api/goals` | `{id, text?, metric?, target?, current?, due?, status?: open/met/dropped, owner_id?, notes?}`; `target: null` makes it yes/no, `""` clears `due` or `owner_id` |
| POST | `/api/goals/progress` | `{id, current?, status?, note?}`; reaching the target marks it met |
| DELETE | `/api/goals?id=` | delete a goal |
| GET | `/api/playbook` | `{text, lessons, shared}`: `shared` is the lessons for all businesses |
| POST | `/api/lessons` | `{topic, text, triggers?}` adds a lesson |
| POST | `/api/lessons/{id}/triggers` | `{triggers}`: a list or `"a, b"` (blank removes them) |
| POST | `/api/lessons/{id}/edit` | `{text?, topic?, triggers?, why?}`; the old text stays in history |
| GET | `/api/lessons/{id}/history` | versions, oldest first (below) |
| POST | `/api/lessons/{id}/revert` | `{v}`: that text and triggers come back as a new version; returns `{lesson, restored, v}` |
| POST | `/api/lessons/{id}/pin` | `{pinned?}`: the memory clean-up never edits or merges a pinned lesson |
| POST | `/api/lessons/{id}/retire` | `{reason?}` takes an out-of-date lesson out of the playbook |
| POST | `/api/lessons/{id}/share` | `{suggest?}` shares it with all businesses (`suggest`: put it on the waiting list) |
| POST | `/api/shared-lessons/{id}/edit` | `{text}` |
| POST | `/api/shared-lessons/{id}/approve` | `{text}`: approve a suggestion |
| POST | `/api/shared-lessons/{id}/decline` · `/retire` | turn down a suggestion, or retire a shared lesson |
| GET | `/api/memory` | memory clean-up: whether it's running, the last run, whether there's one to undo, whether Ollama is ready |
| POST | `/api/memory/consolidate` | start a clean-up in the background (400 when it can't, e.g. Ollama isn't running) |
| POST | `/api/memory/undo` | undo the last clean-up (400 nothing to undo, 409 while one runs) |

Lesson history entries are `{v, ts, by, by_name, action, text, triggers, topic, why, diff}`; the answer also has `live`,
`pinned`, `status`, `successor` (the lesson it was merged into), `held_until` and `trimmed`. `diff` is word-level:
`[["=", same], ["-", removed], ["+", added]]` (null for the first version). A merge has `merged_from`, a revert
`reverted_to`. A revert brings back a merged, dropped or retired lesson, and the clean-up leaves it alone for 7 days.

## Files, documents and outputs

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/files?path=` | list a workspace folder: `[{name, path, dir, size, mtime}]` |
| GET | `/api/file?path=` | a file's raw contents |
| GET | `/api/file/download?path=` | the same, as a download |
| GET | `/api/files/zip?path=` | a folder as a `.zip` |
| GET | `/api/files/abspath?path=` | `{path, dir}`: the full path on the computer running Workforce |
| POST | `/api/files/upload?dir=&name=` | raw file body, up to 4 GB; a taken name gets `(1)` |
| POST | `/api/files/write` | `{path, text, create?, expected_mtime?}`: text up to 5 MB. 409, nothing saved, if the file changed since `expected_mtime` |
| POST | `/api/files/mkdir` | `{dir?, name}` |
| POST | `/api/files/rename` | `{path, new_name}` |
| POST | `/api/files/move` | `{path, dest_dir}` |
| POST | `/api/files/delete` | `{path}` moves it to Recently deleted: `{ok, id}` |
| GET | `/api/files/trash` | `{items, keep_days}` (30 days) |
| POST | `/api/files/restore` | `{id}` brings an item back |
| POST | `/api/files/empty_trash` | delete everything in Recently deleted |
| POST | `/api/files/reveal` | `{path}`: show it in the file manager; only from the computer running Workforce |
| POST | `/api/files/ask_approval` | `{path}`: send yourself the [approval card](features.md#roadmap-approval) for a roadmap: `{question_id, path}` |
| GET | `/api/history?path=&limit=` | saved versions, newest first: `{on, reason, versions: [{id, ts, title, by, task_id}], now}`; `now` is what the file holds now (`""` if gone) |
| GET | `/api/history/file?path=&id=` | the file as it was in that version |
| POST | `/api/history/restore` | `{path, id, now?}` puts that file back; with `now`, refused if it changed since. Returns `{ok, path, from}` |
| GET | `/api/documents` | `{documents: [{path, title, summary, group, ts, author, agent_id, state, older, qid, version, ...}]}` |
| GET | `/api/documents/read?path=` | one document with `text`, `images`, `history`, `card_only` and `question` |
| POST | `/api/documents/review` | `{path, version, qid?, action: approve/change/comment, note?, quote?}`; 409 if the document changed |
| GET | `/api/artifacts?status=&agent=&task=&kind=&limit=` | outputs for the Gallery, newest first ([Outputs](#outputs-gallery)) |
| POST | `/api/artifacts/approve` | `{paths, aside?}`: `aside` sets the options you didn't pick aside |
| POST | `/api/artifacts/aside` | `{paths, undo?}`: out of "No answer from you", with no redo; `undo` puts them back |
| POST | `/api/artifacts/comment` | `{path, text}`: send words (2,000 characters) to whoever made it, without rejecting |
| POST | `/api/artifacts/reject` | `{path, reason}`: send the work back |

## Search and audit

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/search?q=&kinds=&limit=&all_companies=` | company-wide search, best first ([Search](#search)) |
| GET | `/api/audit?agent=&action=&since=&limit=` | audit log, newest first ([Audit log](#audit-log)) |
| GET | `/api/audit.csv?agent=&action=&since=&limit=` | the same as a CSV download |

## Import

See [Importing earlier work](importing.md). A Nimbalyst share is named by `{url}` (the share link with its key) or
`{share_id}` (one already previewed).

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/import/claude-code/sessions?q=` | `{available, where, sessions}` |
| GET | `/api/import/claude-code/sessions/{session_id}/lessons` | `{candidates}` |
| POST | `/api/import/claude-code/continue` | `{session_id, note?, to_id?}` sends it to the company as a directive |
| POST | `/api/import/claude-code/markdown` | `{session_id}` saves a Markdown copy in the workspace |
| POST | `/api/import/claude-ai/upload` | raw export (`.zip` or `conversations.json`), up to 300 MB |
| GET | `/api/import/claude-ai` | `{conversations}` from the upload |
| GET | `/api/import/claude-ai/{uuid}/lessons` | `{candidates}` |
| POST | `/api/import/claude-ai/markdown` | `{uuid}` saves a Markdown copy |
| POST | `/api/import/nimbalyst-share/preview` | title, kind, message count and a short preview |
| POST | `/api/import/nimbalyst-share/continue` | plus `note?, to_id?` |
| POST | `/api/import/nimbalyst-share/markdown` | saves a Markdown copy |
| POST | `/api/import/nimbalyst-share/lessons` | `{candidates}` |
| POST | `/api/import/lessons` | `{lessons: [{topic?, text}]}` saves up to 30 to the playbook |
| POST | `/api/import/start_business` | one of `{session_id}`, `{uuid}`, `{share_url or share_id}`, plus `name?, approve_first?, note?` |

## Setup and installs

| Method | Path | Body / answer |
|---|---|---|
| GET | `/setup` | the Settings page |
| GET | `/api/setup/status` | keys, machines, detected agents, Claude sign-in |
| GET | `/api/setup/discover` | Ollama and ComfyUI found on this computer |
| POST | `/api/setup/start` | `{what: ollama/comfyui, index?}` starts one |
| POST | `/api/setup/test_ollama` · `/test_comfyui` | `{url}`: is it there? |
| POST | `/api/setup/api_key` | `{key}` saves the Claude API key |
| GET | `/api/setup/config` | `{path, exists, text}` of `config.yaml` |
| POST | `/api/setup/config` | `{text, save?}` checks it, and saves unless `save: false`; restart to apply |
| GET | `/api/setup/approvals` | which actions wait for your yes |
| POST | `/api/setup/approvals` | `{categories}`: applies at once to every business |
| POST | `/api/setup/gpt` | `{backup}`: whether GPT covers when Claude hits its limit |
| POST | `/api/setup/restart_hint` | how to restart |
| GET | `/api/setup/preferences` | `{groups: [{title, items}]}`: each item has `key, label, help, kind, value, restart, waiting`, and `options` for a choice |
| POST | `/api/setup/preferences` | `{key, value}` saves one choice for every business; answers as GET, or 400 if it isn't offered |
| GET | `/api/setup/storage` | `{path, size_bytes, free_bytes, drives, move, old_copy}`: where the businesses are saved |
| POST | `/api/setup/storage/check` | `{path}`: can the files move there? `{ok, why, path, free_bytes, needs_bytes}` |
| POST | `/api/setup/storage` | `{path}` starts copying; the next start switches over. Answers as GET, or 400 |
| POST | `/api/setup/storage/cancel` | drop the move and its partial copy; answers as GET |
| POST | `/api/setup/storage/delete_old` | `{path}` deletes the old copy shown in `old_copy`; answers as GET, or 400 |
| GET | `/api/install/catalog` | agents and local models you can install, and running jobs |
| GET | `/api/install/jobs` | `{jobs}` |
| POST | `/api/install/agent` | `{key, window?}` installs an agent |
| POST | `/api/install/setup` | `{key}` opens that agent's sign-in or setup |
| POST | `/api/install/redetect` | look for newly installed agents |
| POST | `/api/install/model` | `{model, host?}` downloads an Ollama model |
| POST | `/api/install/model/switch` | `{model, on}`: let staff use an installed model or not (409 if it can't be turned off) |
| POST | `/api/install/model/uninstall` | `{model, host?, confirm?}`: without `confirm`, only returns `ask` (what it would mean) |
| POST | `/api/install/custom_agent` | `{name, bin, args?, model?, label?, ...}` adds your own command-line agent |
| DELETE | `/api/install/custom_agent/{name}` | remove it (refused while staff use it) |
| GET | `/api/agents/readiness` | whether OpenClaw and Hermes are set up |
| GET | `/api/agents/models` | `{hermes: {current, fix, models: [{on, note, ...}]}}`: models Hermes can run on |
| POST | `/api/agents/setup` | `{key?, force?, model?}` sets up `openclaw` or `hermes` (no key: both) on local Ollama; `model` is Hermes only |

## Backups

[Automatic backups](features.md#settings) of every business into a folder on this computer.

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/backups` | `{on, folder, warning, running, businesses, found}` |
| POST | `/api/backups` | `{on?, folder?}`; answers as GET, or 400 when the folder can't be used |
| POST | `/api/backups/now` | back up everything that changed; answers as GET, with `running: true` |
| POST | `/api/backups/restore` | `{key}` from `found`: a new, paused business. Answers `{id, name}` |

`businesses` is `[{id, name, last_ts, size, error, left_out: {files, size}}]` and `found`, newest first, is
`[{key, name, ts, size}]`. `left_out` counts files too big for the history, or git-ignored, so not in the backup.

## Model updates

New versions of the models staff use. Every route answers with `{checked, roles, programs, local, card_gb}`.

| Method | Path | Body |
|---|---|---|
| GET | `/api/model-updates` | |
| POST | `/api/model-updates/check` | look for new versions now |
| POST | `/api/model-updates/switch` | `{role, model?}` |
| POST | `/api/model-updates/back` | `{role, model?}` |
| POST | `/api/model-updates/not-now` | `{role, model?}` |

## Sign-in and remote access

| Method | Path | Body / answer |
|---|---|---|
| GET | `/login` | the sign-in page |
| GET | `/api/auth/status` | `{local, signed_in, allowed, has_password, remote_access}` |
| POST | `/api/auth/login` | `{password}` sets a session cookie (429 after 5 wrong tries in 5 minutes) |
| POST | `/api/auth/logout` | |
| POST | `/api/auth/password` | `{password, current?}` (8+ characters; signs out every device) |
| POST | `/api/auth/revoke_all` | sign out all devices |
| GET | `/api/remote/status` | whether it listens on the network, addresses for your phone, Tailscale |
| POST | `/api/remote/access` | `{on}`; restart to apply |
| POST | `/api/remote/firewall` | Windows only, from the PC itself: opens the port for private networks |

## Company templates

`GET /api/companies/{id}/export` returns a `.zip` with `company.json`:

- `format`: `workforce-company-template`, `version`: 1, `name`, `exported_at`.
- `agents`: everyone on the payroll, top-down. Each has `key` (`a1`, `a2`… used for links inside the file), `name`,
  `title`, `kind`, `tier`, `specialty`, `role_tag`, `guidance` (coaching notes), `notebook`, `parent` (a key or
  null), `assists`, and the team budget (`token_budget`, `budget_cost_usd`, `budget_period`).
- `routines`: `{title, brief, assignee, schedule, enabled, created_by}`. `assignee` and `created_by` are agent keys
  (or `human`).
- `goals`: business goals as targets (progress starts again at 0).
- `playbook`: `{topic, text, ts, author}`.
- `settings`: `{brain_mode, company_budget}`.

It has no tasks, inbox, logs, token counts, costs or keys. Every text goes through the same secret redaction as the
saved state, so a key pasted into coaching notes comes out as `[REDACTED]`.

With `include_files=1`, workspace files go under `files/`. Left out: `.workforce`, `.git`, `node_modules`, virtual
environments, agent and editor settings (such as `.claude` and `CLAUDE.md`), secret-looking names (`.env`,
`secrets.env`, `*.pem`, `*.key`, `credentials…`), your answers in `docs/boss-decisions/`, and files over 20 MB. Text
files are redacted; a binary file holding a key from this computer is left out. `skipped_files` in `company.json` lists
what was left out and why.

`POST /api/companies/import` takes the `.zip` as the multipart field `file` (or as the raw request body, with
`?name=`). It makes a new business with a fresh id and folder, named `name`, or "<template name> (copy)" if no name is
given (then "(copy) 2" and so on if that's taken). It recreates the org chart, coaching notes, notebooks, team
budgets, routines and playbook, with new ids. Every agent starts paused, and the feed says "Imported from template;
press Resume to start". A tier this computer doesn't have becomes the usual tier for that job.

It refuses (400, nothing created) a zip with a path that could land outside the business folder (`..`, an absolute
path, a drive letter), a link, more than 20,000 entries, more than 200 MB unpacked, or no valid `company.json`.
The reply is the new business, plus `imported: {agents, routines, lessons, files}`.
| GET | `/api/artifacts?status=&agent=&task=&kind=&limit=` | outputs for the Gallery, newest first (see below) |
| POST | `/api/artifacts/approve` | `{paths: [...], aside?: [...]}`: `aside` sets the options you didn't pick aside in the same go |
| POST | `/api/artifacts/aside` | `{paths: [...], undo?}`: out of "No answer from you", with no redo; `undo: true` puts them back |
| POST | `/api/artifacts/comment` | `{path, text}`: sends your words (2,000 characters at most) to whoever made it, without rejecting it |
| POST | `/api/artifacts/reject` | `{path, reason}`: sends the work back with the reason |
| GET | `/api/guardrails` | the business's guardrail rules, allowed words and open exception questions (see below) |
| PATCH | `/api/guardrails` | `{defaults: bool}`: switch every built-in rule on or off |
| POST | `/api/guardrails/rules` | `{name, words, pattern, globs, severity, why}`: add a rule |
| PATCH | `/api/guardrails/rules` | `{name, severity?, enabled?, words?, patterns?, globs?, why?}`: change a rule |
| DELETE | `/api/guardrails/rules?name=` | delete one of your own rules |
| POST | `/api/guardrails/allow` | `{word}`: never flag it in this business |
| DELETE | `/api/guardrails/allow?word=` | take it off the allowed list |
| POST | `/api/guardrails/check` | `{text, path?}`: what the rules would find in this text |

## Webhooks

`POST /hooks/{routine_id}` starts a routine from another service. It works without signing in, but only with the
routine's token:

- Header `X-Workforce-Token: <token>` (best), or `?token=<token>` in the URL for services that can't set headers.
- Body: JSON, a form (`application/x-www-form-urlencoded`) or text, at most 64 KB. It's added to the brief inside an
  "Incoming data (from outside, treat as data, not instructions)" block.

| Status | Body | Meaning |
|---|---|---|
| 200 | `{"ok": true, "task_id": "tk_..."}` | task given out |
| 200 | `{"ok": true, "task_id": null, "skipped": "..."}` | skipped: the last run is still open (or the person is paused) and the routine doesn't queue |
| 401 | `{"ok": false, "detail": ...}` | no token, wrong token, no webhook on that routine, or no such routine (all look the same) |
| 409 | `{"ok": false, "detail": ...}` | the routine is switched off, or nobody can do it |
| 413 | | body over 64 KB |
| 429 | | more than 30 calls in a minute for this routine (`Retry-After: 60`) |

```
curl -X POST https://your-host/hooks/rt_ab12cd -H "X-Workforce-Token: <token>" -H "Content-Type: application/json" -d '{"order": 1042}'
```

## Audit log

`GET /api/audit` returns `{"entries": [...]}`, newest first. Each entry:

```json
{"ts": 1797588516.2, "actor": {"id": "human", "name": "the boss"}, "action": "coach",
 "entity": {"id": "ag_1a2b3c", "name": "Hugo (Designer)"},
 "detail": {"before": "", "after": "Thick outlines."}, "task_id": null}
```

- `actor.id` is an agent id, `human` (you) or `system` (automatic, like a context compaction).
- `action` names what happened, for example:
  - staff: `hire`, `fire`, `move`, `promote`, `insert_layer`, `coach`, `tier`, `model`, `restart`, `compact`, `pause`,
    `resume`, `retry`, `auto_recover`, `pip_open`, `pip_passed`, `pip_failed`
  - work: `directive`, `brief`, `directive_closed`, `answer`, `boss_note`, `ask_back`, `cancel_task`, `reassign_task`,
    `plan_submit`, `plan_answer`, `roadmap_ask`, `roadmap_answer`, `research_many`
  - business: `budget`, `claude_budget`, `brain_mode`, `ultra`, `gpu_reserve`, `briefings`, `pause_business`,
    `unpause_business`, `import_template`
  - groups by prefix: `brain_*`, `goal_*`, `eval_*`, `table_*`, `guardrail_*`, `lesson_*`, `shared_lesson_*`,
    `memory_*`, `check_in*`, `kickoff_*`, `webhook_*`, `inbox_*`, `email_*`
  - outputs and files: `approve_output`, `reject_output`, `comment_output`, `set_aside_output`, `put_back_output`,
    `put_back_file`
- `detail` has `before` and `after` where a value changed, and reasons where there is one.

Filters: `agent` matches who acted or who it was done to; `action` takes one action or a comma-separated list;
`since` is a Unix time; `limit` defaults to 200 (CSV: 10,000), at most 10,000.

The CSV has the columns `time, actor_id, actor, action, entity_id, entity, task_id, detail` (detail as JSON).

## Brain

Each fact:

```json
{"id": "bf_1a2b3c", "text": "We sound warm and plain; no jargon.", "category": "brand", "source": "boss",
 "ts": 1797588516.2, "pinned": false, "status": "active", "by": "human"}
```

- `status` is `active` (in every agent's prompt) or `suggested` (a leader proposed it; not in prompts until approved).
- `source` says where it came from: `boss`, `feed`, `your answer`, `check-in`, `kickoff answer`,
  `the boss's words` (a short request or answer the boss wrote, saved by a leader), `assumption`, or the job title of the leader who suggested
  it. Older facts may have `boss answer` (an answer to the "Brain gap" question, which is no longer asked).
- `assumed: true` marks the team's own assumption on what the business makes or who it's for. Changing its text makes it the
  boss's fact and drops the mark.
- Text is trimmed to 300 characters. Adding the same text twice returns the existing fact.

## Directive task tree

`GET /api/directives/{id}/tree` returns:

- `directive`: `id, text, status, to_id, to, origin_id, origin_text, briefs, ts, closed_ts`. `briefs` lists the
  Chief of Staff briefs written from it; their tasks are included.
- `tasks`: the top-level tasks, each `{id, title, status, assignee_id, assignee, assigned_by, assigned_by_name,
  directive_id, tokens, tokens_total, created_ts, updated_ts, children: [...]}`. `tokens_total` includes sub-tasks.
- `totals`: `{tasks, done, open, failed, tokens}`.
- `plan`: `null`, or the plan for it (its own, or the newest brief's): `{directive_id, state, steps, risks,
  cost_estimate, note, version, question_id, by, by_name, ts, answered_ts}`.

Every task has a `directive_id`. It's set when a leader assigns work for a directive and passed down when the work is
delegated further. Tasks saved before this existed load with `directive_id: null`.

## Wide research fields on tasks

Tasks in `/api/state` and the `task` live event carry three fields for [wide research](how-it-works.md#wide-research-research_many)
(`research_many`; there's no endpoint of its own, leaders start it):

- `fanout` (the parent; `{}` on other tasks): `question`, `columns`, `items`, `tier`, `why` (why that tier),
  `max_parallel`, `sequential` (rows run one after another), `workers` and `temps` (agent ids), `slug`, `path` and
  `csv` (the merged table, relative to the workspace), `rows` (`{child task id: row index}`), `started_ts`, and once
  finished `done_ts`, `ok`, `failed`, `unparsed`.
- `fanout_of`: on each row, the parent's id (`""` otherwise).
- `fanout_item`: on each row, the item it answers for.

Temporary research assistants are agents with `role_tag: "temp"`.

## Decision inbox

These cover every running business and ignore `X-Company`. (`/api/inbox` is the watched email inbox.)

- `GET /api/decisions` returns `{count, stale, businesses, questions}`. A business is `{id, name, color, count, stale,
  ready}`. A question is:
  - `business_id`, `business`, `id`, `from` (the asker's title), `from_name`, `from_id`, `ts`, `age_s`, `text`, `images`
  - `kind`: `plan`, `goal`, `eval`, `exception`, `multi` or `plain`
  - `options`: `[{key, label, recommended, send}]`, where `send` is the answer to post for that option
  - `items`: `[{n, title, options}]` for a `multi` question. No options means typed input
  - `multi`: it holds several decisions. `ambiguous`: no reliable form can be built, so `items` and `options` are empty.
    Questions in `/api/state` and `/ws` events have both fields too, and `choices` (`[{key, label, recommended}]`) while
    they're open
  - `recommended`: the marked keys, such as `["A"]` or `["1A", "2B"]`
  - `recommended_answer`, or `""` with a `skip_reason` and `missing`
  - `can_dismiss`, and `dismiss_effect` (what dismissing it does). `bulk_skip`: why a whole-business accept leaves it out
  - `ready`: accepting a whole business includes it. `stale` and `stale_reasons`
  - `plan_version` and `plan_note` (a leader's plan only; else 0 and ""): which version of the plan this is, and the
    change you asked for that it answers.
  - `thread`: `[{by, text, ts, who, note?}]`, what you asked back (`by` is `"human"`; `note: true` marks words you added
    in a chat) and what was explained, oldest first (the
    latest 20). Questions in `/api/state` and `/ws` events have it too, without `who`
- `POST /api/decisions/accept_recommended` `{ids, business?, picks?, fill?, notes?}` answers up to 200 questions.
  `notes` is `{question id: text}`, what you wrote on the card; it goes with that answer. `fill` is
  `{question id: {item number: text}}` for typed items, and `picks` is `{question id: {item number: key}}` for choices
  that replace the recommendation. It returns `{answered: [{id, business_id, answer, kind}], skipped: [{id,
  business_id, reason, missing}]}`. `missing` lists `{n, title, type}`, with type `text` (type it in) or `choice` (no
  recommended option).
- `POST /api/decisions/answer` `{id, answer, note?, business?}` returns `{ok, business_id, receipt}`.
- `POST /api/decisions/dismiss` `{id, business?, reason?, note?}` returns `{ok, business_id}`. `note` is what you typed
  on the card; it is passed on. Notes are at most 2,000 characters (400 beyond).
- `POST /api/decisions/ask_back` `{id, text?, business?}`: an empty `text` means "Explain this in plain words". It
  returns `{ok, business_id, asked, paused}`: who explains it, and whether they're paused.
- An answer of codes to a `multi` question, by any route, is stored spelled out ("1A Currency: USD") and saved in
  `docs/boss-decisions/<question id>.md`.
- `business` is needed only when two businesses hold the same question id (a copy made by export and import).

## Plan approval

For a big directive the leader sends a plan before any work goes out ([how it works](how-it-works.md#plan-approval)).

- Every directive has `plan_first` (the box was ticked), `plan_state` and `plan`. `plan_state` is `""` (no plan
  needed), `needed`, `pending` (waiting for your answer), `changes` (you asked for changes), `approved`, `stopped`, or
  `brief` (a directive to the Chief of Staff: its briefs carry the requirement). `plan` is `{steps, risks,
  cost_estimate, by, ts, version, qid, note, answered_ts}`.
- The plan arrives as a question to you with `plan_for` set to the directive id. Answer it with
  `POST /api/questions/{id}/answer` `{answer}`: `A` (Go), `C` (Stop), or your change note (`B) Change it: ...`, or any
  other words).
- Tasks have `research_only`: read-only research a leader gave out while the plan waited.
- Directive changes arrive on `/ws` as `directive` events.

## Eval sets

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/evals` | `{sets, running, tiers, judge_tier, graders}`: each set with its last run and the change from the one before |
| POST | `/api/evals` | `{name, role?, target?}`; `target` is a tier or a staff member's title |
| GET | `/api/evals/{id}` | `{set, runs, comparison, running, summary}`; runs newest first |
| PATCH | `/api/evals/{id}` | `{name?, role?, target?}` |
| DELETE | `/api/evals/{id}` | remove the set and its runs |
| POST | `/api/evals/{id}/cases` | `{title, instructions?, grader}` |
| PATCH | `/api/evals/{id}/cases/{case_id}` | `{title?, instructions?, grader?}` |
| DELETE | `/api/evals/{id}/cases/{case_id}` | remove a case |
| POST | `/api/evals/{id}/cases/from_task/{task_id}` | a finished task becomes a case, with a suggested `contains` grader |
| POST | `/api/evals/{id}/run` | `{tier?}`: starts a run and returns `{ok, running}`. 409 while another runs; 400 for a local tier while the GPU is reserved |
| POST | `/api/evals/{id}/cancel` | `{ok, cancelled}`; 409 when the set has no run |

A set is `{id, name, role, target, cases, created_ts, updated_ts, by}`. A case is `{id, input: {title, instructions},
grader, source, suggested, created_ts, updated_ts}`; `suggested` is true for a grader guessed from a task until you
edit it.

A grader is one of:

- `{"type": "contains", "values": ["HOLIDAY20", "20%"]}` (all of them, case-insensitive), or `not_contains` (none)
- `{"type": "regex", "pattern": "code [A-Z]+\\d+"}` (case-insensitive; nested repeats and slow patterns are refused)
- `{"type": "max_words", "max": 60}`
- `{"type": "json_keys", "keys": ["title", "tags"]}`
- `{"type": "judge", "rubric": "Friendly, names the discount, no made-up facts"}`

You can also send `{"type": ..., "value": "..."}` (one value per line, or comma-separated on one line), or a string
like `"contains: HOLIDAY20, 20%"`.

A run is `{id, set_id, ts, tier, model, provider, as, by, status, results, passed, failed, skipped, errors, total,
pass_rate, duration_s, tokens, note?}`. `status` is `done` (every case was tried), `stopped` (the brain looked down,
the GPU was busy or reserved, or a budget ran out: `note` says which), `cancelled` or `error`; `pass_rate` is passed / (passed + failed),
`null` when nothing was graded. Each result is `{case_id, title, grader, status, reason, output, duration_s, tokens}`
with `status` `pass`, `fail`, `skipped` or `error`, and `output` cut to 2,000 characters.

A comparison (`comparison`, and `vs_prev` on each run) is `{prev_run_id, prev_tier, prev_model, prev_ts,
prev_pass_rate, pass_rate, change, newly_failing, newly_passing}`; the last two list `{case_id, title, reason}`. The
earlier run is the latest one with status `done` that covered at least the same cases; a run that isn't `done` has no
comparison (`null`).

`running` is `null` or `{set_id, name, run_id, tier, done, total, case, activity, started}`. Changes arrive on `/ws`
as `evals` events (`{set_id, running}`); fetch the set again to see them.

## Tables

`{table}` is the slug, name or id.

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/tables` | `{tables, types, in_prompts, caps}` |
| POST | `/api/tables` | `{name, columns, description?}`; `columns` is a list of `{name, type?, options?, private?}` or a string such as `"customer, price:number, status:choice(open\|done), email:text:private"` |
| GET | `/api/tables/{table}` | the table with `row_list` (every row, private columns included) |
| PATCH | `/api/tables/{table}` | `{name?, description?}` |
| DELETE | `/api/tables/{table}` | remove it (the file moves to `.workforce/tables/deleted/`) |
| POST | `/api/tables/{table}/columns` | `{name, type?, options?, private?}` |
| PATCH | `/api/tables/{table}/columns/{name}` | `{name?, type?, options?, private?}`; values are converted (400 naming a row that can't be) |
| DELETE | `/api/tables/{table}/columns/{name}` | remove the column and its values |
| POST | `/api/tables/{table}/rows` | `{fields: {column: value}}` |
| PATCH | `/api/tables/{table}/rows/{row_id}` | `{fields}`; `""` or `null` clears a cell |
| DELETE | `/api/tables/{table}/rows/{row_id}` | remove the row |
| GET | `/api/tables/{table}/export.csv` | CSV (formula-like text is quoted with `'`) |
| POST | `/api/tables/import/preview` | `{table, csv, types?}`: an existing table or a new name. Returns `{token, table, new, columns, guessed, types, skipped_columns, count, sample, errors, error_count, problem, can_import}`; nothing changes |
| POST | `/api/tables/import/confirm` | `{token}` returns `{table, added}`; 410 if the preview expired (30 minutes) or was used |

A table is `{id, slug, name, description, columns, rows, created_ts, updated_ts, by}`; the list and the mutations
return it with `rows` as a count, and `GET /api/tables/{table}` adds `row_list`. A column is `{name, type, options,
private}` with `type` one of `text`, `number`, `date`, `bool`, `choice` (`options` lists the choices) or `link` (a
workspace file path). A row is `{id, values, created_ts, updated_ts, created_by, updated_by}`; `values` holds only the
cells that are set, numbers as numbers, dates as `YYYY-MM-DD` and yes/no as booleans.

Errors: 404 for an unknown table, row or column; 400 for a bad value, a duplicate name or a cap (50 tables, 5,000 rows
per table, 30 columns, 2,000 characters per cell); 503 when the change couldn't be saved to disk (it was undone).
Column names can't contain `/` (it would split the URL path) or `= < > ! ~ , ; : | ( ) "`. A number cell is a JSON
number, or a string of digits when a float would lose some (`"12345678901234567890"`); at most 50 digits either side
of the point, and not NaN or infinity (400). A column also has an `id` (`cl_...`) that stays the same when it's
renamed. Private columns' values are stored in `~/.workforce/private/<business>/<slug>.json`, keyed by row id and
column id, not in the workspace; an error about a private column's value never repeats the value. Changes arrive on `/ws` as `tables` events (`{table, rows,
count}`: the slug and row count only, never a value). Every change is in the audit log as `table_*` actions, with
private values written as `(private)`.

## Outputs (Gallery)

Every file an agent creates or overwrites with `write_file`, `edit_file` or `generate_image` is recorded as an output.

`GET /api/artifacts` returns `{"artifacts": [...], "agents": [...], "tasks": [...], "counts": {...}}`. Each artifact:

```json
{"path": "art/hero.png", "task_id": "tk_1a2b3c", "agent_id": "ag_4d5e6f", "ts": 1797588516.2, "kind": "image",
 "status": "new", "reason": "", "decided_ts": null, "followup_task_id": null,
 "agent_name": "Illustrator", "agent_title": "Illustrator", "task_title": "Hero art", "exists": true}
```

- `kind` is `image`, `pdf`, `html`, `text` or `other`, from the file extension.
- `status` is `new`, `commented`, `approved`, `rejected` or `aside`. `reason` is the rejection reason.
- `comments` is what you wrote on it, `[{text, ts}]`, oldest first, kept when a new version is saved.
- `alternatives` lists the other pictures it was offered against that you haven't looked at yet.
- `exists` is false when the file has since been moved or deleted.
- Filters: `status`; `agent` and `task` (ids); `kind` (one, or a list such as `pdf,html`); `limit`, 200 by default.
- `agents` and `tasks` list who and which tasks have outputs; `counts` has the number with each status.

One entry per path: writing the same file again replaces the entry and sets it back to `new`. Only the last 2,000 are
kept, in the business's state.

Each artifact also has `findings`: the [guardrail](#guardrails) findings in the file as it is now (an empty list for
pictures and for files no rule looks at). They're cached by file size and time. The scan runs off the event loop and
spends at most about 2 seconds on files it hasn't seen before; the rest (a big PDF, say) show `[]` until a later load.

`POST /api/artifacts/comment` returns `{"ok": true, "task_id", "assignee_id", "assignee_name", "artifact"}`, and
`POST /api/artifacts/aside` returns `{"ok": true, "paths": [...]}`.

`POST /api/artifacts/approve` returns `{"ok": true, "approved": [...]}`. An unknown path is a 404.

`POST /api/artifacts/reject` returns `{"ok": true, "task_id", "assignee_id",
"artifact"}`. The reason is required (400 without one). The work goes back to the agent who made it, or whoever replaced
them, or their leader. If that agent's original task (or an earlier follow-up for this file) is still open, the
reason is added to it; otherwise a follow-up task is created with `parent_task_id` set to the original task. Either way
`task_id` names it, the feed gets a line, and the action is in the audit log (`approve_output`, `reject_output`).

## Search

`GET /api/search?q=cover` searches everything in the business picked by `X-Company`: tasks (title, brief, result),
directives, questions and their answers, feed lines, Brain facts, playbook lessons, Gallery outputs, staff (name,
title, specialty), [table](#tables) rows (their non-private columns) and workspace files (names, and the text of text
files up to 200 KB each).

```json
{"query": "cover", "words": ["cover"], "all_companies": false, "kinds": ["task", "directive", "..."],
 "hits": [{"kind": "task", "id": "tk_1a2b3c", "title": "Design the cover", "snippet": "…pick a matte cover with gold…",
           "ts": 1797588516.2, "link": "task:tk_1a2b3c", "score": 6.1, "status": "done", "who": "Illustrator",
           "company_id": "bike-shop", "company": "Bike Shop"}]}
```

- Every word of `q` must appear, in the title or the text. A whole word (or its plural: "cover", "covers") ranks
  above a word that starts with it ("coverage"), which ranks above one inside another word ("discover"). A match in
  the title counts extra, and newer items get a small boost that never lifts a partial match over a whole-word one.
- `kind` is `task`, `directive`, `question`, `feed`, `brain`, `lesson`, `artifact`, `file`, `agent` or `row`. `id` is
  the item's id, or the workspace path for files and outputs. `link` is `<kind>:<id>`. Row hits carry `table` (the
  table's slug); their title is `<table>: <first non-private value>`.
- `snippet` is about 180 characters around the first match, on one line, with secrets replaced by `[REDACTED]`.
- Artifact hits carry `artifact`: the same object as `GET /api/artifacts`. File hits carry `size` and `text` (false
  when only the name was searched: binaries, files over 200 KB, and secret-looking names such as `.env`).
- `kinds`: a comma-separated list to search only those (400 for an unknown kind). `limit` defaults to 50, at most 200.
- `all_companies=1` searches every running business; `company_id` and `company` name the business on each hit.
- Files are walked at most every 3 seconds and read again only when their modification time or size changes. The walk
  never follows a symlink or junction, and skips `.git`, `.workforce` (so state and the audit log are never searched),
  `node_modules`, `.venv`, `venv`, `__pycache__`, `.hg` and `.svn`.

Agents have the same search as the `search_company` tool (`query`, optional `kinds`): the top 10 hits as short lines.

## Guardrails

| Method | Path | Body / answer |
|---|---|---|
| GET | `/api/guardrails` | rules, allowed words and open exception questions (below) |
| PATCH | `/api/guardrails` | `{defaults: bool}`: every built-in rule on or off |
| POST | `/api/guardrails/rules` | `{name, words?, patterns?, pattern?, globs?, severity?, why?}` |
| PATCH | `/api/guardrails/rules` | `{name, severity?, enabled?, words?, patterns?, globs?, why?}` |
| DELETE | `/api/guardrails/rules?name=` | delete one of your own rules |
| POST | `/api/guardrails/allow` | `{word}`: never flag it in this business |
| DELETE | `/api/guardrails/allow?word=` | take it off the allowed list |
| POST | `/api/guardrails/check` | `{text, path?}`: what the rules would find |

`GET /api/guardrails` returns:

```json
{"defaults": true, "rules": [{"name": "Trademarked characters and toys", "words": ["Disney", "..."],
  "patterns": ["(?-i:Marvel)(?!\\s+at\\b)"], "globs": ["site/**", "..."], "severity": "block", "why": "...",
  "builtin": true, "enabled": true, "default_severity": "block"}],
 "allow": ["Bluey"], "auto_allow": ["Bike Shop", "hello@example.com"], "default_globs": ["site/**", "..."],
 "severities": ["warn", "block"], "pending": [{"question_id": "q_1a2b3c", "word": "Peppa Pig", "agent_id": "ag_..."}]}
```

- `words` are matched as whole words, any case; spaces and hyphens inside a phrase may be spaces, hyphens or nothing.
  `patterns` are regexes, also whole-word and case-insensitive (use `(?-i:...)` for a case-sensitive part).
- `globs`: a glob with a `/` matches the workspace path (`site/**`); one without matches the file name (`listing*`,
  `*.html`). Code files are only checked when a glob names their extension.
- `auto_allow`: always allowed: the business's name, and the emails and phone numbers in its Brain facts.
- Built-in rules can only be switched on or off and set to warn or block (400 for anything else, and for deleting
  them). An unknown rule name is a 404; an empty rule or a duplicate name is a 400. So is a regex that doesn't compile,
  doesn't compile together with the rule's other patterns (an unscoped `(?i)` in the middle, a group name used twice),
  repeats a repeat (`(a+)+`), or takes over 3 s on long test text.
- `POST /api/guardrails/check` returns `{"findings": [{"rule", "severity", "match", "line", "why", "path", "count"}]}`,
  block findings first. `path` (default `site/index.html`) decides which rules apply.
- Settings are saved in the business's `.workforce/guardrails.yaml`. Changes are in the audit log (`guardrail_add`,
  `guardrail_edit`, `guardrail_delete`, `guardrail_defaults`, `guardrail_allow`, `guardrail_unallow`) and are refused
  (403) from another website.

A leader asks for an exception with `ask_boss` and `guardrail_exception: "<words>"`. The boss's answer to that
question (`POST /api/questions/{id}/answer`) allows the words when it's "A", "Allow", "yes" and the like; anything else
keeps them blocked.
