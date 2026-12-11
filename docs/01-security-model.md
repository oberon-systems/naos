# 01 — Security Model

## Prompt

Treat the agent as malicious and Naos infrastructure as the enforcement boundary.

## Trust model

Trusted: API/control plane, approved runner, approved image, gate infrastructure, appropriately hardened host/QEMU.

Untrusted: agent process, generated files, network responses, MCP responses.

## Capability model

Explicit capabilities:

- filesystem mount;
- network destination/protocol;
- shell operation;
- MCP server/method/resource;
- model provider/model and token budget;
- credentials.

Default deny. Deny overrides allow.

Nothing changes a security policy during a Run except an operator. An operator may
replace the policy of a gate on a STARTED Run: the change is audited, the Run keeps
every policy it held, and a call in flight ends under the policy it started with
([03](03-api-design.md#changing-a-policy-of-a-started-run)). The mount policy never
changes, because the mounts are fixed when the VM starts.

## Failure behavior

If policy cannot be evaluated, deny.
If credentials cannot be validated, deny.
If a gate is unavailable, deny the protected operation.

## Credentials

Separate IDs from credentials. Prefer scoped short-lived runner, Run, gate, and console tokens. Never expose long-lived infrastructure credentials to the agent.

Each person logs in with a name and a password of their own; no operator
secret is shared or kept in a file. The API stores argon2 hashes, issues a
credential that lasts an hour and is renewed for at most twelve hours after the
login, and locks a name after ten refused logins in 15 minutes. Groups grant
features, every change checks one, and every audit event names the user
([03](03-api-design.md#users-and-groups)). A new database lets `admin` in with
`admin` until that password changes ([02](02-threat-model.md#operator-account-abuse)).

A secret value is write-only. The operator types it once, and no API
response, error or audit event carries it afterwards. A rotation reaches the
next issue to a runner; a Run already holding the old value keeps it until its
credential TTL ends. A secret cannot be deleted while a policy names it or an
open Run holds it. The database holds secrets only encrypted, under a key
kept outside it ([03](03-api-design.md#encryption)). That protects a copy of
the database alone, not a host whose `.env` is read as well.

An agent gets a secret only when an `mcp` policy grants it by its exact name
([08](08-mcp-gate.md#secrets)). It asks the MCP broker for it or, when the
secret has a mount path, reads it as a file
([05](05-vm-and-qemu.md#mounted-secrets)). The runner, and for a mounted
secret the helper process of that VM, hold granted values in memory for that
Run alone. A path grants nothing by itself: a deny rule, or a grant limited
to a number of calls, keeps the secret from being mounted. Once the agent has
read a value it is the agent's: it may reach the model provider, the agent's
files, the upper disk and the console log. naos itself writes no value to the
VM disk, the console log, the audit or the runner's state directory. Every
`secrets__get` is audited by name. Opening a mounted file is audited by name
too, at most once a minute for each secret and connection of the runner.

A model provider's key never enters the VM. The model gateway
([12](12-model-gateway.md)) drops every auth header the agent sends, sets the
provider's own on the host and redacts the key in every answer, so the agent
only ever holds a placeholder. The token of a Claude subscription is the
exception: Claude Code logs in with it, so the secret's own mount puts it in
the VM with no mcp grant, and the gateway passes it on only to
`api.anthropic.com` and only when it is exactly that token ([12](12-model-gateway.md#subscription)).

A provider can also act for whoever writes the request: it can fetch pages,
call MCP servers or download a URL. The gateway lets through only what it
knows to stay between the agent and the model. `provider_tools` of a model
policy is the one exception, and what it grants reaches the internet past the
network policy ([12](12-model-gateway.md#allowed-requests)).

## Run isolation

Runs on one runner share the host and nothing else. Every item below is kept
per Run, under the Run's id inside the runner, and never in a place another
Run reads.

| What is isolated | Where it is enforced | What fails closed |
|---|---|---|
| The Run a broker serves | The runner connects to the `mcp.sock` of one VM directory and takes the Run id from the `vm.json` it wrote there itself. No field of a guest message is read as a Run id | A VM without registered gates gets no broker: its port stays closed |
| Server credentials, granted secrets and model provider keys | The API issues them per Run in the desired state, from the policies of that Run alone. The runner holds them in memory with the gates of that Run | A name the Run was not issued is `credential unavailable` or `secret is not available` |
| Sessions on external servers and their `Mcp-Session-Id` | A session belongs to the gate of one Run. Two Runs that name one registry server open two sessions, each with its own credential | A Run that ends closes its sessions with an HTTP `DELETE`; a closed gate knows no server |
| Rule budgets, per-minute windows and token budgets | Counted on the gates of the Run | A spent budget denies that Run only |
| Files | The VM directory and the archive hold ids, logs, disks and the diff. No credential, secret or session id is written to them, to the runner's state directory, its log or the audit | Nothing to restore after a restart: the runner holds a Run again only when the API names it in the desired state |

The runner lets go of everything it holds for a Run, before anything else it
does, when:

- the Run stops, is collected or its VM is destroyed, so a Run in STOPPING,
  COLLECTING or WAITING_MERGE holds no credential;
- a start fails, whether or not a VM directory exists yet;
- the lease lapses: every Run is let go before the VMs are listed, so a
  runtime that cannot list its VMs still serves nothing;
- the Run is no longer in the runner's desired state, because its VM is
  destroyed as an orphan.

A VM that cannot be killed or removed is left with a closed port. After a
restart the budgets start afresh, as [Host risks](#host-risks) says, and the
sessions of the old process are left to the server's own timeout, because
their ids were never stored.

The tests are in `packages/runner/src/libs/mcp/tests.rs` (two Runs naming one
server, a secret per Run, a forged Run id, a Run that ends beside another),
`runtime/tests.rs` (stop, collect, a failed start, a VM that cannot be
destroyed, a revoked runtime, a restart), `agent/tests.rs` (a lapsed lease)
and `packages/api/tests/test_runner_lifecycle.py` (two Runs in one desired
state). `make smoke` runs two Runs side by side, restarts the runner under
them and stops one while the other keeps going.

## Host risks

What a feature costs the host, and how it is kept small. A feature adds its
line here when it lands.

| Risk | Where it comes from | How it is limited |
|---|---|---|
| A guest reaches any vsock service of the host | A Run with a model policy has a vsock device, and vsock lets the guest connect to every listener at the host's CID 2, not only the gateway | The runner host runs no other vsock service; [host/vhost-vsock.md](host/vhost-vsock.md) checks it with `ss --vsock -l`, and `scripts/vhost-vsock-install.sh check` fails when one listens. Only a Run with a model policy gets the device |
| A process of the runner's user takes a guest CID | Read and write on `/dev/vhost-vsock` lets any process of that user register a free CID. It cannot take the CID of a running VM, but it can take one a stopped VM of another hypervisor used, and receive the host's connections to it, or hold CIDs so VMs fail to start | The ACL covers `/dev/vhost-vsock` only and only the runner's user, never the `kvm` group. In production the runner runs as a user of its own. The runner picks a random CID and serves a connection only from the CID of its VM, so a host process at CID 1 or another VM is refused |
| A larger kernel surface for the runner's user | The vhost ioctls of `/dev/vhost-vsock` become reachable | Small next to `/dev/kvm`, which the runner already needs |
| A guest fills the runner's disk through its serial ports | QEMU writes the console (`hvc0`, or `ttyS0` on an older image) to `console.log` and `ttyS1` to `boot.log` in the VM directory, on the disk every Run's overlay, upper disk and the image cache share | The agent kills a VM whose `console.log` passes 1 GiB or whose `boot.log` passes 1 MiB, checked once a second, and writes `run_failed` naming the log |
| A Run spends past its token budget | Calls already in flight when the budget runs out still finish, and the budget lives in the runner's memory, so a restarted runner starts it afresh | Bounded by the calls in flight and by the Run's rate limit per provider |
| A granted secret leaves naos's control | `secrets__get` or a mounted file hands the value to the agent, which may send it to the model provider, write it to its files and so the upper disk, or print it into the console log | Granted by exact name only, never by pattern; a per-rule budget, and no mount under one; every `secrets__get` and the opening of mounted files audited by name, the latter at most once a minute; issued with the credential TTL and only to the runner holding the Run. Registry and model provider credentials are never in the granted set |
| An agent talks the operator into a grant | A grant request carries a reason the agent writes, and a compromised agent can word it to look routine | The reason is marked as the agent's words and shown as plain text, without control or bidi characters; the request names its target exactly and an mcp grant never hands the agent a credential; a Run asks only when its own policy allows the `grants` server, holds at most 3 pending and 32 grants, a grant widens that Run alone, and the Run's own deny rules still win |
| A test build weakens the gateway | The `smoke-stubs` feature lets the gateway, and the image download for one name, reach loopback and trust the CA in `NAOS_AGENT_SMOKE_CA_FILE` | Off by default and only built by `make smoke`; no release enables it |

## Security acceptance

Prove an untrusted agent cannot:

- read unauthorized host files;
- escape mounts;
- access localhost/private networks;
- bypass network policy via direct IP or DNS rebinding;
- execute unauthorized host commands;
- access another Run/VM, or its servers, secrets, sessions and budgets
  ([Run isolation](#run-isolation));
- call unauthorized MCP methods;
- reach a model outside its policy or past its token budget;
- obtain infrastructure credentials or a model provider's key.

Prompt instructions are never enforcement.
