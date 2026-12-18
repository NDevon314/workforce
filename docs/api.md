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
| GET | `/api/brain` | `{facts, categories, max_chars, in_prompts}`: the business's facts (see below) and the exact section agents get |
| POST | `/api/brain` | `{text, category?, source?, pinned?}` adds a fact (category: `brand`, `product`, `rules`, `pricing`, `customers`, `other`) |
| PATCH | `/api/brain` | `{id, text?, category?, pinned?, approved?}`; `approved: true` lets a suggested fact into prompts |
| DELETE | `/api/brain?id=` | deletes a fact (or rejects a suggestion) |
| GET | `/api/files?path=` · `/api/file?path=` | workspace browser and raw files |
| GET | `/api/audit?agent=&action=&since=&limit=` | audit log, newest first (see below) |
| GET | `/api/audit.csv?agent=&action=&since=&limit=` | the same, as a CSV download |
| GET | `/api/directives/{id}/tree` | every task done for a directive, nested by delegation (see below) |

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
  `budget`, `claude_budget`, `brain_mode`, `brain_add`, `brain_edit`, `brain_approve`, `brain_delete`.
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
- `source` says where it came from: `boss`, `feed`, `your answer`, `boss answer` (an answer to a Brain gap question),
  or the job title of the leader who suggested it.
- Text is trimmed to 300 characters. Adding the same text twice returns the existing fact.
- Changes from another website are refused (403), like every other change.

## Directive task tree

`GET /api/directives/{id}/tree` returns:

- `directive`: `id, text, status, to_id, to, origin_id, origin_text, briefs, ts, closed_ts`. `briefs` lists the
  Chief of Staff briefs written from it; their tasks are included.
- `tasks`: the top-level tasks, each `{id, title, status, assignee_id, assignee, assigned_by, assigned_by_name,
  directive_id, tokens, tokens_total, created_ts, updated_ts, children: [...]}`. `tokens_total` includes sub-tasks.
- `totals`: `{tasks, done, open, failed, tokens}`.

Every task has a `directive_id`. It's set when a leader assigns work for a directive and passed down when the work is
delegated further. Tasks saved before this existed load with `directive_id: null`.
