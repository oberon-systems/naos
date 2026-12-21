# 11 — Observability

- [Prompt](#prompt)
- [Audit trail](#audit-trail)
- [API events](#api-events)
- [Runner events](#runner-events)
- [Runner spool](#runner-spool)
- [Reading the trail](#reading-the-trail)
- [Future work](#future-work)

## Prompt

Implement security-oriented audit events.

Record:

- Run lifecycle;
- VM lifecycle;
- gate decisions;
- mounts;
- merge actions;
- credentials;
- runner health.

Correlate with run_id, vm_id, runner_id, and gate_id where applicable.

Never log tokens, passwords, API keys, private credentials, or sensitive raw payloads.

Eventually expose metrics for active Runs, startup time, duration, gate requests/denials, overlay size, resource use, runner health, and queue latency.

## Audit trail

Every audit event is one row of the `audit_events` table in the API. A row
holds `seq`, the order of arrival, an event `id`, the time `at`, the time
`received_at` the API stored it, its `source` (`api` or `runner`), the `event` name, the `actor` (`operator`,
`runner` or `system`), the `run_id`, `vm_id` and `runner_id` it concerns, and
`data`.

Both sides store only what a fixed schema allows. The API checks each event
name and its `data` keys against an allowlist, and a runner event with an
unknown name, an extra field or a wrongly typed one is refused whole. No
field takes free text from a request, so tokens, secret and credential
values, and payloads of gate calls never reach the trail.

## API events

The API writes its events in the same transaction as the change they
describe, so a change and its event land or fail together.

| Event | Actor | Data |
|---|---|---|
| `run_created` | operator | `workspace` name and `profile` name, either empty |
| `run_queued` | operator | `position` in the queue, when no live runner has a free slot |
| `run_assigned` | system | `lease_id`, `slot` and `slots` of the runner that took it |
| `run_transition` | operator, runner, system | `from`, `to`, `reason` |
| `run_stop_requested` | operator | `status` |
| `run_deleted` | operator | `seq` and the final `status` of the Run |
| `runner_registered` | runner | none |
| `runner_revoked` | operator | none; the lease it ends is recorded as `lease_expired` by the operator |
| `runner_drained` | operator | none |
| `lease_acquired` | runner | `lease_id` |
| `lease_expired` | system, operator | `lease_id` |
| `token_rotated` | runner | none |
| `waiting_rebound` | system | `lease_id` |
| `credentials_issued` | runner | `names` of the secrets, never the values, and `ttl` |
| `diff_reported` | runner | `entries`, `rejected`, `sensitive` counts, merge `policy`, `decided` |
| `merge_decided` | operator | `paths` and `resolutions` counts |
| `merge_content_viewed` | operator | `path` and `index` of the entry read, never its bytes |
| `merge_reported` | runner | `outcome`, `conflicts` and the `applied`, `skipped`, `exported`, `backed_up` counts |
| `checkpoint_requested` | operator | `seq` |
| `checkpoint_reported` | runner | `seq`, `entries`, `rejected`, `sensitive`, `skipped_before` counts, merge `policy`, `decided` |
| `checkpoint_decided` | operator | `seq`, `paths` and `resolutions` counts |
| `checkpoint_merged` | runner | `seq`, `outcome`, `conflicts` and the `applied`, `skipped`, `exported`, `backed_up` counts |
| `checkpoint_rejected` | operator | `seq` |
| `checkpoint_cancelled` | operator, runner, system | `seq` and the `status` it was in when the Run stopped or ended |
| `checkpoint_failed` | runner | `seq` and the `reason` |
| `checkpoint_content_viewed` | operator | `seq`, `path` and `index` of the entry read, never its bytes |
| `policy_created` | operator | `policy_id`, `kind` |
| `policy_named` | operator | `policy_id`, `kind`, `name` |
| `policy_changed` | operator | `kind`, the policy ids `from` and `to` of a STARTED Run, null for none or for a temporary document, and the `digest` of the new document |
| `image_registered` | operator | `image_id`, `version`, `digest` |
| `sandbox_profile_created` | operator | `profile_id`, `name` |
| `sandbox_profile_updated` | operator | `profile_id`, `name` |
| `sandbox_profile_deleted` | operator | `profile_id`, `name` |
| `sandbox_branch_reported` | runner | `key`, `status`, `profile`, `exit_code`, when a branch changes status |
| `sandbox_branch_deleted` | operator | `key`, `profile` |
| `secret_created` | operator | `name` only |
| `secret_rotated` | operator | `name` only |
| `secret_expiry_changed` | operator | `name`, `from` and `to` expiry, null for never |
| `secret_mount_changed` | operator | `name`, `from` and `to` guest path, null for not mounted |
| `secret_deleted` | operator | `name` only |
| `secret_delete_refused` | operator | `name`, `named_by` count, `held_by` Run ids |
| `mcp_server_registered` | operator | `name` only |
| `mcp_server_updated` | operator | `name` and the names of the changed `fields`, never a value |
| `mcp_server_disabled` | operator | `name` and `runs`, the PENDING Runs it was taken out of |
| `mcp_server_enabled` | operator | `name` only |
| `mcp_tools_listed` | operator | `name`, the count of `tools` and the `runner_id` that listed them |
| `a2a_agent_registered` | operator | `name` only |
| `a2a_agent_updated` | operator | `name` and the names of the changed `fields`, never a value |
| `a2a_agent_disabled` | operator | `name` and `runs`, the count of PENDING Runs it was taken out of |
| `a2a_agent_enabled` | operator | `name` only |
| `a2a_agent_card_fetched` | operator | `name`, the `digest` of the card read and the `runner_id` that read it |
| `a2a_agent_card_pinned` | operator | `name` and the pinned `digest` |
| `a2a_run_task_sent` | runner | `task_id`, `serving_run_id`, `peer` and `served`, never the text ([16](16-a2a-agents.md#tasks-through-the-api)) |
| `a2a_run_task_taken` | runner | `task_id` and `caller_run_id`, on the serving Run |
| `a2a_run_task_ended` | system | `task_id` and `state`, on the calling Run |
| `console_attached` | operator | none; the Run is `run_id` |
| `browser_taken` | operator | none; the Run is `run_id` ([17](17-browser.md#audit)) |
| `browser_handed_back` | operator | `reason`: `handed back` or `the viewer left` |
| `grant_refused` | runner | `grant_id` and the `code` a request was refused with on arrival |
| `grant_allowed` | operator | `grant_id`, `kind`, `mode` and `expires_at`, null unless timed |
| `grant_denied` | operator | `grant_id` |
| `grant_revoked` | operator | `grant_id` |
| `grant_expired` | system | `grant_id`, when its window ended or its Run left STARTED |
| `grant_settings_changed` | operator | `window_minutes` and the window it replaced, `was` |
| `runner_events_refused` | runner | `count` of the events in one batch that were invalid or named a Run the runner never held |

A lease that expires fails its active Runs, and each of those is a
`run_transition` by `system` with the reason `runner lease expired`.

## Runner events

The runner writes each event as a JSON line of its log under the `audit`
target, and appends it to its spool. The events are those of the runtime
([04](04-runner-design.md#runtime)), the console and the gates
([06](06-network-gate.md), [07](07-shell-gate.md), [08](08-mcp-gate.md),
[12](12-model-gateway.md)): `run_claimed`, `run_failed`, `orphan_destroyed`,
`lease_fenced`, `runner_registered`, `runner_credentials_dropped`,
`console_attached`, and every gate decision, `network_allowed`,
`network_denied`, `shell_allowed`, `shell_denied`, `mcp_call` and
`model_call`. `secret_mounted` and `secret_file_read` name the mounted
secrets of a Run ([08](08-mcp-gate.md#mounted-files)). `checkpoint_frozen`,
`checkpoint_collected`, `checkpoint_conflict` and `checkpoint_applied` follow
a checkpoint on the runner ([09](09-overlay-and-merge.md#checkpoints)).
`grant_requested` carries an agent's request, its `grant_id`, `kind`, target
and `reason`, and `grant_used` says a `once` grant spent its call
([08](08-mcp-gate.md#grants)); the API acts on both as it stores them.
`a2a_policy_configured`, `a2a_task_sent`, `a2a_task_ended`,
`sandbox_started`, `sandbox_stopped` and `sandbox_failed` follow the
sandbox of a Run ([15](15-sandbox.md#audit)); the two task events also follow
the tasks of remote agents, with `skill` `message`
([16](16-a2a-agents.md#audit)), and of run peers, with `skill` `run`
([16](16-a2a-agents.md#tasks-through-the-api)). `browser_started`, `browser_stopped` and
`browser_failed` follow the browser VM of a Run ([17](17-browser.md#audit)).

`POST /api/v1/runners/{runner_id}/events` takes a batch of up to 1000 of
them. An event that names a Run this runner never held, or that fails
validation (an unknown event, a missing, extra, mistyped or over-long field),
is refused alone and listed in `refused` by its `id` when it has one; the rest
of the batch is stored. An event whose `id` is already stored is skipped, so a
repeated batch is harmless. The runner cuts guest-fed text to the field limits
before it spools an event, and logs an upstream tool name only when it has the
shape of one.

```json
{"accepted": 998, "refused": ["evt_0123456789abcdef0123456789abcdef"]}
```

## Runner spool

The spool is `audit.jsonl` in `NAOS_AGENT_STATE_DIR`, mode 0600, one event
per line. After each reconcile cycle the agent posts up to ten batches and
drops what the API took; a failed post keeps them for the next cycle, and a
batch the API rejects as malformed is dropped with an error in the log.

The spool is capped at 64 MiB. When it is full, the oldest events go, and an
`audit_dropped` event with their count takes their place. `naos-runner
console` appends to the same spool when the full agent settings are
available, with `audit.lock` next to it serialising both processes.

## Reading the trail

Both endpoints take signed operator requests
([03](03-api-design.md#operator-credentials)).

- `GET /api/v1/runs/{run_id}/events` is the timeline of one Run, ordered by
  `at` and then `seq`, up to `limit` rows (1000 by default, at most 10000).
  An unknown Run gets 404.
- `GET /api/v1/audit` lists every event in `seq` order, filtered by
  `run_id`, `runner_id`, `event` (repeat it for several names) and `since`
  (an `at` in seconds), `limit` rows at a time (100 by default, at most
  1000). Pass the last `seq` as `after` for the next page.
- `GET /api/v1/audit/{event_id}` is one event. An unknown id gets 404.
- `GET /api/v1/audit/summary` counts the trail: `total`, `last_seq`, and
  over the last 24 hours `events_24h`, the `sources` seen, gate `denials`
  per gate (`network`, `shell`, `mcp` and `model`) and `refused_24h`.
  `spool_lag` is how many seconds the latest runner event took from the
  runner's log to the API.

```bash
sign() { naos-api sign GET "$1" --api "$api" --user "$user" --password-file "$password_file"; }
curl -fsS -H @<(sign "/api/v1/runs/$run/events") "$api/api/v1/runs/$run/events"
curl -fsS -H @<(sign "/api/v1/audit?event=network_denied&limit=100") \
  "$api/api/v1/audit?event=network_denied&limit=100"
```

Runner events are posted after the cycle that wrote them, so the timeline
of a Run catches up a few seconds behind the runner's log.

## Future work

- Ship runner audit events through [Vector](https://vector.dev) as an
  alternative to pushing them to the API, for hosts that already run a log
  pipeline. The API push stays the default.
