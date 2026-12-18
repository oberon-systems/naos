# Packer images

The VM images a Naos Run boots. [Packer](https://www.packer.io) builds them with the QEMU builder into `qcow2`, a [GitHub Actions](https://docs.github.com/actions) workflow publishes them on an `image-<version>` tag, and the runner downloads a published image the API has registered by its url and digest.

- [Why](#why)
- [How it is built](#how-it-is-built)
- [Build locally](#build-locally)
- [Publish a release](#publish-a-release)
- [Use an image in Naos](#use-an-image-in-naos)
- [Images](#images)

## Why

A Run is only as isolated as the machine it boots. These templates pin the distribution, the agents and the serial layout the runner depends on, and they remove every way into the guest except the runner's console.

## How it is built

There are two images, always built together by one make target. `base` installs [Alpine Linux](https://alpinelinux.org) from its ISO; `agents` boots the `base` artifact and adds the agents on top of it.

```text
packer/Makefile                        pinned packer, image targets
packer/.cz.yaml                        the image version and the commitizen config that bumps it
packer/base/pins.auto.pkrvars.hcl      Alpine version and ISO sha256
packer/base/naos-base.pkr.hcl          Alpine install, serial layout, probes
packer/base/http/answers               setup-alpine answer file
packer/base/files/naos-probe           isolation probes, written to ttyS1
packer/base/files/naos-workspace       mounts the Run's workspace share and overlay
packer/agents/naos-agents.pkr.hcl      agents, session, seal
packer/agents/pins.auto.pkrvars.hcl    goose version and sha256, Flightdeck version and commit
packer/agents/files/npm/               the agents from npm, package.json and its lock
packer/agents/files/install.sh         packages, agents, default instructions
packer/agents/files/AGENTS.md          default instructions for every agent
packer/agents/files/naos-mcpd          shares the gate port between MCP clients
packer/agents/files/naos-a2ad          serves the agent to other Runs, one headless task at a time
packer/tests/                          tests of naos-mcpd, naos-a2ad and naos-models (they need node), Claude Code settings
packer/agents/files/seal.sh            removes sshd, host keys and passwords
.github/workflows/image.yml            validate on pull request, release on tag
```

Packer logs in over ssh as root while it builds, with a random password the Makefile generates for each build. The `agents` build ends with `seal.sh`, so the shipped image has no sshd, no host keys, and locked `root` and `naos` accounts. The `base` image keeps sshd for the builds derived from it and is never published.

## Build locally

You need `qemu-system-x86_64`, `qemu-img`, write access to `/dev/kvm`, `curl` and `unzip`. `make install` in the repository root installs the packer `PACKER_VERSION` from `packer/Makefile` into `.packer/bin/` and checks the download against HashiCorp's `SHA256SUMS`. `make shell` puts `.packer/bin` first on `PATH`, so `packer` is always that version.

```bash
make install
make -C packer validate
make -C packer build
```

The artifacts land in `build/<image>/naos-<image>-<version>.qcow2`, next to a `manifest.json`, where `<version>` is `commitizen.version` in `packer/.cz.yaml`. Both `build/` and `.packer/` are gitignored.

The agents build also writes `build/agents/naos-agents-<version>.json`: the `sha256` of the qcow2, `"console": "hvc0"`, `"checkpoint": true` and the agents of `packer/agents/agents.json`, each with the apis it speaks. The build fails when one of them is not installed in the image.

Boot a throwaway copy the way the runner does: no network, the console on this terminal, the probes in `build/agents-boot.log`. Quit QEMU with `Ctrl-a x`; the disk is attached with `snapshot=on`, so the artifact never changes.

```bash
make -C packer run
```

Run the runner's boot test against every built image of the version in `packer/.cz.yaml`:

```bash
make test-image
```

The test passes when both VMs boot, `boot.log` shows `naos-ready` and `naos-probe ok`, neither QEMU command line names the other VM's directory, a VM killed from outside is reported as not running, and the cached base image still matches its digest after the guests wrote to their disks.

`naos-probe` fails when the guest sees an unexpected number of disks, a 9p mount, a virtiofs mount other than the workspace share, a network interface other than `lo`, a virtio device other than the disks, the serial ports and the share, or no answer to a `ping` on the `naos.mcp` port. A Run with a model policy must see exactly its vsock device, and one without must see none. With a workspace it also fails when the share is not mounted, when a write gets through the share after a rw remount, and in `rw` mode when `naos` cannot write into the workspace or the write reaches the share.

## Publish a release

The image version lives only in `packer/.cz.yaml`; Alpine, goose and Flightdeck are pinned in the `pins.auto.pkrvars.hcl` next to each template, which packer loads by itself, Claude Code, Codex, Gemini CLI, Kimi Code, OpenCode and Pi in `agents/files/npm/package-lock.json`, the QEMU plugin exactly in both templates, packer itself in `packer/Makefile` and in the workflow's container tag. Dependabot proposes the npm updates and the `pins` workflow the rest, each 14 days after its upstream release. Bump the image version with [commitizen](https://commitizen-tools.github.io/commitizen/), which rewrites the file, adds the release to `packer/CHANGELOG.md` from the commits that touch `packer/` only, and creates the `image-<version>` tag. Bump on a clean tree: the bump commit takes every modified file. Push the tag: the workflow checks it against `.cz.yaml`, builds both images in the `hashicorp/packer` container of the pinned version with `/dev/kvm` and creates a GitHub release holding `naos-agents-<version>.qcow2`, its `SHA256SUMS` and the agents manifest `naos-agents-<version>.json`.

```bash
cz --config packer/.cz.yaml bump
git push origin "image-$(sed -n 's/^  version: //p' packer/.cz.yaml)"
```

The `image-*` tags never collide with the commitizen version tags, which carry no prefix. A pull request that touches `packer/` only validates the templates in the same container.

## Use an image in Naos

The API keeps only the catalog entry; the runner downloads the image from the release itself and checks it against the digest. Take the digest from the release's `SHA256SUMS`:

```bash
curl -fsSL https://github.com/<owner>/<repo>/releases/download/image-0.1.0/SHA256SUMS
```

Register the release file with that digest under a login whose groups grant `images.write`; `naos-api sign` logs in with the password in `NAOS_PASSWORD_FILE` and signs the call, see [03 - API Design](../docs/03-api-design.md#operator-credentials). The API answers `201`:

```bash
body='{"id": "naos-agents", "version": "0.1.0", "digest": "sha256:<hex from SHA256SUMS>", "url": "https://github.com/<owner>/<repo>/releases/download/image-0.1.0/naos-agents-0.1.0.qcow2"}'
curl -X POST https://api.example.com/api/v1/images \
  -H @<(naos-api sign POST /api/v1/images --data "$body" --api https://api.example.com) \
  -H 'Content-Type: application/json' --data-binary "$body"
```

On the stack's own host, `docker compose exec -T api naos-api register-image --body -` takes the same json on stdin without a login; `install-stack.sh` registers its image that way.

To state which agents the image carries and its console, add the release's `naos-agents-<version>.json` as `manifest`. The API then refuses a Run of an agent the image lacks, and the runner wires `console.sock` to `hvc0`; without the manifest it wires `ttyS0`, where this image logs nobody in ([03 - API Design](../docs/03-api-design.md#agents-of-an-image)):

```bash
curl -fsSL -o manifest.json https://github.com/<owner>/<repo>/releases/download/image-0.1.0/naos-agents-0.1.0.json
body="$(jq -nc --slurpfile manifest manifest.json '{"id": "naos-agents", "version": "0.1.0", "digest": "sha256:<hex from SHA256SUMS>", "url": "https://github.com/<owner>/<repo>/releases/download/image-0.1.0/naos-agents-0.1.0.qcow2", "manifest": $manifest[0]}')"
curl -X POST https://api.example.com/api/v1/images \
  -H @<(naos-api sign POST /api/v1/images --data "$body" --api https://api.example.com) \
  -H 'Content-Type: application/json' --data-binary "$body"
```

A Run then names the image by `id` and `digest` in its spec; [05 - VM and QEMU](../docs/05-vm-and-qemu.md) covers what happens next. `make smoke` walks the whole path in a temporary directory for the version in `packer/.cz.yaml`, which must already be released.

## Images

### base

| | |
|---|---|
| Template | `base/naos-base.pkr.hcl` |
| Artifact | `build/base/naos-base-<version>.qcow2` |
| Alpine | 3.24.1, `alpine-virt` x86_64, ISO checksum pinned |
| Disk | 1G, no swap |
| Accounts | `root` with the build password; `naos` with home `/home/naos`, no password, not in `wheel` |
| hvc0 | `agetty` logs `naos` in automatically on the virtio console; the runner exposes it as the console |
| ttyS1 | kernel messages and probes; the runner writes it to `boot.log` |
| Services | `naos-probe`, `acpid`, `sshd` for the build only |

`naos-probe` runs once per boot and writes its findings to `ttyS1`. They are evidence for the boot test, not enforcement: the QEMU command line is what keeps devices and host paths away from the guest.

| Line | Meaning |
|---|---|
| `naos-ready` | the guest reached the default runlevel |
| `naos-probe ok` | exactly one virtio disk, no 9p or virtiofs mount, no network interface but `lo` |
| `naos-probe fail: ...` | the checks that failed, for example `interface=eth0` |

### agents

| | |
|---|---|
| Template | `agents/naos-agents.pkr.hcl` |
| Artifact | `build/agents/naos-agents-<version>.qcow2`, compressed |
| Derives from | `build/base/naos-base-<version>.qcow2` |
| Disk | 4G, so a Run needs a `disk_gib` of 4 or more; the root filesystem stays this large in a Run. The build grows the root filesystem of the base to it, and `fstrim` with `disk_discard` drops what it deleted from the image |
| Packages | `bash`, `git`, `libgcc`, `libstdc++`, `nodejs`, `npm`, `ripgrep`, `tmux` |
| Agents | [Goose](https://github.com/block/goose), the musl build checked against `goose_sha256`, both in `packer/agents/pins.auto.pkrvars.hcl`; [Claude Code](https://code.claude.com/docs), [Codex](https://github.com/openai/codex) without its voice part, [Gemini CLI](https://github.com/google-gemini/gemini-cli), [Kimi Code](https://github.com/MoonshotAI/kimi-code), [OpenCode](https://opencode.ai) and [Pi](https://pi.dev) installed by `npm ci` into `/usr/local/lib/naos-agents` from `packer/agents/files/npm/package-lock.json` |
| Mods | [Flightdeck](https://github.com/scasella/claude-flightdeck) for Claude Code, the files of `flightdeck_commit` in `packer/agents/pins.auto.pkrvars.hcl`, fetched by that full commit id and checked against it |
| Gates | `naos-gates` gives `naos` the port `naos.mcp` and runs `naos-mcpd`, a Node script that shares the port between all MCP clients ([docs/08](../docs/08-mcp-gate.md#transport)); `naos-mcp` connects an agent to it |
| Session | `naos-session` starts tmux session `agent` as `naos`, running the agent named in fw_cfg `opt/naos/session`; without that agent it says so on `ttyS1` and powers off. `GOOSE_PROVIDER` and `GOOSE_MODEL` come from `model_api` and `model` of the same entry, the models of Codex, Gemini CLI, Kimi Code, OpenCode and Pi from `models` ([docs/05](../docs/05-vm-and-qemu.md#agent)) |
| Served | when the session carries `a2a_serve`, `naos-a2a` runs `naos-a2ad` as `naos`, an A2A agent on vsock port 5000 that runs each task with the Run's agent headless in the workspace, one at a time, at most `max_tasks` open and each ended after `task_timeout_seconds`; the build fails when a pinned agent no longer names a flag its task command uses |
| Secrets | `naos-secrets` shows each mounted secret named in `secret_mounts` of the same entry as a read-only file at its path, before the session starts |
| Console | a login on `hvc0` attaches to the `agent` session |
| Sealed | sshd removed from the runlevels, host keys deleted, `root` and `naos` locked, only `lo` configured |

Every agent gets default instructions that describe the environment: no direct network, outside access only through MCP gates, changes reaching the host only through review and merge, and no credentials in the VM. They are guidance for the agent, not a security boundary.

| File | Owner | Purpose |
|---|---|---|
| `/etc/naos/AGENTS.md` | root | the default instructions, one file for every agent |
| `/home/naos/.config/goose/config.yaml` | naos | Goose settings: the `developer` extension and the `naos` MCP server |
| `/home/naos/.config/goose/.goosehints` | root | symlink to `/etc/naos/AGENTS.md`: global instructions Goose loads alongside a repository's own |
| `/usr/local/bin/claude` | root | `naos-claude`: starts Claude Code, on a subscription with the mounted token in place of the placeholder key ([docs/05](../docs/05-vm-and-qemu.md#agent)) |
| `/etc/claude-code/CLAUDE.md` | root | symlink to `/etc/naos/AGENTS.md`: managed instructions Claude Code loads alongside a repository's own |
| `/etc/claude-code/managed-settings.json` | root | `USE_BUILTIN_RIPGREP=0` for musl, `DISABLE_AUTOUPDATER=1`, the marketplace `naos` and Flightdeck enabled, opened only with `/flightdeck` |
| `/usr/local/share/naos-claude/` | root | the marketplace `naos`: its `marketplace.json` and Flightdeck in `plugins/flightdeck` ([docs/05](../docs/05-vm-and-qemu.md#agent)) |
| `/home/naos/.claude/skills/naos-environment/SKILL.md` | root | the environment skill for Claude Code |
| `/home/naos/.gemini/GEMINI.md` | root | symlink to `/etc/naos/AGENTS.md`: global context Gemini CLI loads alongside a repository's own |
| `/etc/gemini-cli/settings.json` | root | system settings: the API key login, no updates or usage statistics, the `naos` MCP server, and a repository's `AGENTS.md` too |
| `/etc/gemini-cli/system-defaults.json` | root | symlink to `/run/naos/gemini.json`, the model of the Run for Gemini CLI and its helpers, written at boot by `naos-models`; the build fails when the pinned Gemini CLI names a model `naos-models` does not know ([docs/05](../docs/05-vm-and-qemu.md#agent)) |
| `/home/naos/.gemini/skills/naos-environment/SKILL.md` | root | the same skill for Gemini CLI |
| `/etc/codex/config.toml` | root | system settings of Codex: the `naos` provider and MCP server, the standard service tier, no background server, updates, web search or analytics |
| `/home/naos/.codex/config.toml` | naos | the model of the Run, copied at boot from `/run/naos/codex.toml` of `naos-models`; Codex adds its own settings |
| `/home/naos/.codex/AGENTS.md` | root | symlink to `/etc/naos/AGENTS.md`: global instructions Codex loads alongside a repository's own |
| `/home/naos/.codex/skills/naos-environment/SKILL.md` | root | the same skill for Codex |
| `/home/naos/.kimi-code/config.toml` | naos | the models of the Run, copied at boot from `/run/naos/kimi-code.toml` of `naos-models`; updates and telemetry are off in `naos-model.sh` |
| `/home/naos/.kimi-code/mcp.json` | naos | the `naos` MCP server for Kimi Code |
| `/home/naos/.kimi-code/AGENTS.md` | root | symlink to `/etc/naos/AGENTS.md`: global instructions Kimi Code loads alongside a repository's own |
| `/home/naos/.kimi-code/skills/naos-environment/SKILL.md` | root | the same skill for Kimi Code |
| `/etc/opencode/opencode.json` | root | managed settings of OpenCode: the `naos` provider and MCP server, the default instructions, no updates and no sharing |
| `/run/naos/opencode.json` | root | the models of the Run for OpenCode, written at boot by `naos-models`; OpenCode also reads the skill of Claude Code |
| `/home/naos/.pi/agent/settings.json`, `mcp.json` | naos | Pi settings: only the `naos` models, and the `naos` MCP server |
| `/home/naos/.pi/agent/models.json` | root | symlink to `/run/naos/pi-models.json`, the models of the Run, written at boot by `naos-models` |
| `/home/naos/.pi/agent/AGENTS.md` | root | symlink to `/etc/naos/AGENTS.md`: global instructions Pi loads alongside a repository's own |
| `/home/naos/.pi/agent/skills/naos-environment/SKILL.md` | root | the same skill for Pi |

The image carries no login for any agent: they reach their models through the model gateway of the Run ([docs/12](../docs/12-model-gateway.md)), which sets the provider's key. Gemini CLI reaches it only through a `gemini` provider.
