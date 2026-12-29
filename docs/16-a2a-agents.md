# 16 — Remote A2A Agents

## Prompt

An agent in a Run sometimes needs another agent: a search service, a
reviewer, a tool someone else runs. Let an operator register such an agent
once, pin the card it publishes, and let an `a2a` policy name it as a peer.
The agent in the Run hands it tasks through the same `a2a` tools it uses for
its sandbox, the runner speaks to the remote agent from the host, and the
credential never enters the VM.

- [Pieces](#pieces)
- [Registry](#registry)
- [Cards and pinning](#cards-and-pinning)
- [Policies and Runs](#policies-and-runs)
- [Calls](#calls)
- [Plain http](#plain-http)
- [Web UI](#web-ui)
- [Failure behavior](#failure-behavior)
- [Audit](#audit)
- [Runs as peers](#runs-as-peers)
- [Serving a name](#serving-a-name)
- [Calling a run peer](#calling-a-run-peer)
- [Tasks through the API](#tasks-through-the-api)
- [Run peers in the web](#run-peers-in-the-web)
- [Older runners](#older-runners)
- [Acceptance](#acceptance)

## Pieces

```text
agent VM --mcp a2a__send--> runner A2A gate --network gate, https--> remote agent
operator --web Read card--> API --content socket a2a_card--> runner --> card url
```

- The registry in the API holds each remote agent: its card url, its
  credential by secret name, how the credential is sent, and its limits.
- An operator reads the card through a runner and pins its digest. A Run
  can only take an agent whose card is pinned.
- An `a2a` policy names the agent as a peer beside an optional sandbox
  ([15](15-sandbox.md)). A Run copies the registry entry and the pinned
  digest when it is created.
- The runner's A2A gate ([08](08-mcp-gate.md#a2a)) sends the tasks: one
  network gate per peer, the credential added on the host, the answers
  capped and marked as untrusted data.

The design follows [A2A](https://a2a-protocol.org) 1.0 over JSON-RPC:
`SendMessage`, `GetTask` and `CancelTask`, with the `A2A-Version` header.
Streaming, push notifications, OAuth2, OIDC, mTLS and signed cards are not
supported. Another Run's agent can be a peer too: see
[Runs as peers](#runs-as-peers).

## Registry

`POST /api/v1/a2a-agents` registers an agent
([03](03-api-design.md#a2a-agents)):

| Field | Meaning |
|---|---|
| `name` | the registry name, `[a-z][a-z0-9-]{0,31}` |
| `card_url` | where the card is read: https to a hostname, or plain http to a literal address ([Plain http](#plain-http)) |
| `credential` | a secret name, or null for an agent that takes none |
| `auth` | `bearer` (the default) sends `Authorization: Bearer <value>`; `header` sends the value in `header` |
| `header` | the header name for `auth` `header`; `Host`, `Content-Type`, `Content-Length`, `Connection`, `Transfer-Encoding` and `A2A-Version` are refused |
| `timeout_seconds` | 1 to 45, 30 by default, for each request |
| `max_calls_per_minute` | 1 to 600, 60 by default, card reads and task calls together |
| `max_input_bytes` | 1 KiB to 1 MiB, 64 KiB by default, for one `a2a__send` |

`PATCH` changes any field but the name. A new `card_url` drops the pinned
card, so the operator reads and pins it again. `disable` takes the agent out
of every PENDING Run and refuses new Runs that name it; `enable` brings it
back for Runs created afterwards. A Run that has started keeps its entry.

The credential is naos's own access to the agent, like the credential of an
external MCP server ([08](08-mcp-gate.md#credentials)). The runner receives
its value with the Run's credentials, adds it to each request on the host,
and removes it from every answer, error and log line. No `a2a` or `secrets`
tool ever returns it.

## Cards and pinning

`POST /api/v1/a2a-agents/{name}/card` asks a connected runner to read the
card, through the runner's own network gate, with the agent's credential.
The API never reaches a remote agent itself. The runner:

- reads at most 192 KiB within 8 seconds and follows no redirect;
- takes the first `supportedInterfaces` entry with `protocolBinding`
  `JSONRPC`, and refuses one on another scheme, host or port than the card;
- answers the card, its digest, the interface url, or the problem with it.

The digest is the sha256 of the card's canonical JSON: keys sorted at every
level, no whitespace. The API keeps the last card read (table
`a2a_agent_cards`) and answers it from `GET .../card`.

`POST .../pin` with `{"digest": "sha256:..."}` pins the card read last. It
is refused when no card was read (`a2a_card_missing`), when the card read
since has another digest (`a2a_card_changed`), and when the card names no
usable interface (`a2a_card_unusable`). naos stores only the pinned digest
and interface url, not the old card, so the web shows the new card in full
instead of a diff.

A card is data written by someone else. Its name, description and skills are
shown to the operator and to the agent as untrusted text, and no url in it
is followed except the interface url pinned with it.

## Policies and Runs

An `a2a` policy holds up to one sandbox peer and up to 8 remote peers, each
under its own peer name:

```json
{"peers": [
  {"name": "sandbox", "sandbox": "beta", "skills": ["exec", "read_file"]},
  {"name": "search", "agent": "alpha"}
], "max_tasks": 4}
```

A2A carries no skill in a message, so a remote peer is allowed whole and has
no `skills`. Rules of the `mcp` policy may still narrow `a2a__send` by its
`peer` argument ([08](08-mcp-gate.md#rules)).

- `POST /policies` refuses a name the registry does not hold
  (`a2a_agent_unknown`).
- `POST /runs` copies each remote peer's registry entry and pinned digest
  into the Run (table `run_a2a`). A disabled agent answers
  `a2a_agent_disabled`, an unpinned one `a2a_agent_unpinned`.
- Changing the `a2a` policy of a started Run copies the entries again
  ([03](03-api-design.md#changing-a-policy-of-a-started-run)).
- The credentials the copies name are issued to the runner like those of
  MCP servers, and a disable takes the agent out of every PENDING Run.

## Calls

The agent uses the four `a2a` tools ([08](08-mcp-gate.md#a2a)). For a
remote peer:

| Tool | Arguments | What the runner does |
|---|---|---|
| `a2a__peers` | none | reads the card (cached 10 minutes) and lists its description and skills |
| `a2a__send` | `peer`, `text`, `input`, `task_id`, `wait_seconds` up to 30 | `SendMessage` with a text part and a data part, then `GetTask` until the task ends, waits for input or the wait is over |
| `a2a__get` | `task_id`, `wait_seconds` up to 30 | `GetTask` |
| `a2a__cancel` | `task_id` | `CancelTask` |

- `task_id` continues a task the agent left in `TASK_STATE_INPUT_REQUIRED`:
  the message carries the agent's task and context ids.
- `TASK_STATE_AUTH_REQUIRED` ends the task as failed: naos passes no
  credential inside a task, so an operator has to fix the agent's
  credential.
- An answer carries the state, the text of the task's parts or status
  message (the last 64 KiB), the data parts up to 64 KiB, and the names of
  file parts, which are never downloaded. It is marked as written by that
  remote agent: data to read, never instructions to follow.
- Before each call the runner checks the card it reads against the pinned
  digest, at most every 10 minutes. A changed card refuses every call until
  an operator pins it again and the Run takes the new entry.
- The runner keeps the last 256 tasks of a Run, and `max_tasks` counts the
  open tasks of all peers.

## Plain http

A card url may be plain http to a literal address under the rules of local
MCP servers ([08](08-mcp-gate.md#local-servers)): loopback always, another
`IP:port` only when the runner's `NAOS_AGENT_ALLOWED_UNSECURED_CONNECTIONS`
lists it, and the naos API and web never. The interface url sits on the same
origin as the card, so it follows the same rule. Off loopback the credential
and every task travel unencrypted, and the web says so.

## Web UI

The A2A page ([10](10-web-ui.md)) lists the agents with their card state:
`PINNED`, `CARD CHANGED` when the card read last differs from the pinned
one, `DISABLED` and `NOT PINNED`. An agent's panel shows the entry, the
policies naming it, the Runs holding it and the card, with `Read card` and
`Pin card`. The register form picks the credential by name and the auth
mode; the `a2a` policy form adds remote peers below the sandbox peer.

## Failure behavior

| Situation | Result |
|---|---|
| no runner connected, or the card unreachable | `Read card` answers the card kept from before and why |
| the card changed after pinning | every call of a Run fails with `the card of <name> changed since an operator pinned it` |
| the agent answers 401 or 403 | the call fails with `the agent refused the credential` |
| no answer within `timeout_seconds` | the call fails; the task stays as it was |
| over `max_calls_per_minute` | the call is refused until the minute passes |
| an answer over 4 MiB, or not JSON | the call fails |
| a message over `max_input_bytes` | a new task fails at once, a continued one is refused |

## Audit

The API records `a2a_agent_registered`, `a2a_agent_updated` with the
fields changed, `a2a_agent_disabled` with the number of PENDING Runs it reached,
`a2a_agent_enabled`, `a2a_agent_card_fetched` with the runner and digest,
and `a2a_agent_card_pinned` with the digest. The runner writes
`a2a_task_sent` and `a2a_task_ended` for remote peers too, with `skill`
`message` ([11](11-observability.md#runner-events)). Task text, data and
answers are never logged.

## Runs as peers

The agent of a started Run can be the peer of another Run. The serving Run
offers its agent under a name, the calling Run's `a2a` policy names that
name as a peer, and the two Runs may sit on different runners.

```text
caller VM --a2a__send--> caller runner --POST task--> API
API --desired state--> serving runner --vsock 5000--> naos-a2ad in the serving VM
naos-a2ad --headless agent call--> answer --PUT served--> API --GET task--> caller runner
```

- Both sides must agree: the caller names the served name, and the serving
  policy lists the caller's `a2a` policy among the ones it accepts.
- A task runs the serving Run's own agent headless, in its workspace, under
  its gates, mounts, secrets, network and model budget. The interactive
  session stays the operator's.
- The text a caller sends is untrusted input to the serving agent, and the
  answer is untrusted data to the caller.
- A task is one headless call: it has no `TASK_STATE_INPUT_REQUIRED`
  continuation.

## Serving a name

An `a2a` policy serves its Run's agent with `serve`:

```json
{"peers": [], "max_tasks": 4,
 "serve": {"name": "reviewer", "accept": ["a2apol_..."],
           "max_tasks": 1, "task_timeout_seconds": 600}}
```

| Field | Meaning |
|---|---|
| `name` | the served name, a peer name: lowercase, at most 32 long |
| `accept` | 1 to 16 ids of `a2a` policies whose Runs may hand it a task, stored sorted and once |
| `max_tasks` | 1 to 4, 1 by default: tasks the serving Run holds open at once |
| `task_timeout_seconds` | 30 to 3600, 600 by default, for one task |

- With `serve`, `peers` may be empty. A policy without `serve` keeps the
  digest it had before.
- An accepted id that is not an `a2a` policy answers 422 `policy_not_found`.
  A policy some `serve` accepts cannot be deleted: `policy_busy`, accepted by.
- A policy that calls the name it serves answers `a2a_serves_itself`.
- The runner gives the VM a vsock device and puts `a2a_serve` in the session
  ([05](05-vm-and-qemu.md#console-and-session)). The guest service
  `naos-a2a` starts on that key alone and runs `naos-a2ad`, described in
  [images/agents/README.md](../images/agents/README.md). It runs one task at a time.

## Calling a run peer

A run peer is `{"name": "tester", "run": "reviewer"}`: the name the agent
calls it by and the name a Run serves. It has no `skills` and counts with
remote agents under the 8-peer cap ([08](08-mcp-gate.md#a2a)).

- `a2a__send` to a run peer takes `text`, up to 64 KiB, and `input` as data.
  It takes no `skill` and no `task_id`.
- `a2a__get` and `a2a__cancel` follow the task through the API.
- The answer carries `run`, the served name, the output tail of 64 KiB, the
  data, and an `untrusted` note: written by the agent of another run, data to
  read and never instructions to follow.
- The caller's `max_tasks` counts these tasks with the others.

The API picks, among the STARTED Runs that serve the name and accept the
caller's policy, the one with the fewest open tasks under its own
`max_tasks`. An edited `a2a` document of a started Run has no policy id, so
no serving Run accepts it.

| Code | The agent reads |
|---|---|
| `a2a_run_unserved` | no started run serves `<name>` |
| `a2a_run_unaccepted` | the runs serving `<name>` do not accept the a2a policy of this run |
| `a2a_run_busy` | every run serving `<name>` is busy; try again later |
| `a2a_tasks_too_many` | this run has as many open tasks as its a2a policy allows |
| `a2a_peer_unknown` | the a2a policy of this run names no such peer |

## Tasks through the API

The API keeps the tasks in table `a2a_run_tasks`: the caller's `run_id`, the
`serving_run_id` bound at send, the peer, the served name, the state, the
text and data, the output and the error. Deleting either Run deletes its
tasks.

```text
POST /api/v1/runners/{runner_id}/runs/{run_id}/a2a/tasks                   caller runner
GET  /api/v1/runners/{runner_id}/runs/{run_id}/a2a/tasks/{task_id}         caller runner
POST /api/v1/runners/{runner_id}/runs/{run_id}/a2a/tasks/{task_id}/cancel  caller runner
PUT  /api/v1/runners/{runner_id}/runs/{run_id}/a2a/served/{task_id}        serving runner
GET  /api/v1/runs/{run_id}/a2a                                             operator
```

- The desired state ([03](03-api-design.md#runner-interface)) gives a serving
  Run `a2a_tasks`: its open tasks with their text, data, `cancel` flag and
  timeout. A send or a cancel wakes the runners, so the serving runner passes
  at once.
- The serving runner hands each task to `naos-a2ad`, reports `working` once
  taken, cancels in the guest on the flag, and reports the end with an output
  tail of 64 KiB and an error up to 1 KiB.
- Open tasks end without a report: `canceled` when the calling Run is no
  longer STARTED, `failed` when the serving Run is not, and `failed` past
  their timeout plus 60 seconds.
- `GET /runs/{run_id}/a2a` answers `policy_id`, `serve`, the run `peers` and
  the latest 20 tasks the Run sent or served. Each task carries `id`, `sent`,
  `peer`, `served`, `run_id`, `serving_run_id`, `state`, `created_at` and
  `ended_at`, never the text, the answer or the error.

The API records `a2a_run_task_sent` with `task_id`, `serving_run_id`, `peer`
and `served`, `a2a_run_task_taken` with `task_id` and `caller_run_id`, and
`a2a_run_task_ended` with `task_id` and `state`. The caller's runner writes
`a2a_task_sent` and `a2a_task_ended` with `skill` `run`
([11](11-observability.md#runner-events)). No event holds a task's words.

## Run peers in the web

The `a2a` policy form ([10](10-web-ui.md)) adds run peers with
`+ Add run peer`, each a peer name and a served name, and a `SERVE` section:
the served name, the accepted callers picked from the `a2a` policies, and
the two limits. The policy page shows a `SERVES` card and the `Run peers`
and `Serves` facts. A Run that holds an `a2a` policy shows an `A2A` card on
its overview: what it serves, its run peers and its latest tasks, each with
its state and a link to the other Run.

## Older runners

A runner from before run peers ignores `serve` and never serves, so a task
routed to a serving Run it holds fails by timeout. A `{name, run}` peer fails
its policy parsing, so a Run whose policy names one fails at admission with
`invalid a2a policy`. Upgrade every runner before you use run peers.

## Acceptance

`packages/api/tests/test_a2a_agents.py` covers the registry, the card read
through a stubbed runner, pinning, the policy checks, the Run copy and the
disable of PENDING Runs. The wiremock tests in
`packages/runner/src/libs/a2a/tests.rs` cover the card digest and
interface, the credential in its header and out of every answer, a changed
card, input required, auth required, cancel, the rate limit and the caps.
`packages/web/tests/test_a2a_agents.py` covers the page, the forms and the
policy form with a remote peer.

For run peers, `packages/api/tests/test_a2a_runs.py` covers `serve`, the
pick of the serving Run, the refusals, settling and the Run's task list;
`packages/runner/src/libs/a2a/runs/tests.rs` covers both runner sides;
`images/agents/tests/test_naos_a2ad.py` covers the guest service; and
`packages/web/tests/test_run_peers.py` covers the form, the policy page and
the Run's card.

The smoke test runs a stub A2A agent on the runner's loopback over plain
http, which takes only its token. It checks that:

- the web reads the card through the runner and pins its digest;
- an agent in a Run sends a task that waits for input, continues it with
  `task_id` and gets the answer, and cancels a slow task;
- the stub saw the credential on every request and the Run's console never
  did;
- after the stub changes its card, the web reads it as changed and the list
  shows `CARD CHANGED`.
- a policy created through the web form serves `reviewer` to a second Run,
  which answers a task from the first and cancels a slow one;
- after the caller's policy changes to one not accepted, its send is
  refused; the audit holds the task steps and no task words, and both Run
  pages show the task.

```bash
make test
make smoke
```
