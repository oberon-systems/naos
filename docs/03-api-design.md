# 03 — API Design

## Prompt

Implement the control-plane API as a thin HTTP layer over application/domain services.

## Stack

Python 3.12+, FastAPI, Pydantic, SQLModel. `NAOS_DATABASE_URL` names any
database SQLAlchemy supports. The schema is plain tables with no triggers,
stored procedures or foreign keys, so the same SQL runs everywhere, and
[Alembic](https://alembic.sqlalchemy.org) owns it ([Schema](#schema)). The Run
lifecycle is a [transitions](https://github.com/pytransitions/transitions)
state machine.

## Time and ordering

- Every timestamp, in the database and on the wire, is an integer count of
  seconds since the Unix epoch, UTC.
- Runs carry a unique, increasing `seq`. Runners receive PENDING Runs in
  `seq` order, and `GET /runs` lists them newest first.

## Settings

The API reads its settings from `NAOS_*` environment variables once per
process. List values are JSON. Every route depends only on the values it uses.

| Variable | Default | Meaning |
|---|---|---|
| `NAOS_DATABASE_URL` | required | Database URL, for example `postgresql+psycopg://naos@db.example.com/naos` |
| `NAOS_DATABASE_AUTO_MIGRATE` | `false` | Bring an empty database to head on start ([Schema](#schema)) |
| `NAOS_ALLOWED_MOUNT_ROOTS` | `[]` | Host directories a mount policy may name |
| `NAOS_MASTER_KEYS` | `{}` | JSON object of key id to 64 hex characters; the keys the credentials of a login derive from |
| `NAOS_MASTER_KID` | unset | The key that issues new credentials; unset answers 503 to a login |
| `NAOS_SECRET_KEYS` | `{}` | JSON object of key id to 64 hex characters; the keys that encrypt the stored secrets ([Encryption](#encryption)). Use none of the master keys |
| `NAOS_SECRET_KID` | unset | The key that encrypts new values; without it creating or rotating a secret answers 503 |
| `NAOS_CACHE_URL` | unset | Redis URL where used nonces and refused logins are kept; unset keeps them in the process |
| `NAOS_RUNNER_ENROLLMENT_TOKEN_SHA256` | unset | SHA-256 of the enrollment token; unset closes registration |
| `NAOS_RUNNER_TOKEN_TTL_SECONDS` | `86400` | Runner token lifetime, 60 to 604800 |
| `NAOS_LEASE_TTL_SECONDS` | `60` | Lease extension per heartbeat, 5 to 3600 |
| `NAOS_LEASE_SWEEP_INTERVAL_SECONDS` | `15` | Background lease sweep period, 1 to 3600 |
| `NAOS_RUN_CREDENTIAL_TTL_SECONDS` | `300` | Lifetime of a credential issued to a runner, 60 to 3600 |
| `NAOS_CONSOLE_LIMIT_BYTES` | `8388608` | Console output kept per Run, 4096 to 1073741824 |

## Operator credentials

A person logs in by name and password, and the login does nothing else.
`POST /auth/login` with `{"name", "password"}` answers
`{credential, key, expires_at, must_change}`, a credential that lasts an hour.
The key is derived from the credential with the master key its id names, so the
API stores nothing per credential, and it never travels again. The credential
names the user, so every call it signs acts as that user.

Every operator request carries four headers: `X-Credential`, `X-Timestamp`
(seconds), `X-Nonce` (32 hex characters) and `X-Signature`, the hex HMAC-SHA256
under the key of the method, the path with its query, the timestamp, the nonce
and the SHA-256 of the body, joined by newlines. The path and query are signed
as they travel, percent-encoding left as it is, so `/api/v1/secrets/a%20b` is
signed as written and not as `a b`. The API answers 401 when the
timestamp is more than 300 seconds off, the credential has expired or belongs to
an earlier generation, the signature differs, or the nonce was seen before; a
socket upgrade is signed as a `GET` with an empty body.

`POST /auth/credential`, signed with a live credential, issues a new one. The
credential carries the time of the login it descends from, and no renewal lasts
past twelve hours after that login, so a credential chain ends and the user logs
in again. `POST /auth/logout` ends every credential that user holds, in every
browser and script. `GET /auth/me` answers the user's id, name, features and
whether the password must change.

A refused login answers 401 `login_refused`, whether the name is unknown, the
password wrong or the user disabled. Ten refused logins for one name within 15
minutes lock that name for the rest of the window with 429 `login_locked`.

`naos-api sign METHOD PATH` logs in as `--user` (`NAOS_USER`, `admin` by
default) with the password in `--password-file` (`NAOS_PASSWORD_FILE`, `-` for
stdin) and prints the headers for one request. It sends the password only to an
`https` api, or over `http` to `localhost` or a loopback address, through no
proxy, and follows no redirect:

```bash
curl -fsS -H @<(naos-api sign GET /api/v1/runs --password-file "$NAOS_PASSWORD_FILE") \
  http://127.0.0.1:8080/api/v1/runs
```

## Users and groups

The API keeps its users in its own tables, with
[argon2](https://github.com/hynek/argon2-cffi) password hashes. A new database
holds one user, `admin` with the password `admin`, in the builtin group
`admins`. That password is marked to change: until the user sets another with
`POST /auth/password`, every other route answers 403
`password_change_required`. A password is at least 12 characters.

Any logged-in user reads everything. A change needs a feature, and a user holds
every feature of every group it is in; a missing one answers 403
`feature_required`. `admins` holds every feature, new ones included.

| Feature | Changes it allows |
|---|---|
| `runs.start` | Start a Run, from a profile or by hand |
| `runs.operate` | Stop, delete, attach to and re-police a Run |
| `runs.merge` | Merge or reject what a Run changed, and ask for a checkpoint |
| `profiles.write` | Create, change and delete profiles |
| `policies.write` | Create, change and delete policies |
| `images.write` | Register and delete images |
| `secrets.write` | Create, rotate and delete secrets |
| `mcp_servers.write` | Register, change, disable and enable MCP servers |
| `runners.manage` | Drain and revoke runners |
| `users.manage` | Users, groups and their features |

Everything under `/users` and `/groups` needs `users.manage`:

| Route | What it does |
|---|---|
| `GET /features` | The features a group can grant |
| `GET, POST /users` | List users; create one with a temporary password |
| `GET, PATCH, DELETE /users/{id}` | Read, rename or delete a user |
| `POST /users/{id}/password` | Set a temporary password the user changes at the next login |
| `POST /users/{id}/disable`, `/enable` | Refuse or allow the user's logins |
| `GET, POST /groups` | List groups; create one with its features |
| `GET, PATCH, DELETE /groups/{id}` | Read, rename and re-feature, or delete a group |
| `PUT, DELETE /groups/{id}/members/{user_id}` | Add or remove a member |

A reset, a disable and a delete end the user's credentials at once. The API
refuses with 409 what would lock everyone out or change history:

- `last_admin`: `admins` keeps at least one enabled member;
- `own_account`: no one disables or deletes their own account;
- `builtin_group`: `admins` is never renamed, re-featured or deleted;
- `user_name_taken`, `group_name_taken`: names are unique.

`naos-api reset-password [NAME]` (`admin` by default) does the same reset
without a login, for whoever runs the stack and has no admin left. It runs in the
api container ([13](13-install.md#reset-a-forgotten-password)). It asks for
the password, or reads it from `--password-file` (`-` for stdin), clears the
lock on the name and is audited as `system`.

A rename keeps the id, the groups and the sessions. Every audit event a person
caused names that user, under the name it had then.

## Schema

Alembic owns the schema and every change to it; the api never creates a table
itself. The revisions live in `naos_api/migrations/versions/`, ship in the
wheel and the api image, and run on the connection `NAOS_DATABASE_URL` names.
There is no `alembic.ini`.

On start the api compares the revision in the database with the head it ships:

| Database | What the api does |
|---|---|
| At head | Starts |
| Empty | Upgrades to head when `NAOS_DATABASE_AUTO_MIGRATE` is true, refuses otherwise |
| Behind head | Refuses and names both revisions |
| At a revision it does not know | Refuses and names both revisions |
| Tables but no revision | Refuses and points at `naos-api migrate` |

`NAOS_DATABASE_AUTO_MIGRATE` is on in the tests, `make smoke` and
`make kickstart`, and off by default. A revision the api does not know usually
means a newer api migrated the database, so `migrate` refuses it as well.

| Command | What it does |
|---|---|
| `naos-api migrate`, `make migrate` | Brings the database to head |
| `naos-api downgrade` | Takes the database one revision back |

A database `create_all` built before Alembic took over has tables but no
revision. `naos-api migrate` builds revision `0001` on an empty SQLite,
compares tables, columns, nullability and indexes with it, and stamps the
database at `0001` when they match. When they differ it names the tables and
stamps nothing.

A revision whose change cannot be undone says so in its `downgrade()`, which
then refuses. Revision `0001` goes back to an empty database.

### Changing a model

Until the first stack-wide release no revision is added: a model change edits
`0001`, and a database built from an older `0001` is thrown away. From the
first release on, every model change comes with its own revision in the same
commit. Autogenerate may draft it, and a person reviews it.

`make test` runs every revision from empty to head and back, and fails when
autogenerate finds a difference between head and the models. The `migrations`
pre-commit hook runs the same test whenever the models or the migrations
change.

## Operator routes

Every route under `/api/v1` except the runner's own routes
([Runner credentials](#runner-credentials)) and `/auth/login` takes a
request signed with a user's credential ([Operator credentials](#operator-credentials)).
`GET /runners` and the revoke and drain routes are operator routes. Every
unsigned or wrongly signed request answers 401 before its handler runs, and a
change the user's groups do not grant answers 403 ([Users and groups](#users-and-groups)).

PostgreSQL takes no NUL in a text value, so a request holding one anywhere,
in its path, its query (raw or as `%00`) or as `\u0000` in a JSON body,
answers 422 before any route reads it, and a socket upgrade with one closes
with 1008. The check covers every route, the runner's included. Every
answer carries `Cache-Control: no-store`, since credentials, keys and secret
names travel in them, and a path with a trailing slash answers 404 rather
than a redirect that would echo the request's `Host`.

### Refusals

Every refusal answers `{"error": "<code>", "error_id": "<id>"}` and nothing
else, whatever its status: a code is a short snake_case name such as
`run_not_found` or `policy_busy`, never a sentence and never a value of the
request. The log of the API keeps the text, with the names and ids it
concerns, under the same id, so an operator who reports the id can be helped.
The web words each code itself, and naos-cli prints the code with the id.

The framework's own refusals follow the same shape: an unknown path answers
`http_404`, an unsigned request `not_signed` with its `WWW-Authenticate`
challenge, and a body past the limit `body_too_large`. A request that fails
validation is the one exception: it answers 422 with `detail`, a list of the
fields it refused and why, without their input, so a form can mark each
field. A socket closes with the code as its reason.

## Responsibilities

Own Agents, Images, Profiles, Policies, Runs, Runners, Leases, audit records, and merge requests.

## Suggested endpoints

```text
POST /api/v1/runs
GET /api/v1/runs
GET /api/v1/runs/summary
GET /api/v1/runs/{run_id}
POST /api/v1/runs/{run_id}/stop
POST /api/v1/runs/{run_id}/suspend
POST /api/v1/runs/{run_id}/resume
DELETE /api/v1/runs/{run_id}
POST /api/v1/runs/{run_id}/policies
GET /api/v1/runners
POST /api/v1/runners/{runner_id}/revoke
POST /api/v1/runners/{runner_id}/drain
POST /api/v1/runners/register
POST /api/v1/runners/{runner_id}/heartbeat
GET /api/v1/runners/{runner_id}/runs
GET /api/v1/runs/{run_id}/console
WS /api/v1/runs/{run_id}/attach
POST /api/v1/runners/{runner_id}/runs/{run_id}/console
GET /api/v1/runs/{run_id}/events
GET /api/v1/runs/{run_id}/gates/{gate}
GET /api/v1/runs/{run_id}/merge
POST /api/v1/runs/{run_id}/merge
POST /api/v1/runs/{run_id}/merge/reject
POST /api/v1/runs/{run_id}/checkpoints
GET /api/v1/runs/{run_id}/checkpoints
GET /api/v1/runs/{run_id}/checkpoints/{seq}
POST /api/v1/runs/{run_id}/checkpoints/{seq}/merge
POST /api/v1/runs/{run_id}/checkpoints/{seq}/reject
POST /api/v1/policies
GET /api/v1/policies
GET /api/v1/policies/{policy_id}
DELETE /api/v1/policies/{policy_id}
GET /api/v1/profiles
POST /api/v1/profiles
GET /api/v1/profiles/{profile_id}
PUT /api/v1/profiles/{profile_id}
DELETE /api/v1/profiles/{profile_id}
POST /api/v1/profiles/{profile_id}/runs
POST /api/v1/images
GET /api/v1/images
GET /api/v1/images/{image_id}
DELETE /api/v1/images/{image_id}
POST /api/v1/secrets
GET /api/v1/secrets
GET /api/v1/secrets/{name}
POST /api/v1/secrets/{name}/rotate
PUT /api/v1/secrets/{name}/mount
PATCH /api/v1/secrets/{name}
DELETE /api/v1/secrets/{name}
POST /api/v1/mcp-servers
GET /api/v1/mcp-servers
GET /api/v1/mcp-servers/{name}
PATCH /api/v1/mcp-servers/{name}
POST /api/v1/mcp-servers/{name}/disable
POST /api/v1/mcp-servers/{name}/enable
GET /api/v1/mcp-servers/{name}/tools
GET /api/v1/audit
GET /api/v1/audit/summary
GET /api/v1/audit/{event_id}
```

Do not allow clients to arbitrarily set Run status. Validate legal transitions centrally.

Use transactions for atomic transitions and design mutations to be idempotent.

## Reading runs

`GET /runs` lists newest first and answers with what an operator screen shows
beside the Run itself, resolved by the API rather than by the caller:

| Field | Meaning |
|---|---|
| `seq` | The Run number, unique and increasing |
| `workspace` | The workspace the mount policy names, or null |
| `runner` | `id` and `name` of the runner holding the lease, or null |
| `lease_id` | The lease that fences the Run, or null while it queues |
| `mcp_document` | The registry entries, the rules and the names of the granted secrets the Run holds, as the runner reads them, or null without an `mcp` policy |
| `policy_history` | On `GET /runs/{run_id}` only: every policy change of the Run, oldest first, as `seq`, `kind`, `previous_id`, `policy_id`, the `document` the Run took and `created_at` |
| `profile_id` | The profile the spec was copied from, or null |
| `merge` | `changed` and `conflicts` of the collected diff, or null |
| `suspended_at`, `suspended_by` | When and by whom the Run was suspended, or null ([Suspending runs](#suspending-runs)) |
| `started_at` | When the Run reached STARTING, or null while it queues |
| `finished_at` | When it reached a terminal state, or null |

`started_at` and `finished_at` bracket the Run; `created_at` is when it was
queued, so the two never have to be told apart afterwards. The whole page
costs a fixed number of queries, whatever its length.

`status` filters by one status and `state` by the set a screen offers:
`active` is STARTING, STARTED, STOPPING and COLLECTING, `queued` is PENDING,
`waiting_merge` and `failed` are themselves. CANCELLED belongs to no state and
shows up unfiltered.

`GET /runs/summary` is the fleet at a glance, in one call: `counts` per
status, `open` for the non-terminal ones, `oldest_pending_at`, `failed_24h`
and `last_failure_reason`, the reason of the newest failure in that window.

`GET /runs/{run_id}/gates/{gate}` is what one gate did for one Run, counted
from the audit on every read and never stored. `gate` is `model`, `network`,
`shell` or `mcp`.

`GET /runs/{run_id}/a2a` is what the Run serves, its run peers and the
latest 20 tasks it sent or served, never their words
([16](16-a2a-agents.md#tasks-through-the-api)).

For `model` it answers the policy the Run holds now, `policy_id` (null for a
temporary edit) and its `document`, `configured_at` of the latest
`model_policy_configured`, `calls`, `denied`, `input_tokens` and
`output_tokens` summed over the Run's `model_call` events, and `refusals`, the
last five denied calls newest first, each with `id`, `at`, `provider`, `model`
and `category`. The budget itself is in the model policy
([12](12-model-gateway.md#budget-and-rate)).

`groups` are the calls by `provider` and `model`, each with `calls`,
`denied`, `input_tokens`, `output_tokens`, `slowest_ms` and `last_at`, denied
ones first and at most 200 of them; `groups_total` counts them all. `minutes`
are the calls by UTC minute and `provider`, oldest first and at most the
newest 2000, each with `at`, the start of the minute, `requests`, `denied`,
`input_tokens` and `output_tokens`. The calls themselves are read from
`GET /audit` with `run_id`, the event `model_call` and `decision`.

For `network` it answers the policy the Run holds now, `policy_id` (null for a
temporary edit) and its `document`, `configured_at` of the latest
`network_policy_configured`, `allowed` and `denied` over the Run's
`network_allowed` and `network_denied` events, and `hosts`. A host is one
`host`, `protocol` and `rule` the gate decided on, with its `allowed` and
`denied` counts and `last_at`, denied ones first and at most 200 of them;
`hosts_total` counts them all. The requests themselves are read from
`GET /audit` with `run_id` and those two events.

For `shell` it answers the policy the Run holds now, `policy_id` (null for a
temporary edit or no policy) and its `document`, `configured_at` of the latest
`shell_policy_configured`, `roots`, the guest paths of the Run's mounts and
never a host path, `allowed` and `denied` over the Run's `shell_allowed` and
`shell_denied` events, `called`, the capabilities those events name, and
`groups`. A group is one `capability` and `path` with its `allowed` and
`denied` counts and `last_at`, denied ones first and at most 200 of them;
`groups_total` counts them all. The calls are read from `GET /audit` with
`run_id` and those two events.

For `mcp` it answers the policy the Run holds now, `policy_id` (null for a
temporary edit) and its `mcp_document` as `document`, `configured_at` of the
latest `mcp_policy_configured`, `calls` and `denied` over the Run's `mcp_call`
events, and `secret_reads`: each granted secret the agent read, as `name` and
`reads`, counted from the allowed `secret_read` events. A value is never part
of it.

`secrets` is every name the agent asked for, granted or not, with `reads`,
`refused` and `last_at` from its `secret_read` events. `groups` are the calls
by `server`, `tool` and `resource`, each with `calls`, `denied`, `slowest_ms`
and `last_at`, denied ones first and at most 200 of them; `groups_total`
counts them all. `minutes` are the calls by UTC minute and `server`, oldest
first and at most the newest 2000, each with `at`, `calls` and `denied`.

`budgets` covers each allow rule of the held document that carries
`max_calls` or `max_calls_per_minute`: `rule` is its index, `spent` the calls
it charged, `peak` the most it charged in one UTC minute, `refused` the calls
denied once its budget was spent, and `since` the time it began to count. A
rule kept the same across a policy change keeps what it spent, as the broker
does, so `since` is the start of the Run unless the rule came with a change.
A call belongs to the document the broker held at the time, which it takes
at the first `mcp_policy_configured` after the change.

The calls are read from `GET /audit` with `run_id`, the event `mcp_call`,
`decision` and `server`. The gate events are `mcp_policy_configured`,
`mcp_attached`, `mcp_rejected`, `mcp_credentials_updated` and
`policy_changed` with kind `mcp`; neither `mcp_attached` nor `mcp_rejected`
names a server, so the servers a Run held come from its `policy_history`.

## Console

The runner ships the output of a VM's console tty as it appears
([04](04-runner-design.md#console)). The API keeps it per Run, up to
`NAOS_CONSOLE_LIMIT_BYTES`, and accepts it only from the runner whose lease
holds the Run.

`GET /runs/{run_id}/console` answers with the whole log as `text/plain`, and
with the text of it rather than the screen it drew: escape sequences and the
lines that hold nothing else are stripped, and a report that only redrew the
screen is never stored in the first place. The serial stream keeps no time, so
each line starts with the UTC time the API received the chunk the line began
in, as `2026-01-01T00:00:00Z  naos login: naos`.

`WS /runs/{run_id}/attach` is the live view. Its upgrade is signed like any
operator request, writes a `console_attached` audit event with actor
`operator`, sends the stored log so far as binary frames, or nothing of it
with `?replay=none`, and then every byte the runner reads, raw - redraws and lone echoed spaces included, since a
terminal needs all of them and only the store is normalised. Nothing is held
for a terminal that is not open. The socket closes once the Run has left
STOPPING and every byte was sent. Every five seconds it checks its credential
again and closes with 1008 once a logout or the credential's expiry has ended
it.

A viewer speaks back. A text frame is the grid it asks for,
`{"cols": n, "rows": n, "view": "panel" | "window" | "terminal", "take": bool}`, and the answer carries
`driving`, which says whether this viewer holds the guest's one size. A binary
frame is what its operator typed, and it reaches the guest only from the viewer
that is driving. A frame with `take` moves the claim to its viewer whatever kind
it is: a terminal sends it when its operator opens it or clicks into it, and its
periodic frames only keep a claim it already holds. The claim ages out after
fifteen seconds, so closing the terminal that held it frees the keyboard.
Taking it writes one `console_typing` event naming the kind of viewer; the keys
themselves are never stored or audited, though whatever the guest echoes back
stands in the log like any other output. A keys frame over 64 KiB closes the
viewer with 1009, and a grid frame over 1 KiB is ignored.

`panel` and `window` are the two terminals of the web, and `terminal` is
naos-cli ([14](14-cli.md#console)). A terminal client attaches with
`?replay=none`: the log so far would scroll past in its own terminal, so it
starts at the live end. Every frame with `take` sends the size to the runner
with `"redraw": true`, so the guest draws the screen again at that size.

`WS /runners/{runner_id}/runs/{run_id}/console` is the runner's own socket,
authorized by its bearer token and refused unless its lease holds the Run. The
runner sends binary frames of eight bytes of offset followed by the console
bytes at that offset, and the API answers `{"offset": n}` with how far it now
holds. The API sends the size as `{"cols": n, "rows": n}`, with `"redraw": true`
when a viewer took the keyboard, and the driver's keys
as binary frames, which the runner writes into the VM's console socket. The
console report of [04](04-runner-design.md#console) stays the fallback for a
runner whose socket is down; both carry offsets, so neither loses a byte. A
frame with no bytes after its offset is skipped unanswered. What waits to go to
the runner is capped at 1 MiB, and a viewer whose keys or size would pass that
cap is closed with 1013, since the runner has stopped reading.

```bash
path=/api/v1/runs/run_0123456789abcdef0123456789abcdef/attach
wscat -c "wss://api.example.com$path" \
  $(naos-api sign GET "$path" --api https://api.example.com | sed 's/^/-H /')
```

### Direct console

A runner can serve its consoles to naos-cli itself, so the keys and the screen
skip the API. It is off until an operator with `runners.manage` turns it on:

```text
GET /runners/{runner_id}/direct-console
PUT /runners/{runner_id}/direct-console   {"enabled": true, "address": "alpha-01.example.com", "port": 7443}
```

The address is what naos-cli dials, a host name or an IP, and the port is
1024 to 65535. The heartbeat answer then carries `"direct_console": {"port": n}`,
and the runner's next heartbeat names the sha256 of its certificate as
`"direct_console": {"fingerprint": "..."}`. Each change writes
`direct_console_set`.

`POST /runs/{run_id}/attach/direct` needs `runs.operate` and a STARTED Run on a
runner that is on and has named its certificate; otherwise it answers 409 with
`direct_console_off` or `direct_console_run_not_running`. It answers
`{"address", "port", "fingerprint", "ticket", "expires_at"}`. The ticket is
good once, for 30 seconds, for that Run on that runner; the API keeps only its
sha256.

The runner hands the ticket back over its console socket as
`{"direct": sid, "ticket": t}`. The API redeems it, checks that the login
behind it still holds, writes `console_attached` with `"mode": "direct"` under
the user, and answers `{"direct": sid, "attached": true, "user": name}` or
`{"direct": sid, "refused": reason}`. From then on the attach shares the claim
with every other viewer: its grid frames come as
`{"direct": sid, "cols": n, "rows": n, "take": bool}`, its first keys wait for
`{"direct": sid, "typing": true}`, which writes `console_typing` with
`"mode": "direct"`, and the size frames to the runner name the `owner` that
drives. Every five seconds the API checks the login, `runs.operate` and the
setting, and ends the attach with `{"direct": sid, "end": reason}` once one
fails. The login, not the credential, bounds it: a direct attach outlives the
hour of the credential that asked for the ticket, up to the 12 hours of the
login.

## Listing runners

`GET /runners` answers with every runner, newest first: its `status` (`live`,
`stale` or `revoked`), the `capacity` of its last heartbeat, the `runs` it
holds as `id`, `seq` and `status`, `last_heartbeat_at`, the `lease_acquired_at`
and `lease_expires_at` window, `revoked_at` and `drained_at`. `capacity`
outlives the lease, so the slots of a runner that stopped answering are still
known.

`placement` repeats what the runner reported with the `address` the API saw
it from, and `heartbeat_seconds` how often it beats; both are empty until
the runner reports them. `lease_id` names the live lease, or for a stale runner its latest lease, whose
deadline is `lease_lapsed_at`. The token is described by its windows only:
`token_expires_at`, `token_rotates_at` (the first heartbeat past half the
lifetime gets a replacement) and `prev_token_expires_at` while the previous
token is still accepted. No token value or hash is part of the answer.

## Revoking and draining runners

`POST /runners/{runner_id}/revoke` refuses the runner's tokens from then on and
ends its live lease at once. Runs on that lease fail with `runner revoked`,
PENDING Runs assigned to it go back to the queue, and a Run of that runner
waiting for its merge fails too, since its changes stay on a host that can no
longer take a lease. The agent fences its VMs as on any lost lease.

`POST /runners/{runner_id}/drain` keeps the runner and its lease, but assigns
it no new Run; the Runs it holds finish as usual. A drained runner offers no
free slot, and a Run pinned to it is refused with 422.

Both answer with the runner as `GET /runners` lists it, 404 for an unknown
runner, and repeat harmlessly. Draining a revoked runner returns 409. A
revoked agent registers again under a new identity while its enrollment token
is valid ([04](04-runner-design.md#lease-fencing)).

`GET /runs?runner={runner_id}` lists the Runs that any lease of that runner
held, newest first. `GET /audit?order=desc` reads the trail newest first, so
a screen can show the latest entries of one runner. `GET /audit?decision=`
keeps the events whose `decision` is `allow` or `deny`, the calls of the mcp
and model gates, and `GET /audit?server=` the mcp calls of one server.

## Deleting runs

`DELETE /runs/{run_id}` answers 204 for a finished Run and records
`run_deleted`. Its console, merge and policy changes go with it; the audit
trail stays. A Run that has not finished answers 409: stop it first.

## Idempotency

- `POST /runs` requires an `Idempotency-Key` header. The same key with the same
  spec returns the existing Run with 200; with another spec it returns 409.
- `POST /runs/{run_id}/stop` returns the current Run when there is nothing to
  stop.
- `POST /policies` deduplicates by content: the same document returns
  the existing policy with 200.
- `POST /profiles/{profile_id}/runs` takes an `Idempotency-Key` like
  `POST /runs`; the key also covers the profile, so reusing it for another
  profile returns 409.
- `POST /profiles` with a taken name and the same spec returns the existing
  profile with 200, with another spec 409. `PUT /profiles/{profile_id}` with
  the stored spec is a no-op.
- Transitions are compare-and-swap on the expected status. A repeated
  transition that already happened is a no-op.
- `POST /images` with the same `id`, `version`, `digest` and `url` returns the
  existing image with 200. The same `id` or `digest` with other values
  returns 409.

## Policies

One endpoint creates every kind of policy. `kind` discriminates the body, and
`document` is validated against that kind:

```bash
curl -fsS "$api/api/v1/policies" -d '{"kind": "network", "document": {"allow": [{"protocol": "https", "host": "example.com"}]}}'
```

The API resolves the document into its canonical form before storing it, so
equivalent documents share one digest and therefore one id. Ids carry the kind:
`mntpol_`, `netpol_`, `shellpol_`, `mcppol_`, `modelpol_`, `a2apol_`,
`browserpol_`.

A policy may carry a `name`, lowercase letters, digits, `.`, `_` and `-`, at
most 64 characters and unique within its kind. Nothing overwrites a stored
policy: a changed document is another policy with another id. A name that
another policy of the kind holds is 409, and so is a second name for a
document that already has one. An unnamed policy takes the name of a later
`POST` with the same document, and `policy_named` records it.

A Run names a policy per kind under `spec.mounts`, `spec.network`, `spec.shell`,
`spec.mcp`, `spec.model`, `spec.a2a` and `spec.browser`, and the spec never
changes after that. An unset `a2a` or `browser` is left out of the stored spec
and of every answer, so a spec stored before the kind keeps its digest.
`spec.model` is required: a VM gets its model gateway only when it boots
([12](12-model-gateway.md#transport)), so a Run without one could never take
a model later, and `POST /runs` answers 422. A profile may leave it out, but a
Run started from that profile is refused the same way. The
runner receives the resolved document as a snapshot rather than
the id. For `mcp` that snapshot is the Run's own, taken when the Run is
created ([MCP servers](#mcp-servers)) and again when an operator changes the
policy ([Changing a policy of a started Run](#changing-a-policy-of-a-started-run)). The network document is described in [06](06-network-gate.md), the
shell document in [07](07-shell-gate.md), the MCP document in
[08](08-mcp-gate.md), the model document in [12](12-model-gateway.md), the
a2a document in [08](08-mcp-gate.md#a2a). A Run with an `a2a` policy takes
the sandbox profile its peer names as it stands then
([Sandbox profiles](#sandbox-profiles)), and a name no profile holds answers
422 `sandbox_profile_not_found`; its remote peers take their registry entries
([A2A agents](#a2a-agents)). An `a2a` policy may also serve its Run's agent
to other Runs and name run peers ([16](16-a2a-agents.md#runs-as-peers)). The browser document, and how a Run takes
it, is in [17](17-browser.md#browser-policy).

`GET /policies` lists the policies newest first, `limit` (1 to 100, default
100) at a time from `offset`; `kind` narrows it to one kind, and `q` to the
policies whose id, digest or name holds the substring, ignoring case. Each policy, here and in `GET /policies/{policy_id}`, carries
`profiles`, the ids of the profiles naming it now, and `runs_open` and
`runs_total`, the Runs that hold it now, not terminal and ever. A network
policy a sandbox profile names cannot be deleted either, and the 409 names
the profile. An `a2a` policy another policy's `serve` accepts cannot be
deleted either, and the 409 names it as accepted by.
`GET /profiles?policy=` and `GET /runs?policy=` list those profiles and Runs.
The web form reads the list to offer a policy per kind.

`DELETE /policies/{policy_id}` answers 204 and records `policy_deleted`. It
answers 409 while a profile names the policy or a Run that has not finished
holds it, with `policy_busy`; the policy's read counts them in `profiles`
and `runs_open`. A
finished Run keeps the id of a deleted policy. A
`model` policy is stored only when every provider's `credential` is the name
of an existing secret; another name answers 422.

A Run, and a change of its `mcp` or `model` policy, answers 422 when the `mcp`
policy grants a credential naos uses itself: a provider's or a registry
server's. The token of a provider with `subscription: true` is the one
exception: the Run needs the harness `claude` and a mount path on that
secret, and the runner mounts it with no grant of the `mcp` policy
([12](12-model-gateway.md#subscription)).

These three refusals answer their code like every other
([Refusals](#refusals)).

| `error` | Refused when |
|---|---|
| `secret_granted_to_naos` | the `mcp` policy grants a credential naos uses itself |
| `subscription_needs_claude` | a subscription goes with a harness other than `claude` |
| `subscription_token_not_mounted` | the secret of a subscription has no mount path |

## Changing a policy of a started Run

An operator edits the policy of a gate while the Run works, without a restart.
`POST /api/v1/runs/{run_id}/policies` takes `kind` and exactly one of:

- `document`, the edited document. By default it is temporary: validated
  like `POST /policies`, it belongs to this Run alone, creates no policy and
  has no id. With `save` true it is stored as a policy first, under `name`
  when one is given, and the Run holds that policy;
- `policy_id`, a policy that is already stored.

The policy a Run or a profile uses is never overwritten either way: an edit
changes this Run only, and a saved edit is a new policy.

```bash
curl -fsS "$api/api/v1/runs/$run/policies" -d '{"kind": "mcp", "document": {"rules": [{"server": "alpha", "tool": "search", "effect": "allow"}]}}'
curl -fsS "$api/api/v1/runs/$run/policies" -d '{"kind": "mcp", "save": true, "name": "alpha-search", "document": {"rules": [{"server": "alpha", "tool": "search", "effect": "allow"}]}}'
curl -fsS "$api/api/v1/runs/$run/policies" -d '{"kind": "mcp", "policy_id": "mcppol_0123456789abcdef0123456789abcdef"}'
curl -fsS "$api/api/v1/runs/$run/policies" -d '{"kind": "shell", "document": {"allow": ["read_file", "grep"]}}'
curl -fsS "$api/api/v1/runs/$run/policies" -d '{"kind": "network", "document": {"allow": [{"protocol": "https", "host": "example.com"}]}}'
curl -fsS "$api/api/v1/runs/$run/policies" -d '{"kind": "model", "policy_id": "modelpol_0123456789abcdef0123456789abcdef"}'
```

| Answer | When |
|---|---|
| 200 with the Run | the Run holds the policy from now on, or already held exactly it |
| 404 | the Run does not exist |
| 409 | the Run is not STARTED, or the `name` to save under is taken |
| 422 | `kind` is `mount`, the policy does not exist or is of another kind, the document is invalid, belongs to another kind or names an unknown or disabled server, or `save` or `name` comes without what it needs |

For `mcp` the API resolves the registry at that moment and replaces the
Run's `mcp_document`, so the next desired state carries the new servers,
rules, credentials and granted secrets. `spec.mcp` keeps the policy the Run
was created with. Every change adds a row to `policy_history`, where
`policy_id` is null for a temporary document, and writes `policy_changed`
([11](11-observability.md)). The runner applies the change on its next
reconcile pass ([08](08-mcp-gate.md#live-changes)).

For `network`, `shell` and `model` the document is resolved like
`POST /policies` resolves it. The Run keeps it in the `policy_history` row of the change, and
the desired state carries the document of the latest row of that kind, or the
policy the Run was created with when there is none. `spec.network`,
`spec.shell` and `spec.model` keep that first policy. The runner swaps the
rules ([06](06-network-gate.md#live-changes)), the capabilities
([07](07-shell-gate.md#live-changes)) or the providers
([12](12-model-gateway.md#live-changes)) on its next reconcile pass; the
mount policy never changes. The credentials of the desired state follow the
held `model` document, so the key of a provider that was taken away is no
longer issued.

## Grants

An agent asks for one host, shell capability or MCP server while its Run
works ([08](08-mcp-gate.md#grants)); the runner sends the request up as a
`grant_requested` event and the API files it in `run_grants`, one row per
request with its `seq` within the Run. An operator answers it here.

| Route | Feature | What it does |
|---|---|---|
| `GET /runs/{run_id}/grants` | any | the requests of the Run, oldest first |
| `POST /runs/{run_id}/grants/{grant_id}/allow` | `runs.operate` | allows a pending request; the body is `{"mode": "once"}`, `timed` or `run` |
| `POST /runs/{run_id}/grants/{grant_id}/deny` | `runs.operate` | denies a pending request |
| `POST /runs/{run_id}/grants/{grant_id}/revoke` | `runs.operate` | takes an allowed grant back |
| `GET /grant-settings` | any | the grant window in minutes, who set it and when |
| `PUT /grant-settings` | `policies.write` | sets the window, `{"window_minutes": 1..1440}` |

```bash
curl -fsS "$api/api/v1/runs/$run/grants"
curl -fsS "$api/api/v1/runs/$run/grants/$grant/allow" -d '{"mode": "timed"}'
curl -fsS -X PUT "$api/api/v1/grant-settings" -d '{"window_minutes": 30}'
```

A grant's `status` is `pending`, `allowed`, `denied`, `used`, `expired`,
`revoked` or `refused`, the last with a `code`. A `timed` grant takes the
window that holds when it is allowed, as `expires_at`; a later change of the
window leaves it alone. The window lives in `grant_settings`, one row, and
is 60 minutes until an operator changes it. `decided_by` and `updated_by`
keep the user's name. `GET /runs` and `GET /runs/{run_id}` carry
`grants_pending`, the count of the Run's requests that wait.

| Refusal | When |
|---|---|
| 404 `grant_not_found` | the Run has no such request |
| 409 `grant_not_pending` | allow or deny of a request already answered |
| 409 `grant_not_active` | revoke of a grant that is not in force |

A request the API refuses on arrival is stored as `refused` with its code:
`grant_invalid` for a malformed target, `host_*` for a host that cannot be
used, `mcp_server_unknown` or `mcp_server_disabled`, `grant_limit` past 3
pending or 32 in force, `grant_repeated` for one already pending or in
force, and `grant_run_not_started`. The desired state carries the grants of
the Run and the policies with the grant rules appended; a grant expires when
its window ends or its Run leaves STARTED, and a deleted Run takes its rows
with it.

## Profiles

A profile is a named, reusable Run spec without `image` and `runner`: the
`harness`, the `runtime`, the six policy references, `merge` and `timeout`. A
Run copies the profile and never references it, so a later update reaches no
started Run.

`harness` is the agent the Run starts: `goose`, `claude`, `gemini`, `opencode`,
`pi`, `codex` or `kimi`, and `goose` when it is not set. The default is left out of the stored
spec and of every answer, so a spec stored before the choice keeps its digest,
and naming `goose` is the same as naming nothing. Any other name is 422. The
image and the runner have to know the agent ([05](05-vm-and-qemu.md#agent)); a Run on an
image whose manifest leaves the agent out is refused ([Agents of an image](#agents-of-an-image)). A runner or an
image older than the choice ignores it and starts goose, so upgrade the API,
the runner and the image together.

- `POST /profiles` takes `name` and `spec`; `name` matches
  `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$` and is unique. The policies it names
  must exist, otherwise it returns 422.
- `GET /profiles` lists by name; `q` matches a substring of the name or the id,
  ignoring case. Each profile carries `active_runs`, the Runs copied from it
  that are not terminal, `active_run` with `id`, `seq` and `status` of the
  oldest of them, `last_run_at`, null when it never ran, and `runs_total`
  and `runs_24h`, the Runs copied from it ever and in the last day.
- `PUT /profiles/{profile_id}` takes a new `spec`. While any Run copied from
  the profile is not terminal it returns 409 naming that Run; the check and
  the write are one statement.
- `DELETE /profiles/{profile_id}` answers 204. While any Run copied from the
  profile is not terminal it returns 409 naming those Runs, with the same
  one-statement check as the update. Runs keep `profile_id` and their own
  spec after the profile is gone.
- `POST /profiles/{profile_id}/runs` takes `image` and an optional `runner`
  and creates a PENDING Run from the stored spec. The Run records the profile
  it was copied from.
- `GET /runs?profile=` lists the Runs copied from a profile, and
  `GET /audit?profile_id=` returns its created, updated and deleted events
  and every event of those Runs.
- A gate the spec leaves at `null` has no policy, and nothing passes it.

A Run spec may name a `runner` id. The Run is then offered to that runner only;
unset lets any runner claim it. An unknown or revoked runner returns 422.

## Sandbox profiles

A sandbox profile is the preset of a Run's sandbox
([15](15-sandbox.md#sandbox-profiles)): an image tagged `sandbox`, a recipe,
the runtime, a build and a run network policy and the limits. Ids are
`sbxprof_<32 hex>`, names follow the profile rule, and writes need
`profiles.write`.

- `POST /sandbox-profiles` takes `name` and `spec`, with the recipe as text
  of at most 64 KiB. It answers 201, or 200 with the stored profile when the
  name already holds the same spec; another spec under that name is 409
  `sandbox_profile_conflict`. An image without the `sandbox` tag is 422
  `sandbox_image_not_sandbox`, and a network policy that does not exist 422.
- The stored spec names the recipe by its digest, and
  `GET /sandbox-recipes/{digest}` reads the text back.
- `GET /sandbox-profiles` lists by name with `q`, `limit` and `offset`; a
  profile here and in `GET /sandbox-profiles/{profile_id}` carries `digest`,
  `recipe`, the text, and `policies`, the ids of the `a2a` policies naming
  it.
- `PUT /sandbox-profiles/{profile_id}` takes a new `spec`. A Run keeps the
  profile as it was taken, so an update never waits for one.
- `DELETE /sandbox-profiles/{profile_id}` answers 204, and 409
  `sandbox_profile_named` while an `a2a` policy names the profile.

Runners report the branches they build ([Runner interface](#runner-interface)),
and the API keeps one row per runner and key:

- `GET /sandbox-branches` lists them newest first, narrowed by `runner` and
  `profile`, with the profile, the image and recipe digests, `status`
  (`building`, `ready` or `failed`), `size_bytes`, `exit_code`, the last
  8 KiB of the log in `log_tail`, `built_at` and `used_at`.
- `DELETE /sandbox-branches/{runner_id}/{key}` needs `runners.manage` and
  answers 204, or 404 `sandbox_branch_not_found`. The runner drops the file
  once no sandbox holds it, and the next Run that needs it builds it again.

The API records `sandbox_profile_created`, `sandbox_profile_updated`,
`sandbox_profile_deleted`, `sandbox_branch_reported` when a branch changes
status, and `sandbox_branch_deleted`.

## MCP servers

The registry is the catalog of MCP servers of the stack. The rules of an
`mcp` policy name servers by registry `name` ([08](08-mcp-gate.md#rules));
the url, the credential and the limits live on the registry entry
([08](08-mcp-gate.md#external-servers)).

- `POST /api/v1/mcp-servers` registers an external server: `name`, `url`,
  optional `credential`, `timeout_seconds` and `max_calls_per_minute`. It
  answers 201, 409 for a name that is taken and 422 for a field that breaks
  the rules of [08](08-mcp-gate.md#external-servers). The url is https to a
  hostname, or plain http to a literal address, which the runner decides on
  ([08](08-mcp-gate.md#local-servers)).
- `GET /api/v1/mcp-servers` pages like `GET /policies` (`limit`, `offset`) and lists the external servers newest first, then
  the built-in ones. `GET /api/v1/mcp-servers/{name}` answers one or 404.
- `PATCH /api/v1/mcp-servers/{name}` takes any of `url`, `credential`,
  `timeout_seconds` and `max_calls_per_minute`; `credential` may be null,
  the others may not. An empty body gets 422.
- `POST /api/v1/mcp-servers/{name}/disable` sets `disabled_at` and takes the
  server out of every PENDING Run. `POST .../enable` clears it. Both are
  no-ops when nothing changes.
- `GET /api/v1/mcp-servers/{name}/tools` answers the tools the server
  lists, for the suggestions of the policy form: `server`, `tools` with
  `name` and `description`, `runner_id`, `listed_at` and `live`
  ([08](08-mcp-gate.md#listing-the-tools-of-a-server)). A built-in server
  answers its own tools at once.
- The built-in servers `shell`, `network` and `secrets` are listed with
  `kind` `built-in` and no url. Registering, changing, disabling or enabling
  one gets 409. A rule may name one, for the tools it has.

Each external server carries `id`, `name`, `kind` `external`, `url`,
`credential`, `timeout_seconds`, `max_calls_per_minute`, `disabled_at`,
`created_at`, `updated_at` and `policies`, the ids of the `mcp` policies
whose rules name it. A built-in server carries `policies` too.

Every server also carries `runs`: the open Runs holding it, as `run_id`,
`seq`, `status` and `current`. An external server is held while the Run's
copy lists it, and `current` says whether that copy still equals the entry; a
built-in server is held while an allow rule names it.
`GET /api/v1/mcp-servers/{name}` adds `calls`, counted from the `mcp_call`
events since midnight UTC: `today`, `denied_today`, the `last` call with `at`,
`tool`, `resource` and `decision`, and the `last_failure` with `id`, `at` and
`category`. A failure is a call the server or the broker refused, not one a
rule denied; the list answers `calls` as null.

`POST /policies` validates the rules of an `mcp` document and answers 422
for a server the registry does not hold, an unknown tool or argument of a
built-in server, an invalid pattern and a rule that can never match
([08](08-mcp-gate.md#rules)). It stores the rules in a fixed order, so
equivalent documents share one digest. `POST /runs` copies the registry
entry of every server an allow rule names into the Run beside the rules, so
a later `PATCH` never reaches a Run that exists. A name that is unknown or
disabled at that moment gets 422. A Run without an `mcp` policy has no rules
and so no tools at all.

A disable reaches only Runs that are still PENDING and removes the server's
entry, never a rule: from STARTING on a Run keeps the entry it has until an
operator changes its policy. The runner reads the desired state again after its
claim and starts the Run from that answer, so a disable that lands before the
claim is always in effect.

`credential` is a secret name and never a value. It is naos's own access to
that server: the runner gets the value with the Run's credentials, and the
agent never lists or receives it.

## A2A agents

The registry of remote A2A agents an `a2a` policy may name as peers
([16](16-a2a-agents.md)). Writing needs the feature `a2a_agents.write`.

- `POST /api/v1/a2a-agents` registers one: `name`, `card_url`, optional
  `credential`, `auth` (`bearer` or `header`), `header`, `timeout_seconds`,
  `max_calls_per_minute` and `max_input_bytes`
  ([16](16-a2a-agents.md#registry)). It answers 201, 409
  `a2a_agent_name_taken`, and 422 for a field out of range, a header auth
  without a header or a credential (`a2a_header_missing`), a bearer auth with
  a header (`a2a_header_unused`) and a header the runner sets itself
  (`a2a_header_reserved`). The card url follows the url rules of MCP
  servers ([MCP servers](#mcp-servers)).
- `GET /api/v1/a2a-agents` pages with `limit` and `offset`, newest first.
  `GET /api/v1/a2a-agents/{name}` answers one or 404
  `a2a_agent_not_found`.
- `PATCH /api/v1/a2a-agents/{name}` takes any field but the name;
  `credential` and `header` may be null, the others may not. A new
  `card_url` drops the pinned card and the card read. An empty body gets 422
  `a2a_agent_change_empty`.
- `POST .../disable` sets `disabled_at` and takes the agent out of every
  PENDING Run; `POST .../enable` clears it. Both are no-ops when nothing
  changes.
- `POST .../card` asks a connected runner to read the card over the content
  socket ([04](04-runner-design.md#content)) and keeps it; with no runner
  answering it returns the card kept before, `live` false and the
  `failure`. `GET .../card` returns the kept card. Both answer `agent`,
  `card`, `digest`, `interface_url`, `problem`, `runner_id`, `fetched_at`
  and `pinned_digest`.
- `POST .../pin` with `digest` pins the card read last
  ([16](16-a2a-agents.md#cards-and-pinning)); 422 `a2a_card_missing`,
  `a2a_card_changed` or `a2a_card_unusable` otherwise.

Each agent carries its fields, `card_digest`, `interface_url`, `pinned_at`,
`disabled_at`, `created_at`, `updated_at`, `policies`, the ids of the `a2a`
policies naming it, and `runs`, the open Runs holding it with `run_id`,
`seq`, `status` and `current`, as for MCP servers.

`POST /policies` refuses an `a2a` document naming an agent the registry does
not hold (`a2a_agent_unknown`). `POST /runs` copies each remote peer's entry
and pinned digest into the table `run_a2a`, and refuses a disabled agent
(`a2a_agent_disabled`) or one without a pinned card
(`a2a_agent_unpinned`). The desired state carries the copy as the Run's
`a2a` document, and the credentials it names among the Run's
`credentials`.

## Secrets

A secret is a value a registry server or a model policy names as its
credential, or an `mcp` policy grants to the agent
([08](08-mcp-gate.md#secrets)), always by `name`. The API stores it encrypted ([Encryption](#encryption)) and never
returns its value: no response, error or audit event carries it.

- `POST /api/v1/secrets` takes `name`, `value` and an optional `expires_at`
  and `mount`, and answers 201 with the secret as `GET` reads it. A name that already
  exists gets 409.
- `name` matches `^[a-z0-9][a-z0-9._-]{0,63}$`. `value` is 1 to 8192
  characters of visible ASCII, spaces, tabs and line breaks, so a JSON key
  file fits, and not only whitespace. Anything else gets 422.
- `GET /api/v1/secrets` lists by name and takes `q`, matched against the
  name, the id and what names the secret, `state` and `used`.
- `GET /api/v1/secrets/{name}` returns one secret with its `runs`, or 404.
- `POST /api/v1/secrets/{name}/rotate` takes a new `value` and sets
  `rotated_at`. The name and the id stay, and the next issue to a runner
  carries the new value; a Run holding the old one keeps it until its TTL.
- `PUT /api/v1/secrets/{name}/mount` takes `mount`, a guest path or null for
  not mounted, and records `secret_mount_changed`.
- `PATCH /api/v1/secrets/{name}` takes `expires_at` only, a timestamp or
  null for never.
- `DELETE /api/v1/secrets/{name}` answers 204. While anything in `named_by`
  or `held_by` exists it answers 409 `secret_busy` and records
  `secret_delete_refused`.

`mount` is the path of a file in the guest, at most 255 characters, below
`/run/secrets` or `/home/naos`. Its parts hold letters, digits, `.`, `_` and
`-`, and none is `.` or `..`. Below `/home/naos` the first part cannot be one
that holds settings of the agents or the login shell, such as `.claude`,
`.config` or `.bashrc`. Anything else gets 422. A path grants nothing: the
Run's `mcp` policy has to grant the secret
([08](08-mcp-gate.md#mounted-files)).

Each secret carries these fields beside `id`, `name`, `expires_at`,
`created_at`, `rotated_at` and `mount`:

| Field | Meaning |
| --- | --- |
| `state` | `valid`, `expiring` within 7 days, or `expired` |
| `named_by` | `kind` `reg` with the registry server `id` and its name in `server`, `kind` `model` with the model policy `id` and the provider in `server`, or `kind` `grant` with the `mcp` policy `id` and `server` null |
| `held_by` | The PENDING, STARTING and STARTED Runs it was issued to: `run_id`, `seq`, `status`, `profile_id` |
| `runs` | `GET` of one secret only: every Run it was ever issued to, with `issued` count and `last_at` |

`GET /api/v1/audit?secret=<name>` returns the secret's own events, the
`secret_read` events of the runners and the `credentials_issued` events that
name it.

### Encryption

`secrets.value` always holds encrypted text, never the value itself:

```text
v1.<key id>.<base64url of nonce, ciphertext and tag>
```

- The cipher is AES-256-GCM with a random nonce. The format version, the key
  id and the id of the secret are bound in, so text moved to another secret
  or changed in any way does not open.
- The model refuses to store text that is not in this form, and nothing reads
  a value as plain text. A value that does not open is not issued: the log
  names the secret and the reason, and the other secrets still reach their
  Runs. To recover it, put its key back or rotate the secret.
- A value is opened only to be issued to a runner.
- To change the key, add a new one to `NAOS_SECRET_KEYS`, name it in
  `NAOS_SECRET_KID` and restart the API. Rotate every secret, then remove the
  old key. A rotation always uses the key `NAOS_SECRET_KID` names.
- Keep a copy of the keys apart from the database backups. Without its key a
  value is lost. Whoever holds both the database and the keys can read every
  secret.

Revision `0004` encrypts the values older releases stored as plain text, in
one transaction. When there are secrets and no key it stops and changes
nothing. Its downgrade stores plain text again. No API may run during
either: an older one takes encrypted text for a value.

Plain text from before the migration can stay in older backups, and in the
database's freed space and write-ahead log. Rotate every secret after the
migration.

## Images

The API keeps the catalog of images a Run may boot: what to boot and where to
download it from. It stores no image bytes; the runner downloads the file
itself and trusts the digest, not the host. The project builds its own images
as described in [packer/README.md](../packer/README.md), but an image may come
from anyone.

- An operator registers an image with `POST /api/v1/images` and a body of
  `id`, `version`, `digest` and `url`. The API answers 201 and never contacts
  the url.
- `name`, `size_bytes` and `built_at` are optional facts the operator states.
  The API checks their shape only; nothing measures or verifies them.
- The url must use https and must not carry credentials; any other url gets
  422.
- Every field is immutable: no endpoint or service rewrites a row, like the
  Run spec. The same `id` or `digest` with any other value gets 409.
- `DELETE /images/{image_id}` removes the row and answers 204. While a Run
  that has not ended boots the image it answers 409 `image_busy`; the
  image's read counts them in `runs_open`.
  A delete writes the audit event `image_deleted`; Runs that ended keep the
  `id` and `digest` in their spec.
- The API registers nothing on its own. `make kickstart` registers the
  project's newest release on a stand whose catalog is empty and never held
  an image, see [dev/stack/README.md](../dev/stack/README.md).
- `GET /images` adds `runs_open` and `runs_total`, the Runs that boot the
  image now and ever. `GET /runs?image=` lists those Runs, and
  `GET /audit?image_id=` returns the registration, the delete and every event
  of them.
- `POST /runs` requires a registered image with the same `id` and `digest`,
  otherwise it returns 422.

### Agents of an image

The image build writes `naos-agents-<version>.json` next to the qcow2: the
`sha256` of the qcow2, the `console` the image logs `naos` in on, its
`tags`, and the `agents` it installed, each with `name`, `title`, `apis` (the dialects of the
providers whose models it can start on) and `subscription`. The release
publishes the file with the image.

- `POST /images` takes that file as an optional `manifest`. Its `sha256` must
  be the digest of the image and each agent is named once, otherwise 422.
- The API keeps the agents in the table `image_harnesses`, one row per image
  and agent, written with the image and never changed. A delete of the image
  removes its rows in the same transaction. The same image with other agents
  gets 409, like any other fact.
- Every image answer carries `agents`, sorted by name, or null when the image
  was registered without a manifest.
- `console` is `hvc0`, the virtio console, or `ttyS0`, the serial port of
  images built before it. A manifest without one states `ttyS0`. The API
  keeps it in the table `image_consoles`, written and deleted like the agents,
  and every image answer carries it, `ttyS0` for an image registered without a
  manifest. The desired state hands it to the runner as `console` of each Run
  ([05](05-vm-and-qemu.md#console-and-session)), so an image on `hvc0`
  registered without its manifest boots with a console nobody logs in on.
- `checkpoint` is true when the guest freezes its workspace disk on the
  control port, which a merge while the Run keeps going needs. A manifest
  without it states false. The API keeps the images that can in the table
  `image_checkpoints`, written and deleted like the agents, and every image
  answer carries it. A checkpoint of a Run on any other image answers 409
  `checkpoint_image_cannot_freeze`.
- `tags` says what the image is for: `agent` for an image a Run boots,
  `sandbox` for the base of a sandbox profile. A manifest without them states
  `agent`, and an `agent` image states at least one agent while any other
  needs none. A tag is lowercase letters, digits and dashes, at most 32 long,
  and a manifest names at most 8, each once. The API keeps them in the table
  `image_tags`, written and deleted like the agents, and every image answer
  carries them sorted, `["agent"]` for an image registered without a manifest.
  `GET /images?tag=sandbox` lists only the images with that tag, and
  `POST /runs` refuses an image without `agent` with 422
  `run_image_not_agent`.
- `POST /runs` and a change of the model policy of a started Run refuse with
  422 an agent the image does not list, and a start model
  ([12](12-model-gateway.md#start-model)) whose provider speaks no api of the
  agent. An image without a manifest is not checked: the VM refuses an agent
  it lacks when it boots.

## Merge

The operator side of a WAITING_MERGE Run. All three answer with `run_id`,
`entries`, `decision`, `conflicts`, `report` and `updated_at`.

- `GET /api/v1/runs/{run_id}/merge` returns the collected diff and where
  the merge stands, or 404 before the diff arrives.
- `POST /api/v1/runs/{run_id}/merge` takes `paths` and optional
  `resolutions`, a map of a selected path to `skip`, `take` or `export`. A
  selection that does not fit the diff gets 422, and a Run that is not
  waiting or already has a pending decision gets 409.
- `POST /api/v1/runs/{run_id}/merge/reject` is a decision with no paths:
  the Run completes and the workspace stays as it is.

```bash
curl -fsS "$api/api/v1/runs/$run/merge" -d '{"paths": ["notes.txt"], "resolutions": {"notes.txt": "take"}}'
```

`WS /api/v1/runs/{run_id}/merge/entries/{index}/content` reads the content of
one file entry of the diff, while the Run waits for its merge and after it. It
takes a signed operator socket, refuses a directory, a symlink, a rejected entry and
an index past the diff, and writes a `merge_content_viewed` audit event with
the `path` and `index`, never the bytes. Each text frame asks for one range,
`{"side": "host" | "agent", "offset": n, "length": n}`, with a length up to
262144 bytes.

A binary frame answers it: one byte for the side (0 host, 1 agent), eight bytes
of offset, eight bytes of the side's whole size, then the bytes. A side that has
no such file, the host of a `created` entry or the agent of a `deleted` one,
answers with a text frame `{"side", "offset", "absent": true}`, and a range the
runner cannot read with `{"side", "offset", "error"}`. There is no size cap:
the viewer asks for the next range as it scrolls.

The API reads nothing itself. It forwards each range to the runner that holds
the Run's changes over that runner's own socket, and only while the runner
holds a live lease ([04](04-runner-design.md#content)).

## Checkpoints

A checkpoint merges what a STARTED Run changed so far while the Run goes on
([09](09-overlay-and-merge.md#checkpoints)). Asking for one and deciding it
need `runs.merge`.

- `POST /api/v1/runs/{run_id}/checkpoints` asks for the next checkpoint and
  answers 201 with it in `requested`. Each refusal is a 409 with its code
  ([Refusals](#refusals)):

  | Code | Why |
  |---|---|
  | `checkpoint_run_not_started` | the Run is not STARTED |
  | `checkpoint_run_suspended` | the Run is suspended |
  | `checkpoint_workspace_read_only` | the Run has no `rw` workspace |
  | `checkpoint_merge_never` | the merge policy is `never` |
  | `checkpoint_image_cannot_freeze` | the image's manifest does not say `"checkpoint": true` |
  | `checkpoint_open` | the Run already has a checkpoint `requested`, `collecting` or `waiting` |

- `GET /api/v1/runs/{run_id}/checkpoints` lists the checkpoints of a Run by
  `seq`, each with `status`, the `changed`, `sensitive` and `skipped_before`
  counts once the diff is in, `conflicts`, `decided` and `reason`.
- `GET /api/v1/runs/{run_id}/checkpoints/{seq}` answers with `run_id`, `seq`,
  `status`, `entries`, `decision`, `conflicts`, `report`, `reason`,
  `created_at` and `updated_at`.
- `POST .../checkpoints/{seq}/merge` takes `paths` and `resolutions` as the
  final merge does, with the same 422 for a selection that does not fit. A
  checkpoint that is not `waiting`, or already has a decision, gets 409
  `checkpoint_not_waiting`.
- `POST .../checkpoints/{seq}/reject` ends an open checkpoint that has no
  decision yet, and the Run goes on. A decision is never taken back: the
  runner may already be writing it.

`WS /api/v1/runs/{run_id}/checkpoints/{seq}/entries/{index}/content` reads one
file entry of a checkpoint like the merge socket above, from the copy the
runner took, and writes `checkpoint_content_viewed` with `seq`, `path` and
`index`.

```bash
curl -fsS -X POST "$api/api/v1/runs/$run/checkpoints"
curl -fsS "$api/api/v1/runs/$run/checkpoints/1"
curl -fsS "$api/api/v1/runs/$run/checkpoints/1/merge" -d '{"paths": ["notes.txt"]}'
```

## Suspending runs

A suspended Run stays STARTED while the runner holds its VM paused
([05](05-vm-and-qemu.md#suspend)). Both routes need `runs.operate`, answer
with the Run and wake its runner.

- `POST /api/v1/runs/{run_id}/suspend` keeps who suspended the Run and when in
  `run_suspensions`, writes `run_suspended` and sets `suspended` in the
  desired state ([Runner interface](#runner-interface)). A Run already
  suspended answers as it is.
- `POST /api/v1/runs/{run_id}/resume` deletes that row and writes
  `run_resumed`; a Run that is not suspended answers as it is.

| Code | Status | Why |
|---|---|---|
| `suspend_run_not_started` | 409 | the Run is not STARTED |
| `checkpoint_open` | 409 | a suspend while the Run has a checkpoint open; the guest could not freeze its disk |

The suspension ends with STARTED: a stop, a failure or a lapsed lease delete
the row, and the stop powers the VM down. A suspended Run keeps its slot and
its credentials, and its grants run on: a timed one still ends when its window
does. Nothing ends a suspension but a resume or the end of the Run.

```bash
curl -fsS -X POST "$api/api/v1/runs/$run/suspend"
curl -fsS -X POST "$api/api/v1/runs/$run/resume"
```

## Runner interface

Runners use the same API under `/api/v1/runners`. A runner token is not an
operator principal and opens nothing outside its own runner.

```text
POST /api/v1/runners/register                                enrollment token
POST /api/v1/runners/{runner_id}/heartbeat                   runner token
GET  /api/v1/runners/{runner_id}/runs                       runner token
POST /api/v1/runners/{runner_id}/runs/{run_id}/transition  runner token
POST /api/v1/runners/{runner_id}/runs/{run_id}/diff        runner token
POST /api/v1/runners/{runner_id}/runs/{run_id}/merge       runner token
POST /api/v1/runners/{runner_id}/runs/{run_id}/checkpoints/{seq}/collecting  runner token
POST /api/v1/runners/{runner_id}/runs/{run_id}/checkpoints/{seq}/diff        runner token
POST /api/v1/runners/{runner_id}/runs/{run_id}/checkpoints/{seq}/merge       runner token
POST /api/v1/runners/{runner_id}/runs/{run_id}/checkpoints/{seq}/fail        runner token
POST /api/v1/runners/{runner_id}/events                      runner token
PUT  /api/v1/runners/{runner_id}/branches/{key}               runner token
WS   /api/v1/runners/{runner_id}/content                     runner token
WS   /api/v1/runners/{runner_id}/wake                        runner token
POST /api/v1/runners/{runner_id}/runs/{run_id}/a2a/tasks     runner token
GET  /api/v1/runners/{runner_id}/runs/{run_id}/a2a/tasks/{task_id}         runner token
POST /api/v1/runners/{runner_id}/runs/{run_id}/a2a/tasks/{task_id}/cancel  runner token
PUT  /api/v1/runners/{runner_id}/runs/{run_id}/a2a/served/{task_id}        runner token
```

### Runner credentials

- Registration takes the enrollment token as a Bearer credential. The API
  holds only its SHA-256 in `NAOS_RUNNER_ENROLLMENT_TOKEN_SHA256`; while that
  is unset, registration is closed.
- Registration returns a random runner token once. The API stores its SHA-256
  and expires it after `NAOS_RUNNER_TOKEN_TTL_SECONDS`, 86400 by default.
- Past half its lifetime a heartbeat returns a replacement. The previous
  token stays valid until its own expiry, and a heartbeat made with it gets a
  fresh replacement, so a lost response never locks the runner out.
- A runner token used on another runner's path gets 403.
- Once the operator revokes a runner, both of its tokens get 401.

### Leases

- A runner holds at most one live lease. A heartbeat extends it by
  `NAOS_LEASE_TTL_SECONDS`, 60 by default; a heartbeat after expiry opens a
  new lease with a new id.
- Expiry is detected on every runner call and by a background sweep every
  `NAOS_LEASE_SWEEP_INTERVAL_SECONDS`. PENDING Runs of the expired lease
  return to the pool; STARTING, STARTED, STOPPING and COLLECTING Runs become
  FAILED with the reason `runner lease expired`. WAITING_MERGE Runs stay, and
  the next lease of the same runner takes them over, since only that runner
  holds their changes.
- A heartbeat assigns unassigned PENDING Runs up to the capacity the runner
  reports, and that capacity is kept on the runner. It may also carry
  `interval_seconds`, how often the runner beats, and `placement`, which
  registration takes too (see [Runner placement](#runner-placement)). Each assignment is
  compare-and-swap, so a Run never lands on two leases.
- `GET .../runs` returns the desired state: every non-terminal Run on the
  live lease, with its spec, the `image_url` of its image, the resolved
  policy documents, `credentials` and `merge`, the merge decision of a
  WAITING_MERGE Run or null, `checkpoint`, the open checkpoint of the Run
  with its `seq`, `status` and `decision`, or null, and `images`, the digest of every registered
  image, so the runner can drop the cached images that are no longer listed.
- A Run with an `a2a` policy also carries `sandbox`: the sandbox profile as
  the Run took it, with the image and its url, the recipe text, the network
  documents, the limits and the `branch_key`. `branches` lists the keys the
  runner keeps: those it reported and those its Runs are about to build. It
  drops every other branch no sandbox holds.
- A Run whose `a2a` policy serves also carries `a2a_tasks`, the open tasks
  other Runs handed it ([16](16-a2a-agents.md#tasks-through-the-api)).
- A Run with a `browser` policy also carries `browser`: the policy as the
  Run took it, with the image and its url, the runtime, the network document
  and the limits ([17](17-browser.md#browser-policy)).
- `PUT .../branches/{key}` reports one branch: the profile, the image and
  recipe digests, `status`, `size_bytes`, `exit_code`, `log_tail`,
  `built_at` and `used_at`.
- `credentials` maps each secret the Run's MCP snapshot and model policy name to `value` and
  `expires_at`, only for PENDING, STARTING and STARTED Runs, so the start that
  follows a claim already has them. `secrets` does the same for the secrets
  the Run's `mcp` policy grants to the agent, and one `credentials_issued`
  event names both. A missing or expired secret is left out,
  and `expires_at` is at most `NAOS_RUN_CREDENTIAL_TTL_SECONDS` away, so a
  runner that loses its lease loses its credentials with it.
- `mounts` maps each secret the `mcp` policy grants, and naos does not use
  itself, to its guest path if it has one. An expired secret stays in it
  without a value. It is a field of its own because a released runner refuses
  unknown fields beside a value.

### Wake

A runner holds `WS .../wake` for as long as it runs. After every operator
request other than a read that goes through, the API sends `wake` to every
runner holding the socket, and the runner makes a pass at once instead of at
its next heartbeat, so a new Run starts without waiting. The socket carries
nothing else, and a runner without it still finds every change at its next
heartbeat.

### Runner placement

`placement` is what the agent says about where it runs: `host`, `zone`,
`platform`, `version` and up to 16 `labels`. The API refuses a request
whose placement carries a control character or a label outside
`[A-Za-z0-9._-]`, since these values reach an operator's screen. It records
the peer address it saw the request from as `address`. A heartbeat without
`placement` keeps the last one.

### Runner transitions

A runner may only make these transitions; any other pair gets 409.

| From | To |
|---|---|
| PENDING | STARTING |
| STARTING | STARTED |
| STARTED | STOPPING |
| STOPPING | COLLECTING |
| STARTING, STARTED, STOPPING, COLLECTING, WAITING_MERGE | FAILED, with a reason |

Every transition names the lease and is compare-and-swap on both the status
and the lease. A stale lease gets 409, a Run held by another runner gets 404,
and repeating a transition that already happened is a no-op.

### Merge reports

A runner never sets WAITING_MERGE or COMPLETED itself; it reports what it did
and the API moves the Run ([09](09-overlay-and-merge.md#merge)).

- `POST .../diff` takes `lease_id` and the collected `entries`, at most
  100000. It stores the diff once, flags what a checkpoint left out
  ([09](09-overlay-and-merge.md#left-out-before)), applies the merge policy and moves a
  COLLECTING Run to WAITING_MERGE; a repeated report is a no-op.
- `POST .../merge` takes `lease_id` and `outcome`. `applied` carries the
  `applied`, `skipped`, `exported` and `backed_up` paths and completes the
  Run. `conflict` carries `conflicts`, each a `path` and a `reason`, keeps
  the Run waiting and clears the decision.
- The checkpoint routes name the checkpoint by `seq` and take `lease_id`.
  `collecting` moves it from `requested`. `diff` takes `entries`, flags what
  an earlier checkpoint left out, applies the merge policy and moves it to
  `waiting`, or straight to `applied` when nothing changed. `merge` takes the
  same `outcome` as above: `applied` ends the checkpoint, `conflict` keeps it
  `waiting` and clears the decision. `fail` takes a `reason` and ends it as
  `failed`; the Run stays STARTED. A repeated `collecting`, `diff`, `fail`
  or applied `merge` is a no-op.

### Audit events

`GET /api/v1/runs/{run_id}/events`, `GET /api/v1/audit` and its `summary`
and `{event_id}` read the audit trail, and `POST .../events` takes the runner's own events; the catalogue and
the schemas are in [11](11-observability.md#audit-trail).

Secrets must never be returned accidentally.

Acceptance: invalid input, forbidden transitions, duplicate requests, and immutable policy behavior are tested.
