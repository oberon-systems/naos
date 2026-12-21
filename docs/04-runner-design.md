# 04 — Runner Design

## Prompt

Implement `naos-runner` as a Rust reconciliation/execution daemon.

## Modules

```text
api-client
lease-manager
scheduler
run-manager
qemu-manager
overlay-manager
mount-manager
network-gate
shell-gate
gate-manager
console-server
diff-manager
sandbox-host
a2a-gate
browser-host
browser-gate
browser-view
reconciler
audit-log
```

`sandbox-host` keeps the branch cache, the sandbox image cache and the
running sandboxes of every Run, and starts each apart from the call that
asked for it. `a2a-gate` is the per-Run `a2a` server the MCP broker serves
([08](08-mcp-gate.md#a2a)). Both are described in [15](15-sandbox.md); the
remote agents `a2a-gate` also reaches, one network gate each, are in
[16](16-a2a-agents.md). It reaches another Run's agent through the API, and
a serving Run's tasks go to its guest over vsock
([16](16-a2a-agents.md#runs-as-peers)).

`browser-host` boots the browser VM of a Run on its first call,
`browser-gate` is the per-Run `browser` server the MCP broker serves, and
`browser-view` relays the screen and the operator's input between the
browser's DevTools and the API. All three are described in
[17](17-browser.md).

## Responsibilities

Register, renew lease, receive Runs, create/manage QEMU, configure overlays/mounts/gates, proxy console, collect overlay, report lifecycle, reconcile after restart.

The API provides declarative desired state. Runner executes it exactly and never broadens permissions.

## Reconciliation

After restart:

1. register/authenticate;
2. renew lease;
3. fetch assigned active Runs;
4. inspect local VMs;
5. compare desired/actual state;
6. recover valid Runs;
7. terminate orphaned VMs;
8. report state.

Duplicate work must not create duplicate VMs.

## Configuration

The agent reads its settings from the environment and refuses to start
without them.

| Variable | Meaning |
|---|---|
| `NAOS_AGENT_API_URL` | API base URL; plain `http` only to a literal loopback address, not to `localhost` |
| `NAOS_AGENT_NAME` | Runner name, `[A-Za-z0-9][A-Za-z0-9._-]{0,63}` |
| `NAOS_AGENT_CAPACITY` | Runs this runner accepts, 0 to 64, default 1; it claims no more than that leaves free, whatever the API assigns |
| `NAOS_AGENT_ZONE` | Optional zone shown to operators, up to 64 bytes, no control characters |
| `NAOS_AGENT_LABELS` | Optional comma list of up to 16 labels, `[A-Za-z0-9._-]`, 32 bytes each |
| `NAOS_AGENT_STATE_DIR` | Holds `credentials.json` and the audit spool `audit.jsonl`, mode 0600 |
| `NAOS_AGENT_ENROLLMENT_TOKEN_FILE` | Enrollment token, mode 0600 |
| `NAOS_AGENT_ENV_FILE` | Optional `.env` file loaded before the variables above |
| `NAOS_AGENT_VM_DIR` | One directory per VM, and `images/` for what the agent downloaded; default `$XDG_STATE_HOME/naos/runs`, else `~/.local/state/naos/runs` |
| `NAOS_AGENT_QEMU_BINARY` | QEMU system emulator, default `/usr/bin/qemu-system-x86_64` |
| `NAOS_AGENT_QEMU_IMG` | `qemu-img`, default `/usr/bin/qemu-img` |
| `NAOS_AGENT_GIT_BINARY` | `git` for the shell gate, default `/usr/bin/git` |
| `NAOS_AGENT_VIRTIOFSD_BINARY` | virtiofsd 1.13 or newer for workspaces, default `/usr/libexec/virtiofsd` |
| `NAOS_AGENT_IMAGE_MAX_BYTES` | Largest image the agent downloads, default `8589934592` |
| `NAOS_AGENT_WEB_URL` | Optional URL of the naos web UI; like the API, no Run reaches it as a plain http MCP server ([08](08-mcp-gate.md#local-servers)) |
| `NAOS_AGENT_ALLOWED_UNSECURED_CONNECTIONS` | Optional comma list of `IP:port`, IPv6 in brackets, that plain http MCP servers may use besides loopback; no names, link-local, multicast or unspecified addresses |

Registration and every heartbeat carry the agent's placement: the host name,
the zone and labels above, the platform as `linux/amd64` followed by the
`PRETTY_NAME` of `/etc/os-release`, and the agent version. A host name outside
`[A-Za-z0-9._-]` is not sent, and control characters are dropped from the
platform. The heartbeat also names its interval, a third of the lease.

The agent never looks for a `.env` file on its own. A file dropped into the
working directory could otherwise redirect the API URL the agent trusts.

The agent runs as an unprivileged user, typically a systemd user unit, so its
default directories are that user's. Runtime paths must be absolute and free of
commas and control characters, because they end up inside QEMU options. The
image, VM and state directories are created with mode 0700, and the agent
refuses to start when any of them is a symlink or writable by group or others.
Without `HOME` and without explicit directories, it refuses to start as well.

A systemd unit needs `KillMode=process`, which the installer's unit sets: QEMU
runs in its own process group but in the unit's cgroup, and stopping the agent
must leave VMs running for the next start to reconcile. So stopping the unit
does not stop the VMs.

Credential and enrollment files readable by group or others, or reached
through a symlink, are refused. The HTTP client follows no redirects, and reads
at most 16 MiB of an answer and 800 bytes of an error; the console and content
sockets take messages of at most 1 MiB.

## Reconcile rules

Each cycle lists local VMs, heartbeats, fetches the desired state and applies
this table. A cycle runs every third of the lease, and at once when the API
wakes the runner over `WS /api/v1/runners/{runner_id}/wake`
([03](03-api-design.md#wake)), which the runner dials again five seconds after
it drops. While the runtime cannot list VMs, the heartbeat offers capacity
0 and nothing else runs.

| Desired status | Local VM | Action |
|---|---|---|
| PENDING | running or missing | claim, create or reuse the VM, report STARTED |
| PENDING | dead | destroy it, then claim and create |
| STARTING | running or missing | create or reuse the VM, report STARTED |
| STARTING | dead | destroy it, then create |
| STARTED | running | refresh the gates, apply a changed mcp policy, reattach the MCP session, take or apply an open checkpoint, pause or resume the VM ([Suspend](#suspend)) |
| STARTED | dead or missing | report FAILED `vm lost`, destroy a dead VM |
| STOPPING | any | stop the VM, report COLLECTING |
| COLLECTING | running or dead | apply a decided checkpoint first, then collect the workspace diff once and report it; on failure report FAILED `collection failed` |
| COLLECTING | missing | report FAILED `vm lost` |
| WAITING_MERGE | present, decided | merge and report the outcome |
| WAITING_MERGE | present, undecided | none, the upper disk is kept |
| WAITING_MERGE | missing | report FAILED `vm lost` |
| terminal | present | destroy as orphan, archiving an upper disk |
| not desired | present | destroy as orphan, archiving an upper disk |

Creating a VM is idempotent by `run_id`, and a second VM for the same Run is
destroyed. A claim rejected by the API creates nothing. After a claim the
runner reads the desired state again and creates the VM from that answer,
because a PENDING Run can still change and a claimed one cannot. When the
desired state cannot be fetched, no VM is touched. A start that fails reports FAILED
`vm start failed` and removes whatever it created.

Each cycle also hands the sandbox host the `branches` of the desired state,
and it drops every other branch no sandbox holds. A Run that ends, or is
destroyed as an orphan, stops its sandbox first ([15](15-sandbox.md)), and
at start the runner removes the sandboxes a stopped runner left.

A VM is running while a process of the agent's own user carries
`-name naos-<vm_id>` on its command line; a VM directory without one is dead.
Matching the name rather than a stored pid survives agent restarts and pid
reuse.

## Runtime

The QEMU runtime turns one desired Run into one VM. Starting a Run takes these
steps, and any failure stops it, removes the VM directory and drops the gates
registered for the Run:

1. build the network, shell, MCP, model and a2a gates from the policy snapshots
   and register them against the Run, then refuse the Run when it grants a
   policy kind the runtime does not know; every reconcile hands the kept MCP
   gate the mcp document and the credentials of the latest desired state, and
   the gate swaps its policy when the document changed
   ([08](08-mcp-gate.md#live-changes)); the kept network, shell, model and
   a2a gates take their documents the same way
   ([06](06-network-gate.md#live-changes),
   [07](07-shell-gate.md#live-changes),
   [12](12-model-gateway.md#live-changes));
2. download the image from the `image_url` the API returned into
   `images/` under the VM directory, unless it is cached there. When the
   agent starts, it hashes every cached `sha256-<hex>.qcow2` with mode 0444
   and keeps those that match their name; anything else in the directory is
   removed. Every pass also removes each cached image whose digest the API no
   longer lists, so deleting an image or registering a new one, which wakes the
   runner, frees the disk at once. No setting names an image or a place
   to look for one. The agent follows at most five
   redirects and never sends its runner token there. The URL and every
   redirect must be `https` to a name or a public address, and a name is
   used only with the public addresses it resolves to, as the network gate
   would take them; a failed download names no status. The download goes to a
   0600 temporary file, is hashed while it streams, and is renamed to
   `sha256-<hex>.qcow2` with mode 0444 only when the digest matches;
3. open the cached image and refuse a symlink or a group or others writable
   file. A start does not hash it again: whoever can change the file can
   change the runner too;
4. read the image with `qemu-img info -f qcow2` and refuse one that names a
   backing file or is larger than `disk_gib`;
5. refuse a spec past the API's own bounds (64 CPUs, 262144 MiB of memory,
   2048 GiB of disk), and create an empty qcow2 overlay of `disk_gib` in the
   VM directory;
6. when the mount policy has a workspace, refuse a virtiofsd older than 1.13
   before the image is fetched, create a sparse 0600 `upper.img` of `disk_gib`
   for `rw`, and start virtiofsd read-only over the workspace in its own
   process group, waiting up to 30 seconds for `fs.sock`
   ([05](05-vm-and-qemu.md#workspace));
7. start QEMU in its own process group, not daemonized, with the base image
   reopened through `/proc/<agent pid>/fd/<n>`, the descriptor that was
   checked;
8. wait up to 30 seconds for QMP to answer.

Stopping sends `system_powerdown` over QMP, waits 30 seconds, then kills QEMU
and the Run's virtiofsd; the overlay and the upper disk stay for collection.
Destroying kills both and removes the VM directory, and repeating it is
harmless. virtiofsd is found by the `fs.sock` path on its command line.

Collecting a Run kills whatever is left of QEMU and virtiofsd, then writes
`diff.json` into the VM directory through a temporary file and a rename. A Run
without a `rw` workspace gets an empty diff; otherwise the runner reads
`upper.img` in userspace and compares it with the host workspace
([09](09-overlay-and-merge.md#collection)). An existing `diff.json` is kept,
so collection runs once per VM. The Run stays COLLECTING until the diff
reaches the API.

```text
$NAOS_AGENT_VM_DIR/vm_<32 hex>/
  vm.json        vm_id, run_id, image id and digest, names and paths of mounted secrets, mode 0600
  session.json   run_id, vm_id, agent, workspace; handed to the guest through fw_cfg
  overlay.qcow2  the guest's writable disk
  qmp.sock       QEMU monitor
  console.sock   guest hvc0, or ttyS0 on an older image
  console.log    what the guest wrote to its console, shipped to the API
  mcp.sock       guest virtio-serial port naos.mcp
  boot.log       guest ttyS1
  qemu.log       QEMU stderr, mode 0600
  fs.sock        virtiofsd socket of the workspace share
  upper.img      rw workspace: the disk the guest's changes land on
  diff.json      the collected workspace diff, mode 0600
  merge/         journal, result.json, backup/ and export/ of the merge
  merge/checkpoints/<seq>/  the same for one checkpoint
  checkpoints/<seq>/        upper.img, the frozen copy, and diff.json of one checkpoint
  virtiofsd.log  virtiofsd stderr, mode 0600
  secrets.sock   socket of the mounted secrets, for QEMU
  values.sock    where the runner hands their values to the helper
  secrets.log    the helper's stderr, mode 0600; never a value
$NAOS_AGENT_VM_DIR/archive/vm_<32 hex>/
  upper.img, diff.json, merge/, checkpoints/, vm.json of a destroyed VM, kept until removed
```

The gates live as long as the VM and are dropped when it is destroyed. They
are the host-side egress ([06](06-network-gate.md)) and the host-side read-only
filesystem capabilities ([07](07-shell-gate.md)); the VM itself has no network
device, and its only host filesystem is the read-only workspace share. A
mounted secret is no host file: a helper serves it from memory.

Once QEMU answers, and again on every reconcile of a running VM, the runtime
connects to `mcp.sock` and serves the Run's gates as MCP tools
([08](08-mcp-gate.md)). A
session that ended is replaced on the next pass, which is also how a restarted
runner reattaches; destroying the VM aborts it.

A VM with mounted secrets has a helper process of its own, the runner's
binary started as `mount-secrets`, which like virtiofsd outlives a restart of
the runner. The runtime connects to its `values.sock` and hands it the values
on every reconcile, each time in place of all the earlier ones. When that
connection ends, the helper forgets them, so a read in the guest fails until a
runner connects again. When the helper is gone, a read hangs and nothing in
the guest can end it, so the runtime kills the VM and the Run fails. It does
the same when it cannot reach the helper of a VM it finds running. The helper
exits when QEMU does, and on any error of its own.

The runtime writes audit events `image_cached`, `image_rejected`,
`vm_created`, `vm_stopped`, `vm_suspended`, `vm_resumed`, `vm_destroyed`, `network_policy_configured`,
`shell_policy_configured`, `mcp_policy_configured`,
`mcp_credentials_updated`, `mcp_attached`, `mcp_rejected`, `mcp_call`,
`secret_mounted` and `secret_file_read` (each with `name`),
`workspace_shared` (with `mode`), `workspace_collected` (with `entries` and
`rejected`), `merge_conflict` (with `conflicts`), `merge_applied` (with
`applied`, `backed_up` and `exported`), `checkpoint_frozen` (with `seq` and
`frozen_ms`), `checkpoint_collected` (with `seq`, `entries` and `rejected`),
`checkpoint_conflict` (with `seq` and `conflicts`), `checkpoint_applied` (with
`seq`, `applied`, `backed_up` and `exported`) and `changes_archived`,
each with its `run_id`, `vm_id` or digest.

Each event also goes to the audit spool, which the agent posts to the API
after every reconcile cycle and trims once the API took it
([11](11-observability.md#runner-spool)). A failed post keeps the spool for
the next cycle; fencing does not wait for it.

## Suspend

The desired state of a STARTED Run carries `suspended`
([03](03-api-design.md#suspending-runs)). Each pass asks QEMU for its
`query-status`. A suspended Run whose VM is `running` gets `stop`, and
`vm_suspended` is written. A Run no longer suspended whose VM is `paused` gets
`cont`, `vm_resumed` is written, and the guest is told the time over the
control port ([05](05-vm-and-qemu.md#control-port)). Any other status, such as
`io-error` after a full disk, is QEMU's own and is left alone. A pause that
fails is logged and tried again on the next pass; the gates are refreshed
either way.

The gates, the MCP session and the secrets helper stay as they are while the
VM is paused. Stopping a paused VM resumes it first, so the guest sees the
power button. A runner restart finds the VM paused and leaves it so until the
API says otherwise, and the lease fence destroys a paused VM like a running
one.

## Checkpoints

The desired state of a STARTED Run carries `checkpoint`, the open checkpoint
with its `seq`, `status` and `decision`, or null
([09](09-overlay-and-merge.md#checkpoints)). For a `requested` one the runner
reports `collecting`, freezes the guest's upper disk over `control.sock`,
copies it with QMP, collects a diff from the copy and reports it. For a
`waiting` one with a decision it applies the decision from that copy and
reports the outcome. A failure is reported with its reason, which ends the
checkpoint and leaves the Run as it is.

Copying and applying run as background jobs, one per Run, kept across passes.
Each pass waits for the job at most three seconds and goes on to the other
Runs; while it runs, the Run's collection and merge wait for a later pass. Stopping a Run aborts a copy in progress, which
closes the control connection and thaws the guest. A Run is never torn down
while its checkpoint is being applied to the host.

```text
POST /api/v1/runners/{runner_id}/runs/{run_id}/checkpoints/{seq}/collecting
POST /api/v1/runners/{runner_id}/runs/{run_id}/checkpoints/{seq}/diff
POST /api/v1/runners/{runner_id}/runs/{run_id}/checkpoints/{seq}/merge
POST /api/v1/runners/{runner_id}/runs/{run_id}/checkpoints/{seq}/fail
```

## Console

The console of a running VM is the tty its image states, `hvc0` or `ttyS0`
on an image built before the virtio console, where the guest image attaches
the agent's tmux session. From the runner host:

```bash
naos-runner console run_0123456789abcdef0123456789abcdef
```

The command reads the runner's full settings, connects to `console.sock`,
puts the terminal in raw mode and detaches on `Ctrl-]`. It writes a
`console_attached` audit event to the runner's spool before the first key
travels, and refuses to attach when the settings do not load, when the state
directory fails the checks the service applies to it, or when the spool does
not take the event, since the attach would then go unrecorded. The socket
sits in a 0700 directory, so only the runner's user can open it.

QEMU also appends everything the guest writes to its console to `console.log`.
Both logs sit on the runner's disk, so once a second the agent checks their
size: a `console.log` past 1 GiB, the largest console the API holds, or a
`boot.log` past 1 MiB writes `run_failed` naming the log and kills the VM,
which the next pass then fails as lost.
For every running VM the agent holds a websocket to
`WS /api/v1/runners/{runner_id}/runs/{run_id}/console`, carrying its bearer
token. It sends what the API does not hold yet as eight bytes of offset
followed by the bytes at that offset, and moves on to the offset the API
answers with. The same socket brings back the size the viewer asks for, which
goes to the guest over `control.sock`, and the keys of whoever is driving,
which the agent writes into `console.sock` - connecting only to write, so
`naos-runner console` on the host keeps being able to attach.

While that socket is up the agent posts nothing for the run. When it is down,
once a second it posts what the API does not hold yet to
`POST /api/v1/runners/{runner_id}/runs/{run_id}/console?offset=N`, raw bytes
in the body, under the same offset rules; a quiet run posts an empty body,
because the reply is how the size arrives. A restarted agent starts at 0 and
the API skips what it already has. When the API refuses a run as full (413) or
not held (409), the agent stops shipping it. Operators reach the console
through the API ([03](03-api-design.md#console)), or straight from the runner
once its direct console is on.

### Direct console

When the heartbeat answer names a port, the agent listens on it on every
address, TLS 1.3 only, with a certificate it made itself and keeps under
`<state_dir>/direct-console/`: the directory is 0700 and the key 0600. Its
sha256 goes up with the next heartbeat, and naos-cli pins it. When the answer
names no port, the agent stops listening and drops every direct attach.

The listener serves `wss://<address>:<port>/runs/{run_id}/attach` and nothing
else. TLS, the upgrade and the first frame, `{"ticket": t}`, must all arrive
within five seconds. The agent never judges the ticket: it hands it to the API
over the run's console socket and waits up to ten seconds for the answer.
Once attached, it sends `{"attached": true}`, then the console from the live
end, and relays the grid and the keys over the same socket that carries the
web's. It holds at most 64 connections, 20 new ones per address every ten
seconds and four attaches per run; a keys frame over 64 KiB ends the attach.

## Content

An operator reads the files of a collected diff through the API
([03](03-api-design.md#merge)), and the runner answers. It holds one websocket
to `WS /api/v1/runners/{runner_id}/content` for as long as it runs, carrying
its bearer token, and dials it again five seconds after it drops. The runner
never listens on a port for it.

Each text frame down the socket asks for a range:
`{"id", "run_id", "index", "side", "offset", "length"}`, with `"checkpoint": seq`
for an entry of a checkpoint, which the runner reads from that checkpoint's
copy and diff instead. The runner finds the
Run's `diff.json` and `upper.img` in its VM directory, or under
`archive/<vm_id>/` once the VM is gone, by the `run_id` in `vm.json`. It reads
the agent's side with its own read-only ext4 reader, never by mounting the
upper disk, and the host's side from the workspace that `vm.json` records,
opened one component at a time, read-only and never through a symlink. A
range is at most 262144 bytes.

The answer is a binary frame of eight bytes of `id`, eight bytes of the side's
whole size and the bytes, or a text frame `{"id", "absent": true}` for a side
without the file, or `{"id", "error"}`.

A text frame `{"id", "tools": {"server", "credential"}}` asks instead for the
tools a registry server lists ([08](08-mcp-gate.md#listing-the-tools-of-a-server)).
The answer is the same binary frame around a JSON list of `name` and
`description`, or `{"id", "error": "tools_failed", "error_id"}`.

A text frame `{"id", "a2a_card": {"agent", "credential"}}` asks for the card
of a registered A2A agent, `agent` being its registry entry and `credential`
the value issued for the read ([16](16-a2a-agents.md#cards-and-pinning)). The
runner reads it through a network gate of its own under the rules of plain
http, and answers the same binary frame around `card`, `digest`,
`interface_url` and `problem`, or `{"id", "error": "card_failed",
"error_id"}`. The credential is never part of the answer.

## Lease fencing

The agent keeps a local lease deadline, measured from when each heartbeat was
sent. Once it passes without a successful renewal, the agent first lets go of
what it holds for every Run, credentials, secrets and sessions
([01](01-security-model.md#run-isolation)), and then destroys every
running VM: the API has already failed those Runs. A stopped VM runs nothing
and may hold changes waiting for a merge, so it is left to the reconciler. The
deadline is checked at the start of each pass, after a failed heartbeat and
during a long reconcile, and the wait between passes never runs past it, so
the fence fires within one heartbeat of the deadline. After a restart the
deadline starts at 60 seconds. Stopping the agent leaves VMs running for the next
start to reconcile.

A rejected runner token fences the VMs and drops the stored credentials,
inside a pass or at its first heartbeat alike. The agent registers
again under a new identity, and the VMs of the old one become orphans.
Revoking a runner ([03](03-api-design.md#revoking-and-draining-runners)) ends
its lease at once, so the agent fences its VMs on the next refused renewal and
comes back under a new identity while its enrollment token is valid.

## Acceptance

Runner survives API/queue restart, cleans orphan resources, and never invents permissions.
