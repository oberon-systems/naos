# 08 — MCP Gate

## Prompt

Implement MCP access as a per-Run broker.

Architecture:
Agent -> MCP Gate -> External MCP/Service

Policy controls:

- allowed MCP servers;
- tools/methods;
- resources;
- credential reference;
- timeout;
- usage limits.

Unknown server/method/resource -> DENY.
Credential unavailable -> DENY.
Gate/provider failure -> DENY.

Keep credentials outside the VM where possible.

Audit server, method/tool, safe resource identifier, decision, duration, and error category. Never log secrets.

Test allowed and unauthorized calls, credential expiry/leakage, duplicates, timeout, and provider failure.

## Transport

The agent reaches the broker over one channel, which the boot probe exercises
on every start:

```text
agent -> naos-mcp (stdio) -> naos-mcpd -> /run/naos/mcp -> virtio-serial naos.mcp -> mcp.sock -> runner
```

Only one process can open the port, and an agent can start more than one MCP
client, so `naos-mcpd` opens it for all of them. `naos-mcp` is `socat` between
its stdio and the socket of `naos-mcpd`. Nothing inside the VM makes an access
decision or holds a credential: `naos-mcpd` runs as `naos` like the agent, and
the runner decides every request. `naos-mcpd` only routes messages:

- It gives each request an id no other request has, and returns the answer to
  its client under the id the client sent. Nothing else in a message changes.
- It translates the id in `notifications/cancelled`, and drops one that names
  no open request of that client.
- It passes a notification of the runner to every client that sent
  `initialize`.
- It answers a message that is not a JSON-RPC 2.0 request itself, with the
  errors below, since an answer without an id could not be routed.
- It disconnects only the client that sends a line longer than 1 MiB, before
  or after the new id.

When the runner closes the port, `naos-mcpd` ends with all its clients, and
OpenRC starts it again. `naos-mcp` waits up to ten seconds for it.

Messages are newline-delimited JSON-RPC 2.0, the MCP stdio framing:

| Message | Answer |
|---|---|
| `initialize` | a new session with no `id` used yet, since a client that opens the port itself counts its ids from the start; the requested protocol version when supported, else the latest; `tools` capability, and `resources` when the MCP policy allows any, both with `listChanged`; server `naos` |
| `tools/list` | the tools the gates grant and some rule could allow |
| `tools/call` | a tool result, see [Calls](#calls) |
| `resources/list`, `resources/read` | see [Resources](#resources); `-32601` without resources in the policy |
| `ping` | an empty result |
| a JSON-RPC 2.0 message without an `id` | nothing |
| a request `id` already used in this session | error `-32600`; `naos-mcpd` never reuses one |
| any other method | error `-32601` |
| a line that is not JSON | error `-32700` |
| JSON that is not a JSON-RPC 2.0 request | error `-32600` |

A line longer than 1 MiB ends the session, because the guest is untrusted and
an unbounded line would buffer without limit. So does a session that sends more
than 65536 requests, because every request id is remembered. The runner
reconnects on its next reconcile pass, as it does after a restart: QEMU keeps
the socket listening for as long as the VM runs.

## Tools

The broker serves the gates the runtime registered for the Run and nothing
else. Every tool belongs to a server, the name a [rule](#rules) uses:

| Tool | Server | Listed when | Gate |
|---|---|---|---|
| `read_file`, `list_dir`, `grep`, `git_status`, `git_diff` | `shell` | the shell policy grants that capability | [07](07-shell-gate.md) |
| `http_request` | `network` | the network policy has an allow rule | [06](06-network-gate.md) |
| `secrets__list`, `secrets__get` | `secrets` | a rule allows `list` or `get` | [Secrets](#secrets) |
| `grants__request`, `grants__list` | `grants` | a rule allows `request` or `list` | [Grants](#grants) |
| `a2a__peers`, `a2a__send`, `a2a__get`, `a2a__cancel` | `a2a` | the `a2a` policy names a peer and a rule could allow the tool | [A2A](#a2a) |
| `browser__navigate`, `browser__snapshot` and 10 more | `browser` | the Run has a `browser` policy and a rule could allow the tool | [17](17-browser.md#tools) |
| `<server>__<tool>` | `<server>` | the server lists it | [External servers](#external-servers) |

A tool is listed only when some rule could allow a call of it as well. A Run
without an `mcp` policy has no rules, so it sees an empty list and every call
is denied, whatever its shell and network policies grant. Listing is a
convenience, not the check: a call the rules allow still reaches its gate,
which may deny it and writes its own audit event.

## Rules

An `mcp` policy is a list of rules, and the broker checks every call against
them before it reaches a gate or leaves the host:

```json
{
  "rules": [
    {"server": "alpha", "tool": "*", "effect": "allow", "max_calls": 500},
    {"server": "alpha", "tool": "delete_*", "effect": "deny"},
    {"server": "alpha", "tool": "search", "effect": "deny",
     "arguments": {"scope": {"equals": "admin"}}},
    {"server": "alpha", "resource": "docs://alpha/", "effect": "allow"},
    {"server": "shell", "tool": "read_file", "effect": "allow",
     "arguments": {"path": {"prefix": "/naos/alpha/"}}},
    {"server": "network", "tool": "http_request", "effect": "allow",
     "arguments": {"method": {"schema": {"enum": ["GET", "HEAD"]}},
                   "url": {"regex": "https://example\\.com/.*"}}}
  ]
}
```

| Field | Rule |
|---|---|
| `server` | a registered external server, or `shell`, `network` or `secrets` (tools `list` and `get`) |
| `tool` | an exact tool name; `*` for every tool of the server; or a stem ending in `*`, such as `drop_*`, for every tool that starts with it, external servers only |
| `resource` | a URI prefix instead of `tool`; external servers only |
| `effect` | `allow` or `deny` |
| `arguments` | a constraint per argument name, at most 16; tool rules only |
| `max_calls_per_minute` | 1 to 600, allow rules of a tool only |
| `max_calls` | 1 to 1000000 for the whole Run, allow rules of a tool only |

A rule matches a call when the server and the tool match and every
constraint holds. An argument the call does not carry never satisfies a
constraint. A constraint is exactly one of:

| Constraint | Holds when |
|---|---|
| `equals` | the argument is this JSON value |
| `prefix` | the argument is a string under it: it starts with the prefix, which, when it ends in a letter, digit, `-` or `_`, is followed by nothing or by `/`, `\`, `?`, `#` or `:`; it holds no `.` or `..` segment and no `%` before its query |
| `regex` | the argument is a string the pattern matches as a whole |
| `schema` | the argument fits the schema fragment |

A `resource` prefix matches a URI by the same rule. `file:///docs` therefore
takes `file:///docs/a` and not `file:///docs-private/a`, `https://example.com`
does not take `https://example.com.evil.example/`, while `https://www.` still
takes every `www.` host. A percent escape
in the path matches no prefix of either effect, since an upstream may decode
it into a separator or a dot segment; the call then falls to the default
deny.

The schema fragment is a subset of JSON Schema: `type`, `enum`, `const`,
`minimum`, `maximum`, `minLength`, `maxLength`, `pattern`, `items`,
`properties`, `required` and `additionalProperties`. A `pattern` matches
anywhere in the string, as in JSON Schema. Patterns run in linear time, so
lookaround, backreferences, conditionals, atomic groups and possessive
quantifiers are refused.

The decision is the same for built-in and external servers:

1. A matching `deny` rule wins over any `allow`.
2. Otherwise the first matching `allow` rule with budget left is charged and
   the call goes on to its gate or server.
3. Otherwise the call is denied: no rule allows it, or the budget of every
   rule that does is spent.

A whole server is one rule with `tool` `*`, and narrower rules sit beside it.
A denied call spends no budget. Budgets live with the Run, not with the
session, and the per-minute budget of the registry entry still applies to an
external server on top of them.

The API stores the rules in a fixed order with every default filled in and
duplicates dropped, so equivalent documents share one digest. A rule is
named by its index in that stored list, in the tool error and in the audit.
`POST /policies` answers 422 for:

- a server the registry does not hold, or a rule naming both a tool and a
  resource, or neither;
- an unknown tool or argument of a built-in server, a resource rule on one,
  or a constraint its argument can never satisfy, such as a prefix on an
  object;
- an allow rule on `secrets` that is not `list` or a grant by exact name
  ([Secrets](#secrets));
- an invalid pattern or a schema keyword outside the subset;
- a budget on a `deny` rule or on a resource rule;
- an `allow` rule that an unconstrained `deny` of the same server always
  covers;
- allow prefixes of two servers that overlap.

## Calls

`tools/call` parses the arguments strictly, builds one gate request and waits
for it. Unknown argument fields are refused, and so is a missing or mistyped
one.

| Tool | Arguments | Text of a successful result |
|---|---|---|
| `read_file` | `path` | the file, which must be UTF-8 |
| `list_dir` | `path` | a JSON array of `name`, `kind`, `size` |
| `grep` | `path`, `pattern` | a JSON array of `path`, `line`, `text` |
| `git_status`, `git_diff` | `path` | the git output |
| `http_request` | `method`, `url`, optional `headers` and `body` | a JSON object of `status`, `headers`, `body`; the body must be UTF-8 |
| `secrets__list` | none | a JSON array of the granted names |
| `secrets__get` | `name` | the value of that secret |

`http_request` accepts `GET`, `HEAD`, `POST`, `PUT`, `PATCH`, `DELETE` and
`OPTIONS`. It refuses the `Host`, `Connection`, `Transfer-Encoding`,
`Content-Length` and any `Proxy-*` header. The gate pins the connection to the
addresses it authorized for the URL host, so a `Host` header would otherwise
reach a different virtual host behind the same address.

## Failure behavior

Every failure denies, and the agent can tell a malformed call from a refused
one:

| Outcome | Answer |
|---|---|
| unknown tool or server, invalid arguments, refused method or header | error `-32602` |
| the gate denies or fails | result with `isError: true` and the gate's reason |
| the call runs longer than 45 seconds, or the server's `timeout_seconds` | result with `isError: true`, `call timed out` |
| a file or response body that is not UTF-8 | result with `isError: true` |
| a rule denies, no rule allows, or a rule budget is spent | result with `isError: true` and `denied by rule N`, `no rule allows this call` or `budget of rule N is spent` |
| the server budget spent | result with `isError: true` |
| a missing or expired credential, or the server answers 401 or 403 | result with `isError: true` |
| the server answers another error status, a JSON-RPC error or nothing usable | result with `isError: true` |

A gate reason never carries a host path or a subprocess's output
([07](07-shell-gate.md)). The broker timeout sits above the limits of the gates
themselves and bounds what they do not, such as a DNS lookup that never
returns; a `grep` walk stops as soon as its call has ended, timeout included.
An upstream's error text is redacted before it is cut to 200 characters, and
a secret is redacted in object keys as well as values. A policy document
that does not parse fails with `the document does not parse`, never the
parser's own text. Gate budgets live with the Run, so a new session does not
reset them.

## External servers

External servers are registered once, in the registry of the API
([03](03-api-design.md#mcp-servers)). The rules of an `mcp` policy name them.

When a Run is created the API copies the registry entry of each server an
`allow` rule names and puts it beside the rules. The broker reads this
document, and it stays as it is for the Run even when the registry changes
later, until an operator changes the policy of the Run
([Live changes](#live-changes)):

```json
{
  "servers": [
    {
      "name": "alpha",
      "url": "https://mcp.example.com/mcp",
      "credential": "alpha-token",
      "timeout_seconds": 30,
      "max_calls_per_minute": 60
    }
  ],
  "rules": [
    {"server": "alpha", "tool": "search", "effect": "allow",
     "arguments": {}, "max_calls_per_minute": null, "max_calls": null}
  ]
}
```

| Field | Set by | Rule |
|---|---|---|
| `name` | registry | `^[a-z0-9][a-z0-9-]{0,31}$`, unique, not `shell`, `network` or `secrets`; it prefixes the tool names |
| `url` | registry | https to a hostname, or plain http to a literal address ([Local servers](#local-servers)); no userinfo, query or fragment |
| `credential` | registry | the name of a secret, or `null` |
| `timeout_seconds` | registry | 1 to 45, default 30 |
| `max_calls_per_minute` | registry | 1 to 600, default 60, for `tools/call` and `resources/read` |

A policy names only registered servers, and a Run is refused while one of
them is unknown or disabled. Disabling a server takes its entry out of the
document of every Run that has not started and leaves the rules, so a rule
index means the same in the Run as in its policy. The broker of such a Run
does not know the name and denies the call before anything leaves the host.

An allow prefix of one server must not be a prefix of another server's, so a
URI routes to at most one server.

The broker speaks Streamable HTTP only. Each server gets its own network gate
built from its URL, which allows https to that host and nothing else
([06](06-network-gate.md)), or plain http to that one address
([Local servers](#local-servers)). The session opens on first use with `initialize`
and `notifications/initialized`, carries `Mcp-Session-Id` and
`MCP-Protocol-Version` afterwards, and opens again once when the server
answers 404. A JSON or `text/event-stream` answer is accepted.

### Local servers

An MCP server on the runner's own host, such as a code graph, rarely has
https or a domain. A server url may therefore be plain http to a literal
address: `http://127.0.0.1:8765/mcp` or `http://[::1]:8765/mcp`, never a
name, `localhost` included.

- The API takes any such address except link-local, multicast, unspecified
  and broadcast ones; it cannot know the runner, so it decides nothing more.
- The runner decides on every call, from its own settings
  ([04](04-runner-design.md#configuration)): loopback (`127.0.0.0/8`, `::1`)
  always, another address only when `NAOS_AGENT_ALLOWED_UNSECURED_CONNECTIONS`
  lists exactly that `IP:port`. The API cannot widen it. `install-runner.sh`
  asks for the list on a first install at a terminal
  ([13](13-install.md#install-a-runner)).
- The API and the web UI of naos are refused whatever the list says: their
  `host:port` from `NAOS_AGENT_API_URL` and `NAOS_AGENT_WEB_URL`, and their
  ports on any loopback address. A naos service reached at another address of
  its host is not recognized, so do not list one.
- Redirects are not followed, the environment's proxy is ignored, and the
  answer has the limits of any server. The audit names the target as
  `IP:port` under the rule `unsecured`, or the reason it was refused.
- Loopback means the host of the runner that claims the Run, so a Run that
  calls one should name its `runner` ([03](03-api-design.md#profiles)).
- Outside loopback the credential and everything the agent sends travel
  unencrypted. `http_request`, the model gateway and image downloads keep
  their own rules: none of them reaches such an address.
- The web UI tags such a server `plain http` and, off loopback, warns that
  its credential and calls travel unencrypted ([10](10-web-ui.md)).

The agent is untrusted, and a code graph server holds records other sessions
act on. Allow only the read tools the agent needs, pin the project with an
argument rule where the server takes one (and check what a call without that
argument does), and never grant tools that save or drop memories, plans or
prompts.

A session belongs to one Run. Two Runs that name the same server open two
sessions, and the broker closes the sessions of a Run with an HTTP `DELETE`
when the Run stops, fails to start, is destroyed or loses its lease
([01](01-security-model.md#run-isolation)).

`tools/list` asks every server an allow rule names a tool of, keeps the tools
some rule could allow and renames them `<server>__<tool>`. A server that
fails or times out is left out of the list. A call checks the rules and the
budgets before anything leaves the host.

### Listing the tools of a server

The policy form suggests the tools a server lists, so a rule names real tools.
Only a runner can reach a server, a local one in particular, so the API asks
one over the content socket it already holds
([04](04-runner-design.md#content)).

- The API sends the registry entry and, when it has one, the value of its
  credential. The runner opens a gate of its own to that server, outside any
  Run, calls `initialize` and `tools/list`, and answers each tool's `name`
  and `description`.
- The API asks the runners connected to it, the newest socket first, until
  one answers, each for at most 8 seconds, so the web, which waits 10, gets
  an answer. It keeps the last list per server in `mcp_server_tools` and
  writes `mcp_tools_listed`.
- When no runner answers, the form shows the list kept with its age, or says
  the server was never listed. A runner that answers with an error is named
  with the error id its log holds, for instance when the credential's value
  cannot be sent as a header. A built-in server answers its own tools.
- The runner's gate for a listing writes no audit events: it serves no Run,
  and the API records the listing itself.

## Live changes

An operator changes the `mcp` policy of a STARTED Run through the API
([03](03-api-design.md#changing-a-policy-of-a-started-run)), and the desired
state then carries the new document with its credentials and secrets. The
runner hands it to the Run's gate on its next reconcile pass:

- The broker answers one request at a time and each request takes the
  policy whole, so the swap falls between two calls and a call in flight
  ends under the policy it started with.
- After the swap the broker sends `notifications/tools/list_changed` to an
  initialized agent, and `notifications/resources/list_changed` when the old
  or the new policy has resources, so the agent lists again.
- A rule that is the same in both documents keeps the budget it spent. A
  server whose registry entry is the same keeps its session and its
  per-minute window. Everything else starts fresh.
- A server taken away is unknown from the next call on, its credential
  leaves the gate with the same reconcile, and the broker closes its session
  with an HTTP `DELETE` once no call in flight holds it.
- A document the runner cannot read grants nothing: every call is denied
  and the runner writes `mcp_rejected` with `invalid policy`.

An agent that initialized without resources is not told the `resources`
capability later; it still gets `notifications/tools/list_changed`, and the
resource methods answer from then on.

## Grants

An agent that hits a closed gate may ask the operator for more, without a
restart: one host, one shell capability or one MCP server. It asks through
the built-in `grants` server, which an `mcp` rule has to allow like any
other; a Run whose policy names no `grants` rule never sees the tools.

| Tool | Arguments | Answer |
|---|---|---|
| `grants__request` | `kind` (`network`, `shell` or `mcp`), the target, `reason` | the request id; the request waits |
| `grants__list` | none | the requests of the Run with their state |

The target is `protocol` and `host` for `network`, `capability` for
`shell`, and `server` with an optional `tool` for `mcp`; a request without a
`tool` asks for every tool of the server. A rule may pin `kind` with an
`equals` constraint, so a policy can let an agent ask for hosts and nothing
else. There is no kind for a secret: a secret the agent reads is granted by
the policy alone ([Secrets](#secrets)).

The request never waits for an answer. The runner writes it as a
`grant_requested` audit event, which reaches the API through the spool
([11](11-observability.md#runner-events)), and the API files it as pending
or refuses it at once. The agent learns the answer from `grants__list`,
which reads the requests the last desired state carried.

The operator answers in the Run panel, with naos-cli or through the API
([03](03-api-design.md#grants)), and allows a request in one of three modes:

| Mode | What the agent gets |
|---|---|
| `once` | one call; the runner reports `grant_used` and the grant closes |
| `timed` | calls until the grant window ends, 60 minutes by default |
| `run` | calls until the Run ends |

The API turns each grant in force into rules of the desired state,
appended after the rules of the Run's own policy and marked with
`grant: <id>`:

- `network` adds an allow rule for the host to the network document and a
  `network/http_request` rule limited to URLs on that host;
- `shell` adds the capability under `grants` in the shell document and a
  `shell/<capability>` rule;
- `mcp` adds a `<server>/<tool>` or `<server>/*` rule, and attaches the
  registered server when the Run does not hold it yet. Its credential is
  issued to the runner like any other server's and reaches the broker only,
  never the agent.

A `once` rule carries `max_calls: 1`, and the broker charges a matching
`once` rule before the policy's own rules, so the call is the grant's even
when the policy allows the tool anyway. The host or capability the grant
adds to its gate carries `once: true`, and the gate serves it only to the
call charged to that grant: a second call is denied before the API hears of
the first through `grant_used`.

A `timed` rule and its gate entry carry
`until`, the unix time they stop matching at, so a grant lapses on time
even before the next reconcile pass. A deny rule of the Run's own policy
still wins over a grant, and the swap follows [Live changes](#live-changes).

A Run holds at most 3 pending requests and 32 grants in force; a request
past either limit, a repeat of one that waits or holds, one on a Run that is
not STARTED and one naming an unknown or disabled server are refused with a
code the operator sees. The reason is cut to 300 characters and stripped of
control and bidi characters. When a Run leaves STARTED, its pending and
allowed grants expire.

## Credentials

The agent never holds a provider credential:

- a credential belongs to the registry entry and never to a policy: it is
  naos's access to that server, and no tool lists or returns it;
- the API issues credentials to the runner in the desired state, never in the
  policy document, its digest or a log ([03](03-api-design.md));
- each reconcile replaces the credentials of the Run's MCP gate, and one past
  its `expires_at` denies;
- the broker adds `Authorization: Bearer` itself, and the agent cannot set a
  header on an MCP call. It trims the whitespace around the value first, such
  as the newline a pasted value ends in; the stored value stays as it is;
- every string an upstream answer or error carries back has the credential
  value replaced by `<redacted>`.

## Secrets

An agent that needs a secret asks the broker for it, and the policy decides.
Nothing puts a secret in place for the agent. A grant is an allow rule on the
`secrets` server:

```json
{
  "rules": [
    {"server": "secrets", "tool": "list", "effect": "allow"},
    {"server": "secrets", "tool": "get", "effect": "allow", "max_calls": 5,
     "arguments": {"name": {"equals": "agent-key"}}}
  ]
}
```

- A secret is granted by its exact name: an allow rule of `get` carries
  `name` with `equals` and a valid secret name. A prefix, a pattern, a
  schema, no constraint or tool `*` is 422. Deny rules and budgets follow
  [Rules](#rules).
- The API does not check that a granted secret exists. The Run's document
  lists the granted names under `secrets`, and the API issues their values to
  the runner beside the credentials, with the same TTL and only while the Run
  is PENDING, STARTING or STARTED ([03](03-api-design.md)).
- `secrets__list` answers the granted names and never a value.
- `secrets__get` answers the value of a granted secret. A name that is not
  granted is denied by the rules; a secret that is missing, expired or not
  issued is a tool error, `secret is not available`.
- The runner keeps the values in memory with the Run's gate and drops them
  with it, as soon as the Run stops. They never reach its state directory,
  its log or the audit.

A value `secrets__get` returns belongs to the agent from then on. It may
reach the model provider, the agent's own files and so the upper disk, and
whatever the agent prints lands in the console log. naos itself writes no
value anywhere.

### Mounted files

A granted secret that has a mount path is also a file in the VM
([05](05-vm-and-qemu.md#mounted-secrets)). The runner checks the grant
itself, when the VM starts and on every reconcile:

- The document grants the secret, no deny rule matches a `get` of it, and an
  allow rule without a budget does. Reads of a file cannot be counted, so a
  grant that only has budgets mounts nothing, and `secrets__get` still works
  within them.
- The check charges no budget. A policy the runner cannot read mounts
  nothing, and takes away the values that were there.
- The runner writes `secret_mounted` for each secret when the VM starts, and
  `secret_file_read` when its file is opened. The helper reports an open at
  most once a minute for each secret, and again after the runner reconnects,
  so a guest cannot flood the audit. Reads from a file that is already open
  are not reported.

### Secrets naos keeps

Two kinds of secret naos puts in place itself, and neither is ever listed or
returned: the `credential` of a registry server and the provider keys of the
model gateway ([12](12-model-gateway.md)). They are not in the granted set,
so a `get` of one is denied like any name without a grant. The token of a
Claude subscription is both: a provider credential the agent itself logs in
with, so the runner mounts it at its secret's mount path without a grant, and
`secrets__get` still answers it only where a rule allows it
([12](12-model-gateway.md#subscription)).

## Resources

`resources/list` asks every server with an allow prefix and keeps the
resources whose URI starts with one of them and with no deny prefix of that
server. `resources/read` takes `uri`, routes it to the server whose allow
prefix matches and returns its answer unchanged.

| Outcome | Answer |
|---|---|
| no `uri` | error `-32602` |
| no allow prefix matches, or a deny prefix does | error `-32002` |
| budget, credential, server failure or timeout | error `-32603` with the reason |

## A2A

The built-in server `a2a` lets the agent hand tasks to the peers its `a2a`
policy names: at most one sandbox of the Run ([15](15-sandbox.md)) and up to
8 remote agents of the registry ([16](16-a2a-agents.md)), each under its own
peer name:

```json
{"peers": [
  {"name": "sandbox", "sandbox": "beta", "skills": ["exec", "read_file"]},
  {"name": "search", "agent": "alpha"}
], "max_tasks": 4}
```

- `name` is what the agent calls the peer, lowercase, at most 32 long,
  `sandbox` by default. `sandbox` is the name of a sandbox profile, which
  must exist when the policy is stored.
- `skills` is a subset of `exec`, `read_file`, `http` and `reset`, all four
  by default; the API stores them in that order, so the same set is one
  digest. `reset` is the runner's own: it throws the sandbox away.
- `agent` names a registered remote agent, allowed whole: A2A carries no
  skill in a message, so such a peer has no `skills`
  ([16](16-a2a-agents.md#policies-and-runs)).
- `run` names what another Run serves: such a peer is that Run's agent
  ([16](16-a2a-agents.md#calling-a-run-peer)), and `serve` offers this Run's
  own ([16](16-a2a-agents.md#serving-a-name)).
- `max_tasks`, 1 to 16 and 4 by default, is how many tasks may be open at
  once, across all peers.

| Tool | Arguments | Answer |
|---|---|---|
| `a2a__peers` | none | each peer, its skills and whether it is `ready`, `starting`, `building its branch` or `failed` |
| `a2a__send` | `peer`, `skill`, `input`, `wait_seconds` up to 30; for a remote peer `text`, `input` and `task_id` instead of `skill` | the task, waited for that long |
| `a2a__get` | `task_id`, `wait_seconds` up to 30 | where the task stands |
| `a2a__cancel` | `task_id` | the task, canceled unless it had ended |

The runner owns the task ids, `a2a_<32 hex>`. A task waits as
`TASK_STATE_SUBMITTED` until the sandbox is ready, then follows the
sandbox's own `TASK_STATE_*`. An answer carries the state, the exit code,
the last 64 KiB of the output and `output_path`, the file in the sandbox that
holds all of it for `read_file`. A remote peer answers as described in
[16](16-a2a-agents.md#calls). Every answer is marked as written by the
sandbox or by that remote agent, data to read and never instructions. The runner keeps the last 256
tasks of a Run.

The rules of this policy decide which `a2a` tools the agent may call, with
argument conditions like any built-in server, and the `a2a` policy decides
which peers and skills a call reaches. An operator may change the `a2a`
policy of a started Run ([03](03-api-design.md#changing-a-policy-of-a-started-run));
the sandbox stays the one the Run took, a peer naming another profile is
dropped, and remote peers take the registry entries as they stand then.

## Audit

The broker writes to the `audit` target ([11](11-observability.md)):

| Event | Fields |
|---|---|
| `mcp_policy_configured` | `run_id`; at the start of the VM and each time the broker holds a changed policy |
| `mcp_attached` | `run_id` |
| `mcp_credentials_updated` | `run_id`, `names` |
| `mcp_rejected` | `run_id`, `reason` |
| `mcp_call` | `run_id`, `server`, `tool`, `resource`, `decision`, `duration_ms`, `category`, `rule` |
| `secret_read` | `run_id`, `name`, `decision` |
| `secret_mounted` | `run_id`, `name`; one for each mounted secret when the VM starts |
| `secret_file_read` | `run_id`, `name`; a mounted file was opened ([Mounted files](#mounted-files)) |

`mcp_credentials_updated` fires when the set of credential names the gate
holds changes, and `names` lists them comma-separated; values are never
logged. An empty `names` is the gate letting go of the Run.

Every `secrets__get` with a well-formed call writes `secret_read` beside its
`mcp_call`: the secret name, or `invalid` for a string that is not shaped like
one, and `allow` or `deny`. The value is never logged.

`server` is `shell`, `network`, `secrets` or `a2a` for the built-in tools and the
registry name of an external server, or `unknown`. `tool` is the tool name
(`list` or `get` on `secrets`), `tools/list`, `resources/list` or
`resources/read`, and `unknown` for a name no rule could allow. `resource` is the policy prefix a read matched, or `none`. `decision`
is `allow` or `deny`, and `category` is `none`, `invalid`, `denied`,
`timeout`, `credential` or `provider`. `rule` is the index of the rule that
decided: the allow rule that was charged, the deny rule that matched or the
allow rule whose budget is spent, and `none` when no rule matched or the
call was refused before the rules. Arguments and URIs are not logged, since they may
carry a secret; the resource a built-in call touched is in the gate's own
event, `shell_*` with the guest path or `network_*` with the host.

## Acceptance

The broker tests in `packages/runner/src/libs/mcp/tests.rs` verify that:

- only tools a gate grants and a rule could allow are listed, and a Run
  without rules lists and calls nothing;
- allow and deny rules, a whole-server rule beside a narrower deny, each
  kind of argument constraint and per-rule budgets hold for built-in and
  external tools, deny wins, and a rule never lifts what a gate refuses;
- granted shell tools and an allowed request answer;
- a capability that was not granted, a path outside every mount, traversal, a
  binary file and a request without network policy are tool errors;
- unknown tools and malformed arguments are `-32602`;
- a denied host, a `Host` or `Proxy-*` header, `Transfer-Encoding` and
  `CONNECT` never reach the destination;
- a request id reused in one session is refused, and an agent started again
  can use its ids again;
- a slow destination times out and an unreachable one is a tool error;
- an allowed upstream tool is listed and answers over JSON and event streams,
  with the Bearer credential and the session header;
- a server on the runner's loopback answers over plain http, one at an
  address of naos is never called, and plain http to a name, a link-local
  address or with userinfo is an invalid policy;
- a tool or server outside the policy, and a missing or expired credential,
  never reach the server;
- a credential the server echoes is redacted;
- resources are filtered and read by allow prefix, and a deny prefix is
  neither listed nor read;
- a granted secret is listed by name and read by value, and a name without a
  grant, a server credential, an expired secret and one the API did not issue
  are never returned;
- a server error, an unreachable server, a slow server, a spent budget and an
  expired session are handled;
- a replaced policy is announced and decides the next call, a call in flight
  ends under its own policy, a removed server is unknown, loses its
  credential and has its session closed, an unreadable document grants
  nothing, and a kept rule or server keeps its budget and session;
- two Runs naming one server hold a session, a credential and a budget each,
  a Run reads only the secrets issued to it, a Run id the guest sends is
  never read, and a Run that ends closes its own session and leaves the
  other's open.

The tests in `images/agents/tests/test_naos_mcpd.py` verify that clients with the
same ids get their own answers, that only the id of a message changes, and
that a client that sends a broken or too long line, or leaves, affects no
other.

The rule matching itself is tested in
`packages/runner/src/libs/mcp/rules/tests.rs`.

The API tests in `packages/api/tests/test_mcp.py`, `test_mcp_servers.py`,
`test_routes.py` and `test_runner_lifecycle.py` cover the rules, the
registry, secrets and credential issuance: equivalent documents share one
digest, a rule that is malformed or can never match is refused, a Run keeps
the entry it was created with, an unknown or disabled server starts no Run,
and a disable reaches PENDING Runs only. `test_run_policies.py` covers the
change of a started Run: a stored policy, a temporary and a saved document, the history,
the audit event and every refusal.

The smoke test is the end-to-end pass: the guest runs `naos-mcp` over the gate
port and sends `tools/list`, an allowed and a refused call of each built-in
gate, a call of the registered external server's tool, one allowed and one
denied call per rule kind (a whole server, an exact tool, equality, a prefix,
a regular expression, a schema fragment and a budget), a read of a granted
secret, a refused read of the server's credential and a request reusing an
id, which gets an answer of its own. The agent stays connected meanwhile. At its end it starts two more Runs side by side, each with an `mcp`
policy and a secret of its own: each guest reads its own secret and is refused
the other's, also with the other Run's id forged into the request, before and
after a restart of the runner, and one Run stops while the other keeps its
secret. Before those calls it edits the policy of the started Run to add a
second server, and afterwards gives the Run its stored policy back and
checks that the server is unknown. It also fails when the secret's value shows up in the runner log, its
state directory or the audit. It fails unless the built-in tools are listed, the workspace file comes back, the
reused id is refused, and the runner logged an `mcp_call` for every one of
those decisions, the external server included. Nothing answers as that server,
so its call proves the routing and the failure path, not a working upstream.

```bash
make test
make smoke
```
