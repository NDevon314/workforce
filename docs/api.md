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
