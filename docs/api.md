# HTTP API

The dashboard talks to Workforce over this HTTP API, served on the same port (8765 by default). Other devices must
sign in first; see [Security](security.md).

With several businesses, pick one with the `X-Company: <id>` header or `?company=<id>` (the dashboard does this for you).

| Method | Path | Body / notes |
|---|---|---|
| GET | `/api/state` | full snapshot |
| WS | `/ws` | snapshot, then batched live events |
| POST | `/api/directives` | `{text, to_id?}` |
| POST | `/api/hire` | `{kind, tier?, title, specialty, name?, parent_id?, first_task?}` |
| POST | `/api/insert_layer` | `{over: [ids], title, specialty, tier?}` |
| POST | `/api/agents/{id}/message` | `{text}` |
| POST | `/api/agents/{id}/fire` | `{reason, replace, tier?}` |
| POST | `/api/agents/{id}/pause` · `/resume` | resume also retries an agent in error |
| POST | `/api/agents/{id}/restart` | `{reason?}` restarts the current task with a fresh context and handoff notes (not a firing) |
| POST | `/api/agents/{id}/move` | `{new_parent_id}` (null = top level) |
| POST | `/api/agents/{id}/promote` | `{title, tier?}` |
| POST | `/api/agents/{id}/budget` | `{tokens}` |
| GET | `/api/agents/{id}/log` | full activity log |
| POST | `/api/settings` | `{brain_mode?: auto/local/cloud, local_only?, claude_daily_token_budget?}` |
| GET | `/api/recommend?task=` | brain advisor: capacity, tier readiness, recommendations |
| GET | `/api/metrics` | agent, department, directive, tier and company metrics |
| GET | `/api/playbook` · POST `/api/lessons` | the playbook; `{topic, text}` adds a lesson |
| POST | `/api/agents/{id}/guidance` | `{text}` sets coaching notes |
| POST | `/api/agents/{id}/tier` | `{tier, reason}` changes the tier without firing |
| GET/POST | `/api/setup/...`, `/setup` | setup: API key, machines, config editor |
| POST | `/api/questions/{id}/answer` | `{answer}` |
| GET | `/api/push/status?device_id=` | Whether real push works on this PC (`available`), the public VAPID key, devices saved |
| POST | `/api/push/subscribe` | `{device_id, subscription, label}`: save this device's Web Push subscription |
| POST | `/api/push/unsubscribe` | `{device_id}` or `{endpoint}` |
| POST | `/api/push/test` | `{device_id}`: send a test notification |
| POST | `/api/tasks/{id}/cancel` | `{text}` (reason) |
| GET | `/api/routines` | recurring tasks, plus example schedules |
| POST | `/api/routines` | `{title, brief, assignee_id, schedule}` schedule: `daily 09:00`, `weekdays 08:30`, `weekly mon 10:00`, `every 4 hours`, `every 30 minutes` |
| PATCH | `/api/routines/{id}` | `{enabled?, schedule?, title?, brief?, assignee_id?}` |
| DELETE | `/api/routines/{id}` | deletes the routine (tasks it gave out stay) |
| POST | `/api/routines/{id}/run` | give the task out now (refused while its last task is open or the assignee is paused) |
| GET | `/api/files?path=` · `/api/file?path=` | workspace browser and raw files |
| GET | `/api/audit?agent=&action=&since=&limit=` | audit log, newest first (see below) |
| GET | `/api/audit.csv?agent=&action=&since=&limit=` | the same, as a CSV download |
| GET | `/api/directives/{id}/tree` | every task done for a directive, nested by delegation (see below) |
| GET | `/api/artifacts?status=&agent=&task=&kind=&limit=` | outputs for the Gallery, newest first (see below) |
| POST | `/api/artifacts/approve` | `{paths: [...]}` |
| POST | `/api/artifacts/reject` | `{path, reason}`: sends the work back with the reason |

## Audit log

`GET /api/audit` returns `{"entries": [...]}`, newest first. Each entry:

```json
{"ts": 1797588516.2, "actor": {"id": "human", "name": "the boss"}, "action": "coach",
 "entity": {"id": "ag_1a2b3c", "name": "Hugo (Designer)"},
 "detail": {"before": "", "after": "Thick outlines."}, "task_id": null}
```

- `actor.id` is an agent id, `human` (you) or `system` (automatic, like a context compaction).
- `action` is one of: `hire`, `fire`, `move`, `promote`, `insert_layer`, `coach`, `tier`, `restart`, `compact`,
  `pause`, `resume`, `retry`, `directive`, `brief`, `directive_closed`, `answer`, `cancel_task`, `reassign_task`,
  `budget`, `claude_budget`, `brain_mode`, `approve_output`, `reject_output`.
- `detail` has `before` and `after` where a value changed, and reasons where there is one.

Filters: `agent` matches who acted or who it was done to; `action` takes one action or a comma-separated list;
`since` is a Unix time; `limit` defaults to 200 (CSV: 10,000), at most 10,000.

The CSV has the columns `time, actor_id, actor, action, entity_id, entity, task_id, detail` (detail as JSON).

## Directive task tree

`GET /api/directives/{id}/tree` returns:

- `directive`: `id, text, status, to_id, to, origin_id, origin_text, briefs, ts, closed_ts`. `briefs` lists the
  Chief of Staff briefs written from it; their tasks are included.
- `tasks`: the top-level tasks, each `{id, title, status, assignee_id, assignee, assigned_by, assigned_by_name,
  directive_id, tokens, tokens_total, created_ts, updated_ts, children: [...]}`. `tokens_total` includes sub-tasks.
- `totals`: `{tasks, done, open, failed, tokens}`.

Every task has a `directive_id`. It's set when a leader assigns work for a directive and passed down when the work is
delegated further. Tasks saved before this existed load with `directive_id: null`.

## Outputs (Gallery)

Every file an agent creates or overwrites with `write_file`, `edit_file` or `generate_image` is recorded as an output.

`GET /api/artifacts` returns `{"artifacts": [...], "agents": [...], "tasks": [...], "counts": {...}}`. Each artifact:

```json
{"path": "art/hero.png", "task_id": "tk_1a2b3c", "agent_id": "ag_4d5e6f", "ts": 1797588516.2, "kind": "image",
 "status": "new", "reason": "", "decided_ts": null, "followup_task_id": null,
 "agent_name": "Illustrator", "agent_title": "Illustrator", "task_title": "Hero art", "exists": true}
```

- `kind` is `image`, `pdf`, `html`, `text` or `other`, from the file extension.
- `status` is `new`, `approved` or `rejected`. `reason` is the rejection reason.
- `exists` is false when the file has since been moved or deleted.
- Filters: `status`; `agent` (an agent id); `task` (a task id); `kind` (one kind, or a comma-separated list such as
  `pdf,html`); `limit` defaults to 200.
- `agents` and `tasks` list who and which tasks have outputs, for filter menus. `counts` has the number of outputs
  with each status.

One entry per path: a new write of the same file replaces the old entry and sets it back to `new`. Only the last
2,000 are kept. They're saved in the business's state; state saved before this existed loads with none.

`POST /api/artifacts/approve` with `{"paths": [...]}` returns `{"ok": true, "approved": [...]}`. An unknown path is a 404.

`POST /api/artifacts/reject` with `{"path": "...", "reason": "..."}` returns `{"ok": true, "task_id", "assignee_id",
"artifact"}`. The reason is required (400 without one). The work goes back to the agent who made it, or whoever replaced
them, or their leader. If that agent's original task (or an earlier follow-up for this file) is still open, the
reason is added to it; otherwise a follow-up task is created with `parent_task_id` set to the original task. Either way
`task_id` names it, the feed gets a line, and the action is in the audit log (`approve_output`, `reject_output`).

Both POSTs are refused (403) when sent from another website, like every other change.
