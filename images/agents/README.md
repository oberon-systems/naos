# Agents image

The VM image a Run boots: the [base image](../base/README.md) plus the agents a Run can choose, their session on the console and the seal. How to build, publish and register it is in [images/](../README.md).

- [How it is built](#how-it-is-built)
- [What it holds](#what-it-holds)
- [Default instructions](#default-instructions)

## How it is built

```text
images/agents/.cz.yaml                 the image version and the commitizen config that bumps it
images/agents/naos-agents.pkr.hcl      agents, session, seal
images/agents/agents.json              the agents a Run can choose and the apis each speaks
images/agents/pins.auto.pkrvars.hcl    goose version and sha256, Flightdeck version and commit
images/agents/files/npm/               the agents from npm, package.json and its lock
images/agents/files/install.sh         packages, agents, default instructions
images/agents/files/AGENTS.md          default instructions for every agent
images/agents/files/naos-mcpd          shares the gate port between MCP clients
images/agents/files/naos-a2ad          serves the agent to other Runs, one headless task at a time
images/agents/files/seal.sh            removes sshd, host keys and passwords
images/agents/tests/                   tests of naos-mcpd, naos-a2ad and naos-models (they need node), Claude Code settings
```

The agents build also writes `build/agents/naos-agents-<version>.json`: the `sha256` of the qcow2, `"console": "hvc0"`, `"checkpoint": true` and the agents of `images/agents/agents.json`, each with the apis it speaks. The build fails when one of them is not installed in the image.

## What it holds

| | |
|---|---|
| Template | `images/agents/naos-agents.pkr.hcl` |
| Artifact | `build/agents/naos-agents-<version>.qcow2`, compressed |
| Derives from | `build/base/naos-base-<version>.qcow2` |
| Disk | 4G, so a Run needs a `disk_gib` of 4 or more; the root filesystem stays this large in a Run. The build grows the root filesystem of the base to it, and `fstrim` with `disk_discard` drops what it deleted from the image |
| Packages | `bash`, `git`, `libgcc`, `libstdc++`, `nodejs`, `npm`, `ripgrep`, `tmux` |
| Agents | [Goose](https://github.com/block/goose), the musl build checked against `goose_sha256`, both in `images/agents/pins.auto.pkrvars.hcl`; [Claude Code](https://code.claude.com/docs), [Codex](https://github.com/openai/codex) without its voice part, [Gemini CLI](https://github.com/google-gemini/gemini-cli), [Kimi Code](https://github.com/MoonshotAI/kimi-code), [OpenCode](https://opencode.ai) and [Pi](https://pi.dev) installed by `npm ci` into `/usr/local/lib/naos-agents` from `images/agents/files/npm/package-lock.json` |
| Mods | [Flightdeck](https://github.com/scasella/claude-flightdeck) for Claude Code, the files of `flightdeck_commit` in `images/agents/pins.auto.pkrvars.hcl`, fetched by that full commit id and checked against it |
| Gates | `naos-gates` gives `naos` the port `naos.mcp` and runs `naos-mcpd`, a Node script that shares the port between all MCP clients ([docs/08](../../docs/08-mcp-gate.md#transport)); `naos-mcp` connects an agent to it |
| Session | `naos-session` starts tmux session `agent` as `naos`, running the agent named in fw_cfg `opt/naos/session`; without that agent it says so on `ttyS1` and powers off. `GOOSE_PROVIDER` and `GOOSE_MODEL` come from `model_api` and `model` of the same entry, the models of Codex, Gemini CLI, Kimi Code, OpenCode and Pi from `models` ([docs/05](../../docs/05-vm-and-qemu.md#agent)) |
| Served | when the session carries `a2a_serve`, `naos-a2a` runs `naos-a2ad` as `naos`, an A2A agent on vsock port 5000 that runs each task with the Run's agent headless in the workspace, one at a time, at most `max_tasks` open and each ended after `task_timeout_seconds`; the build fails when a pinned agent no longer names a flag its task command uses |
| Secrets | `naos-secrets` shows each mounted secret named in `secret_mounts` of the same entry as a read-only file at its path, before the session starts |
| Console | a login on `hvc0` attaches to the `agent` session |
| Sealed | sshd removed from the runlevels, host keys deleted, `root` and `naos` locked, only `lo` configured |

## Default instructions

Every agent gets default instructions that describe the environment: no direct network, outside access only through MCP gates, changes reaching the host only through review and merge, and no credentials in the VM. They are guidance for the agent, not a security boundary.

| File | Owner | Purpose |
|---|---|---|
| `/etc/naos/AGENTS.md` | root | the default instructions, one file for every agent |
| `/home/naos/.config/goose/config.yaml` | naos | Goose settings: the `developer` extension and the `naos` MCP server |
| `/home/naos/.config/goose/.goosehints` | root | symlink to `/etc/naos/AGENTS.md`: global instructions Goose loads alongside a repository's own |
| `/usr/local/bin/claude` | root | `naos-claude`: starts Claude Code, on a subscription with the mounted token in place of the placeholder key ([docs/05](../../docs/05-vm-and-qemu.md#agent)) |
| `/etc/claude-code/CLAUDE.md` | root | symlink to `/etc/naos/AGENTS.md`: managed instructions Claude Code loads alongside a repository's own |
| `/etc/claude-code/managed-settings.json` | root | `USE_BUILTIN_RIPGREP=0` for musl, `DISABLE_AUTOUPDATER=1`, the marketplace `naos` and Flightdeck enabled, opened only with `/flightdeck` |
| `/usr/local/share/naos-claude/` | root | the marketplace `naos`: its `marketplace.json` and Flightdeck in `plugins/flightdeck` ([docs/05](../../docs/05-vm-and-qemu.md#agent)) |
| `/home/naos/.claude/skills/naos-environment/SKILL.md` | root | the environment skill for Claude Code |
| `/home/naos/.gemini/GEMINI.md` | root | symlink to `/etc/naos/AGENTS.md`: global context Gemini CLI loads alongside a repository's own |
| `/etc/gemini-cli/settings.json` | root | system settings: the API key login, no updates or usage statistics, the `naos` MCP server, and a repository's `AGENTS.md` too |
| `/etc/gemini-cli/system-defaults.json` | root | symlink to `/run/naos/gemini.json`, the model of the Run for Gemini CLI and its helpers, written at boot by `naos-models`; the build fails when the pinned Gemini CLI names a model `naos-models` does not know ([docs/05](../../docs/05-vm-and-qemu.md#agent)) |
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

The image carries no login for any agent: they reach their models through the model gateway of the Run ([docs/12](../../docs/12-model-gateway.md)), which sets the provider's key. Gemini CLI reaches it only through a `gemini` provider.
