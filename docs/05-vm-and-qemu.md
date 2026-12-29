# 05 — VM and QEMU

## Prompt

Build the minimum secure VM runtime before convenience features.

Each Run gets a fresh VM with immutable base image and disposable writable overlay.

Do not expose host root, Docker socket, SSH agent, cloud credentials, arbitrary host devices, or broad directories unless explicitly authorized.

Images use immutable digests.

## Image lifecycle

An image reaches a VM through three owners, and its digest is checked at each
hand-over.

```text
image-<version> tag -> GitHub release
  -> POST /api/v1/images (id, version, digest, url; the API keeps the entry)
  -> Run spec names image id and digest (image must be registered)
  -> runner downloads from the url (checks sha256, keeps it read-only)
  -> every VM start opens the kept file, unhashed, as the descriptor QEMU opens
  -> read-only base + disposable qcow2 overlay
```

- The build and release are described in
  [images/README.md](../images/README.md).
- The API side, the image catalog, is in
  [03 - API Design](03-api-design.md#images).
- The runner side, the download and the start sequence, is in
  [04 - Runner Design](04-runner-design.md#runtime).

The API is the only way an image reaches a runner. A runner has no configured
or default image and reads no local file but its own cache, which keeps only
images whose content matches their digest and that the API still lists, so an
image the API did not hand over never starts a VM.

The runner refuses an image whose qcow2 header names a backing file. Such an
image would make QEMU open a host path chosen by whoever built it.

## QEMU command line

The runner builds the complete command line itself and runs it without a
shell. Everything the guest can reach is on this list:

| Option | Purpose |
|---|---|
| `-name naos-<vm_id>` | identifies the process for listing and killing |
| `-nodefaults -no-user-config` | no default devices, no host QEMU config |
| `-machine q35 -accel kvm -cpu host` | KVM only; no software fallback |
| `-smp <cpu> -m <memory_mib>M` | resources from the Run spec |
| `-display none -nic none` | no display and no network device |
| `-sandbox on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny` | seccomp filter on QEMU itself |
| `-blockdev` base, `read-only` | the verified image through `/proc/<pid>/fd/<n>` |
| `-blockdev` overlay with `backing` set to the base | the only writable disk, inside the VM directory |
| `-device virtio-blk-pci,drive=disk` | the single disk the guest sees |
| `-chardev socket` + `-device virtconsole` + `-serial null` | `hvc0` on `console.sock`; the null serial holds `ttyS0` so the boot log stays on `ttyS1` |
| `-chardev socket` + `-serial` | `ttyS0` on `console.sock`, in place of the line above, for an image whose console is `ttyS0` |
| `-device virtio-serial-pci` + `-device virtserialport,name=naos.mcp` | the MCP port on `mcp.sock` |
| `-chardev socket` + `-device virtserialport,name=naos.ctl` | the control port on `control.sock`: console size and workspace freeze ([Control port](#control-port)) |
| `-chardev file` + `-serial` | `ttyS1` into `boot.log` |
| `-qmp unix:qmp.sock` | monitor for readiness and power-down |
| `-fw_cfg name=opt/naos/session` | per-Run parameters from `session.json` |
| `-device vhost-vsock-pci,guest-cid=<cid>` | the model gateway, for a Run with a model policy ([12](12-model-gateway.md)), and the tasks of a Run that serves its agent ([16](16-a2a-agents.md#serving-a-name)) |

A Run whose mount policy has a workspace adds:

| Option | Purpose |
|---|---|
| `-object memory-backend-memfd,share=on` + `-machine q35,memory-backend=mem` | guest RAM virtiofsd can map |
| `-chardev socket,path=fs.sock` + `-device vhost-user-fs-pci,tag=naos-workspace` | the workspace, shared read-only by virtiofsd |
| `-blockdev` raw `upper.img` + `-device virtio-blk-pci,serial=naos-upper` | `rw` only: the disk the guest's workspace writes land on |

A Run with mounted secrets adds these, with the same memory backend as above:

| Option | Purpose |
|---|---|
| `-chardev socket,path=secrets.sock` + `-device vhost-user-fs-pci,tag=naos-secrets` | the mounted secrets, served from memory by the runner's helper |

There is no `-virtfs`, `-fsdev`, `-drive`, `-hda`, `-netdev`, `-kernel`,
`-cdrom` or `-usb`, and a unit test fails when one appears. Home entries of a
mount policy get no device: the shell gate serves them read-only
([07](07-shell-gate.md)).

## Workspace

The runner never copies a workspace. It starts virtiofsd over the host
directory with `--readonly --sandbox namespace --cache never`, mapping its own
uid and gid onto the guest's `naos` (1000), so the host refuses every write
whatever the guest mounts. That needs virtiofsd 1.13 or newer, which
`virtiofsd --version` must report before the Run starts, `newuidmap` and
unprivileged user namespaces for the namespace sandbox; a host whose package is
older builds it with [build-virtiofsd.md](host/build-virtiofsd.md). The host path must be a directory reached without
symlinks, checked when the policy is read and again just before virtiofsd
starts, since the image download comes between.

In the guest, `naos-workspace` mounts the share at `/run/naos/lower`. In `rw`
mode it formats the upper disk on first use, mounts it at `/run/naos/upper`
and puts an overlay at `/naos/<name>` with `redirect_dir`, `metacopy`, `index`
and `xino` off, so every change lands on the upper disk as whole files and
whiteouts the runner can read ([09](09-overlay-and-merge.md#collection)).
In `ro` mode the share is bound read-only at `/naos/<name>`. The agent's tmux session starts there.

## Mounted secrets

A secret with a mount path that the Run's `mcp` policy grants
([08](08-mcp-gate.md#mounted-files)) is a file in the VM. Every Run has a
helper and a mount of its own, so several Runs can use one secret, or different
ones at the same path.

- The helper keeps the values in memory and never on the host's disk. Other
  processes of the runner's user cannot read its memory, and it makes no core
  dump. It answers every read itself and nothing is cached in the guest, so a
  new value is there as soon as the runner hands it over.
- The file belongs to `naos` with mode 0400. The helper refuses every change
  with `EROFS`, whatever the guest mounts.
- A read fails, from an open file too, once the value expires, the grant or
  the path changes, the Run is stopped, the lease is fenced or no runner is
  connected. A value the agent already read cannot be taken back.
- Which secrets are mounted, and where, is fixed when the VM starts. A secret
  granted later, or moved to another path, needs a new Run.
- A Run fails to start when two of its mounted secrets have the same path, or
  one path is inside the other.

`naos-secrets` mounts the share for root alone and then shows each file at its
path, before the agent starts. It follows no symlink and never mounts over
something that exists, so a secret cannot replace a file of the image. A
secret it refuses is named on the guest's console and has no file; the agent
still starts. `naos-probe` fails when a secret is missing, is somewhere the
runner did not list or can be written, and when there is a share of secrets
that the runner did not list. An image older than `naos-secrets` mounts
nothing, and its probe fails over the share it does not know.

## Console and session

The guest has a virtio console, two serial ports and a virtio-serial port for
gates. The console `hvc0` is interactive: the runner exposes it as
`console.sock`, and the image logs `naos` in there as `xterm-256color`, the xterm.js of the web terminal, and attaches
to the agent's tmux session. `/etc/tmux.conf` passes 256 colours and 24-bit
colour on to the panes as `tmux-256color` with `COLORTERM=truecolor`, so the
agents draw in colour. The virtio console moves buffers rather than one byte
per VM exit, which a serial port does; on `ttyS0` the console peaked at about
36 KiB/s, and a key typed while a pane drew took 50 ms or more to echo. An
image built before it states no console, or `ttyS0`, in its manifest
([03](03-api-design.md#agents-of-an-image)), and the runner wires `ttyS0` to
`console.sock` for it as before. `ttyS0` is otherwise a null port. A runner
released before the virtio console wires `ttyS0` for every image, so an image
on `hvc0` needs a runner that knows it. `ttyS1` carries kernel
messages and the isolation probes into `boot.log`. The virtio-serial port
`naos.mcp` is the agent's way to the gates: the runner serves it on
`mcp.sock`, and [08](08-mcp-gate.md) describes what flows over it. The
agent's model calls take vsock instead ([12](12-model-gateway.md)).

At boot `naos-probe` finds the port by name and sends it a `ping`; a missing
port or a missing answer fails the probe, so a VM that cannot reach its gates
never counts as booted. `naos-gates` then hands the port to `naos` as
`/run/naos/mcp` and starts `naos-mcpd`, which shares it between all MCP
clients ([08](08-mcp-gate.md#transport)). `/usr/local/bin/naos-mcp` pipes
stdio into `naos-mcpd`, and every agent registers that command as the MCP
server `naos`, so several agents can use the gates at once. When the
session carries `model_port`, `naos-model` runs `socat` from `127.0.0.1:4000`
to vsock port `model_port` of the host, and `/etc/profile.d/naos-model.sh`
points `OPENAI_BASE_URL` and `ANTHROPIC_BASE_URL` at it with placeholder
keys. The probe fails when the vsock device and `model_port` do not come
together.

The guest reads `/sys/firmware/qemu_fw_cfg/by_name/opt/naos/session/raw` for
its per-Run parameters: `run_id`, `vm_id`, `agent`, the [agent](#agent) to
start, `models`, every model of the Run's model policy in the order the API
stores it, sorted by provider and then by model name, with the start model of
the agent moved first ([Start model](#start-model)), with the
dialect the gateway serves (`openai` for a gemini provider, which also has
`gemini` set to true, since Google's own API serves it too), `model_api` and
`model`, the first of them, `start_model`, the model the agent starts on,
when the policy has one the agent speaks, `workspace` with `workspace_mode` when there is one, and
`model_port` when the Run has a model policy, and `a2a_serve` with
`max_tasks` and `task_timeout_seconds` when it serves its agent
([16](16-a2a-agents.md#serving-a-name)). `secret_mounts` lists each
mounted secret as `name=path`, split by spaces, and never a value. fw_cfg is read-only for the guest and needs no disk or host path.

## Control port

The virtio-serial port `naos.ctl` carries the runner's requests to the guest,
one JSON object per line, on `control.sock`. `naos-resize` in the guest reads
it, and `naos-probe` fails the boot when the port is missing. The runner keeps
one connection per VM and shares it between the console size and the freeze.

| Line from the runner | What the guest does |
|---|---|
| `{"cols": n, "rows": n}` | sets the size of the console tty, which tmux follows |
| `{"cols": n, "rows": n, "redraw": true}` | the same, then has tmux draw the screen again for a new viewer |
| `{"freeze": "<id>"}` | `sync -f` and `fsfreeze -f` on `/run/naos/upper`, then answers `{"frozen": "<id>"}`, or `{"failed": "<id>"}` |
| `{"thaw": "<id>"}` | `fsfreeze -u`, then answers `{"thawed": "<id>"}` |
| `{"clock": n}` | sets the time to `n` seconds since the epoch, once the runner resumed a paused VM |

A frozen disk stalls every writer in the guest, so it never stays frozen for
long: the guest thaws when the runner says `thaw`, closes the port or stays
silent for 120 seconds. The runner gives the guest 60 seconds to answer
`frozen` and 10 to answer `thawed`, and drops the connection on a timeout,
which thaws the guest too. A size that arrives while the disk is frozen still
applies. The freeze is what a checkpoint needs
([09](09-overlay-and-merge.md#taking-the-copy)), and an image whose guest
handles it says `"checkpoint": true` in its manifest
([03](03-api-design.md#agents-of-an-image)).

## Suspend

A suspended Run keeps its VM, paused: the runner sends QMP `stop`, and `cont`
on resume ([04](04-runner-design.md#suspend)). The vCPUs stop and nothing in
the guest runs, but the RAM stays with QEMU, so the Run keeps its slot on the
runner. tmux, the session and the overlay are kept as they were, a runner
restart leaves the pause as it found it, and a host reboot ends the VM like
any other.

The VM is not saved to a file. QEMU 8.2 cannot migrate a vhost-user-fs device,
and the workspace and the mounted secrets are both one. kvmclock does not
advance while the VM is paused, so after `cont` the runner tells the guest the
time over the control port. An image built before that ignores the line, and
its clock lags by the time it was paused.

## Agent

`agent` is the `harness` of the Run's spec
([03](03-api-design.md#profiles)). A name the runner does not know fails the
Run before the image is fetched. `naos-session` starts exactly the agent it is
told and never another one. When it does not know the name, or the image has
no such agent, it writes the reason to `boot.log` and powers the VM off, which
fails the Run.

| `harness` | Agent | Models it starts with |
|---|---|---|
| `goose` | Goose | the first model of the policy, from `GOOSE_PROVIDER` and `GOOSE_MODEL` |
| `claude` | Claude Code | the start model from `ANTHROPIC_MODEL`: the one the policy names, else the first `anthropic` model of the policy |
| `opencode` | OpenCode | every model of the policy, starting with the first |
| `pi` | Pi | every model of the policy, starting with the first |
| `codex` | Codex | the first model of the policy with the api `openai` that is not a gemini one; Codex speaks only the Responses API, which a `gemini` provider does not have |
| `kimi` | Kimi Code | every model of the policy, starting with the first |
| `gemini` | Gemini CLI | the first gemini model of the policy; it speaks Google's own API, which only a `gemini` provider has |

OpenCode, Pi and Kimi Code only offer models named in their settings, and
Codex and Gemini CLI start with the one their settings name. So at boot
`naos-models` writes `opencode.json`, `pi-models.json`, `codex.toml`,
`kimi-code.toml` and `gemini.json` in `/run/naos` from `models`. Codex and Kimi Code rewrite their settings, so
`naos-session` copies the last two to `~/.codex/config.toml` and
`~/.kimi-code/config.toml`, unless the file is already there. A later change
of the model policy rewrites none of them.

### Start model

The `start` of the model policy names the model an agent starts on
([12](12-model-gateway.md#start-model)). The runner moves the start model of
the Run's agent to the front of `models`, so `model_api` and `model` name it,
and every agent in the table above starts on it: each takes the first model it
can use. `naos-session` also exports it as `ANTHROPIC_MODEL` for Claude Code.
Without a start model, or with one the agent does not speak, the runner
takes the first model the agent speaks, so Claude Code never starts on a
model the gateway refuses.

A `gemini` provider counts as `openai` here, except for Codex, which cannot
use its models, and Gemini CLI, which uses only them. Kimi Code is told that
every model holds 200000 tokens.

Gemini CLI reads `gemini.json` as its system defaults, through the link
`/etc/gemini-cli/system-defaults.json`, and only because root owns both. It
also calls models of its own for its helpers, such as compressing the history
or checking for a loop, and without a model it routes every message through
one of them. An unserved model is 404 at the gateway, and Gemini CLI then
retries it many times a second.

So `gemini.json` names the Run's first gemini
model and sends every model name of Google's that the Run does not serve to
it. The image build fails when the pinned Gemini CLI names a model
`naos-models` does not know. `/etc/gemini-cli/settings.json` picks the API
key login, which `GOOGLE_GEMINI_BASE_URL` points at the gateway, and turns
off its updates and usage statistics.

In a single message, `gemini -p`, Gemini CLI leaves out every MCP tool that
would ask first, so the gates are missing unless the call adds
`--allowed-mcp-server-names naos`. That flag also lets those tools run
without asking.

On a Claude subscription ([12](12-model-gateway.md#subscription)) the
runner mounts the token at its secret's mount path, with no grant of the mcp
policy, and names that path in `claude_token` of the session.
`naos-session` keeps that path in `/run/naos/claude-token`, and `claude`,
a wrapper in `/usr/local/bin`, reads the token into `CLAUDE_CODE_OAUTH_TOKEN`
and drops the placeholder key for the Claude Code process alone. Without a
subscription it starts Claude Code as it is.

Claude Code comes with the mod
[Flightdeck](https://github.com/scasella/claude-flightdeck), a pane that shows
the session's tool calls, subagents and cost. It opens only with
`/flightdeck`, never by itself, and adds no status line. The build fetches the
commit pinned in `images/agents/pins.auto.pkrvars.hcl` and installs its files
as the managed marketplace `naos` in `/usr/local/share/naos-claude`. Only root
can write that directory and every one above it, which Claude Code requires
before it loads the mod as the organization's own. Flightdeck masks the credentials it knows of
before it draws them, but the pane is on the console, so whatever it shows can
reach the console log.

The image does not ship
[Antigravity CLI](https://github.com/google-antigravity/antigravity-cli)
(`agy`), and naos never will. It comes with no open source license, only
Google's bastard licensing policy: the
[Google Terms of Service](https://policies.google.com/terms) and the
[Google Cloud Terms of Service](https://cloud.google.com/terms). Gemini CLI
stays the Google agent of the image.

## Guest user and instructions

The agent runs as `naos`, an account without a password, sudo or doas, with
home `/home/naos`. The shipped image has no sshd and locked `root` and `naos`
passwords; the only way in is the runner's console.

The image installs default instructions for every agent that describe this
environment. They tell the agent that it has no direct network,
that outside access goes only through MCP gates, and that its changes reach
the host only through review and merge. They are guidance: prompt instructions
are never enforcement, and the boundary is the command line above and the
gates.

## Credentials and gates

No credential is baked into an image or passed in `session.json`. The only
secrets in the VM are those its policy grants to the agent. The keys
in the guest environment are placeholders that the model gateway throws away.

- The model gateway ([12](12-model-gateway.md)) carries the agent's model
  calls. The runner sets the provider's key on each call, so a key never
  enters the VM, and a Run without a model policy reaches no model.
- The network gate ([06](06-network-gate.md)) enforces the policy host-side.
  Its callers are the `http_request` tool of the MCP broker
  ([08](08-mcp-gate.md)) and the model gateway, which gets one gate per
  provider.
- The MCP gate ([08](08-mcp-gate.md)) will hand out short-lived per-Run tokens
  where a provider cannot be proxied.
- An interactive login inside the VM, such as an OAuth flow, will only be
  possible as an explicit capability of the Run.

## Acceptance

Acceptance tests must verify:

- approved image starts;
- overlay is disposable;
- VM is destroyed after Run;
- unauthorized host paths are invisible;
- Runs cannot access one another;
- runner APIs are unreachable unless explicitly allowed.

| Property | Verified by |
|---|---|
| approved image starts | `real_image_boots_probes_and_is_cleaned_up`, `make smoke` |
| overlay is disposable | `base_is_read_only_under_a_writable_overlay`; the boot test destroys every VM directory with its overlay and re-verifies the base digest |
| VM is destroyed after Run | the boot test, `failed_qemu_start_leaves_no_vm_behind` |
| unauthorized host paths are invisible | `no_host_path_reaches_the_guest_implicitly`, `a_workspace_reached_through_a_symlink_is_refused`; the probe fails on an unexpected disk, any 9p mount and any virtiofs mount but the workspace share |
| the workspace is read-only on the host | `a_workspace_is_shared_read_only_and_released_when_qemu_fails`, `a_workspace_needs_a_virtiofsd_that_can_refuse_writes`; the probe remounts the share rw and fails if a write gets through, and in `rw` mode fails unless a write by `naos` lands in the overlay only; the boot and smoke tests compare the host workspace before and after |
| Runs cannot access one another | the boot test checks that no QEMU command line names another VM directory; `runs_sharing_a_guest_path_read_only_their_own_mounts` |
| runner APIs are unreachable | `vm_has_no_network_no_defaults_and_a_sandbox`; the probe fails on any interface but `lo` and on any virtio device but the disks, the serial ports and, with a workspace, the share |
| a sandbox builds its branch and sees the workspace without writing to it | `real_sandbox_builds_its_branch_and_runs_over_the_workspace`, `real_sandbox_host_fetches_its_image_and_runs_a_task`, run by `make smoke-sandbox` ([15](15-sandbox.md#acceptance)) |

The probe runs inside every booted guest, and both the boot test and the smoke
test fail on `naos-probe fail`:

```bash
make test
make test-image
make smoke
make smoke-sandbox
```

A sandbox VM ([15](15-sandbox.md#sandbox-vm)) boots with the same command
line as a Run's VM, from its branch, under `<vm_dir>/sandboxes/`.

## Hardening backlog

seccomp/AppArmor, minimal devices, signed images, digest verification, scanning, quotas, QEMU process isolation.
