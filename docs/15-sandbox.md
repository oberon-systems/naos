# 15 — Sandbox

## Prompt

An agent sometimes needs a machine it can break: one that runs docker and
compose, installs packages, starts services and builds. Give a Run a
disposable sibling VM for that. The agent hands it tasks through a gate, the
sandbox starts from a prepared copy of its image so a rerun does not wait,
and it reaches the network only through the runner.

- [Pieces](#pieces)
- [Sandbox image](#sandbox-image)
- [Sandbox profiles](#sandbox-profiles)
- [Branches](#branches)
- [Sandbox VM](#sandbox-vm)
- [Workspace](#workspace)
- [Egress](#egress)
- [Failure behavior](#failure-behavior)
- [Audit](#audit)
- [Acceptance](#acceptance)

## Pieces

```text
agent VM --mcp a2a__send--> runner A2A gate --vsock 5000--> naos-sandboxd (sandbox VM)
sandbox VM --127.0.0.1:3128--> naos-egress --vsock <cid>--> runner proxy --network gate--> host
```

- An `a2a` policy ([08](08-mcp-gate.md#a2a)) names at most one sandbox peer
  and the sandbox profile that peer starts, by name.
- A sandbox profile names a sandbox image, a recipe, the runtime, a build and
  a run network policy, and the limits of the agent inside.
- A branch is the image with the recipe run once, cached on the runner.
- The sandbox VM boots an overlay on that branch for one Run, and is thrown
  away at the end of the Run or on `reset`.

A policy holds at most one sandbox peer, so a Run has at most one sandbox.
Remote A2A agents, the other kind of peer, are described in
[16](16-a2a-agents.md).

## Sandbox image

The image is its own component, [images/sandbox/](../images/sandbox/README.md), released
under the tag `sandbox-X.Y.Z`. Its manifest tags it `sandbox`, so the API
never offers it as the image of a Run ([03](03-api-design.md#agents-of-an-image)),
and a sandbox profile takes no image without that tag.

The VM has no network interface. Inside it, `naos-sandboxd` serves
[A2A](https://a2a-protocol.org) 1.0 JSON-RPC on vsock port 5000 and answers
the host alone. It runs every task as root, and its skills are `exec`,
`read_file` and `http` to a service inside the sandbox. The session the
runner passes in `fw_cfg` sets `max_jobs`, `job_timeout` and `output_bytes`.

The same image boots in role `browser` for the browser of a Run: Chromium
and Playwright MCP, without `naos-sandboxd` or docker
([17](17-browser.md#browser-vm)).

## Sandbox profiles

A sandbox profile is a named preset an operator keeps in the API and the web
([10](10-web-ui.md)). The routes are in
[03](03-api-design.md#sandbox-profiles), and the spec is:

| Field | Meaning | Default |
|---|---|---|
| `image` | `id` and `digest` of an image tagged `sandbox` | required |
| `recipe` | a shell script run as root once per branch, at most 64 KiB | none: the image as is |
| `runtime` | `cpu`, `memory_mib`, `disk_gib` of the sandbox VM, bounded as a Run's | required |
| `network.build` | the network policy the recipe reaches while a branch is built | none: no egress |
| `network.run` | the network policy the sandbox reaches during a Run | none: no egress |
| `limits.job_timeout_seconds` | how long one task may run, 1 to 86400 | 3600 |
| `limits.max_jobs` | tasks running at once inside the sandbox, 1 to 16 | 4 |
| `limits.output_bytes` | the output kept per task, 1 KiB to 1 MiB | 256 KiB |

The API stores the recipe text apart, keyed by its digest, and the spec
names the digest. A Run takes the profile as it stands when the Run is
created: `POST /runs` with an `a2a` policy resolves the profile the peer
names, with its image, recipe and network documents, and keeps that copy. A
later edit of the profile never reaches a Run that exists.

## Branches

A branch is keyed by the digest of four things: the image digest, the recipe
digest, the build network document and `disk_gib`. Two profiles that agree on
them share a branch, and a change to any of them makes a new one. The run
network and the limits do not count, since nothing of them is baked in.

The runner builds a branch the first time a Run of it asks for its sandbox:

1. It boots the image on a fresh overlay of `disk_gib` in
   `<vm_dir>/branches/build-<key[..16]>`, with the build network behind the
   proxy.
2. It waits up to 300 seconds for the agent card, then runs the recipe as
   `sh -s` on stdin, as root, with the job timeout plus a minute of grace.
3. A recipe that exits non-zero, or a task that does not complete, fails the
   branch with its exit code and the tail of its output.
4. Otherwise it syncs the disk, powers the VM down and flattens the overlay
   and the image into one standalone `<vm_dir>/branches/<key>/branch.qcow2`.

The runner reports every state to the API: `building`, then `ready` or
`failed`, with the exit code, the last 8 KiB of the log, the size and the
build and use times. The web lists the reports and an operator deletes a
branch there. The runner keeps a branch while the API lists it for that
runner or a Run it holds is about to build it, and drops the rest once no
sandbox holds them; a dropped branch is built again by the next Run that
needs it.

The network decisions of a build are audited under the Run that asked first.
A key whose files were built from another image, recipe or disk is refused
rather than booted.

## Sandbox VM

A sandbox lives in `<vm_dir>/sandboxes/sbx_<16 hex>`, which keeps its socket
paths under the 108 bytes a unix socket allows. It boots with the QEMU
command line of a Run's VM ([05](05-vm-and-qemu.md#qemu-command-line)): an
overlay of `disk_gib` on the branch, no NIC, a vsock device with a random
CID, and the console of its image.

The sandbox starts the first time the agent asks for it, through `a2a__peers`
or `a2a__send`, and the call never blocks on it: the peer answers `building
its branch`, `starting` or `ready`, and a task sent early waits as
`TASK_STATE_SUBMITTED` until the sandbox takes it. The VM is stopped and its
directory removed when the Run ends, and on the `reset` skill; the next task
then starts a fresh one. Nothing the sandbox wrote survives either.

The image is fetched, verified and cached like an agent image
([05](05-vm-and-qemu.md#image-lifecycle)), in the sandbox host's own cache. At
start the runner removes any sandbox a stopped runner left behind.

## Workspace

When the Run has a workspace, the sandbox sees it at the same guest path. The
host directory is shared read-only through `virtiofsd`, so nothing the
sandbox does reaches the host.

When the Run's workspace is `rw`, the runner also copies the agent's upper
disk at the moment the sandbox starts or resets, the same way a checkpoint
does ([09](09-overlay-and-merge.md#checkpoints)): the guest freezes, a QEMU
backup job starts, the guest thaws. The sandbox mounts that copy over the
share, so it sees the agent's changes and writes into its own copy. QEMU runs
one backup of a disk at a time, so a checkpoint and a sandbox copy of the
same VM take turns.

## Egress

`naos-egress` in the sandbox pipes every connection on `127.0.0.1:3128` to
the runner over vsock, on the port that equals the sandbox's CID; docker, its
containers and every shell use it as their HTTP proxy. The runner's proxy
takes one of two forms and asks the network gate
([06](06-network-gate.md)) before it opens anything:

- `CONNECT host:443`, a tunnel for https;
- a plain http request in absolute form to port 80, sent on in origin form
  to the named host alone, without the hop-by-hop and proxy headers.

The gate holds the profile's build network during a build and its run
network during a Run; no policy denies everything. A denied request is
answered 403 and written as `network_denied` under the Run. A head is at most
16 KiB, a sandbox has 16 connections at once, a connection has 10 seconds to
reach its host, is cut after 60 quiet seconds and carries at most 4 GiB.

## Failure behavior

- A branch that fails stays failed: the peer answers `failed` with the log
  tail, and every task of it fails. Deleting the branch in the web lets the
  next Run build it again.
- A sandbox that cannot start fails the same way until `reset` or the end of
  the Run.
- A sandbox the agent never asks for is never built or started.
- The runner kills a sandbox whose Run is gone, and sweeps sandbox
  directories at start.

## Audit

The runner writes these under the `audit` target ([11](11-observability.md)):

| Event | Fields |
|---|---|
| `a2a_policy_configured` | `run_id`; when the gate takes a policy |
| `a2a_task_sent` | `run_id`, `peer`, `skill`, `task` |
| `a2a_task_ended` | `run_id`, `peer`, `skill`, `task`, `state` |
| `sandbox_started` | `run_id`, `sandbox` |
| `sandbox_stopped` | `run_id`, `sandbox` |
| `sandbox_failed` | `run_id`, `sandbox`, `reason` |

The API records `sandbox_profile_created`, `sandbox_profile_updated` and
`sandbox_profile_deleted`, `sandbox_branch_reported` when a branch changes
status, and `sandbox_branch_deleted`. Task input and output are never
logged.

## Acceptance

The tests in `packages/runner/src/libs/sandbox/tests.rs` verify that:

- a branch builds under a short name beside its key, a snapshot names what
  sandboxd reads, and an unsafe key or id is refused;
- a ready branch is found, one built from another image, recipe or disk is
  refused, a failed one answers with its log, and a build that cannot start
  fails with the reason;
- a held branch outlives its listing, and a report handed back never hides a
  newer one;
- the client hands a task over and waits for it, cancels one past its
  deadline, reads the card, reports refusals and gives up on an agent that is
  gone;
- the proxy tunnels to an allowed host, sends a plain request to the named
  host alone, refuses what the policy or its ports do not allow, and cuts a
  quiet or oversized connection.

`packages/runner/src/libs/a2a/tests.rs` covers the gate
([08](08-mcp-gate.md#a2a)), and
`a_checkpoint_and_a_sandbox_copy_of_one_vm_take_turns` in
`packages/runner/src/libs/checkpoint/tests.rs` the shared copy.

Two ignored tests boot the real image:
`real_sandbox_builds_its_branch_and_runs_over_the_workspace`, which also runs
a compose service from a local image, and
`real_sandbox_host_fetches_its_image_and_runs_a_task`. `make smoke-sandbox`
runs them with the image `make -C images sandbox` left:

```bash
make -C images sandbox
make smoke-sandbox
```

The smoke test registers the sandbox image, a profile with a recipe and an
`a2a` policy, and starts an agent Run that hands the sandbox tasks. It
checks:

- the branch the recipe built, the host file and the agent's change are
  there, and nothing reaches the host workspace;
- a denied host is 403 and an allowed one 200;
- compose runs a service;
- a rule denies one `a2a__cancel` and allows another, which cancels a
  sleeping task;
- `reset` and the events in the runner log and the API.

A second Run then takes the same branch without building it, and the web
deletes it, after which the runner drops its files.

```bash
make test
make smoke
```
