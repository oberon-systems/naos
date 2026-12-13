# Sandbox image

The VM image a Run's sandbox boots. [Packer](https://www.packer.io) builds it on
the [base image](../packer/README.md), and a
[GitHub Actions](https://docs.github.com/actions) workflow publishes it on a
`sandbox-<version>` tag.

- [Why](#why)
- [How it is built](#how-it-is-built)
- [The A2A agent](#the-a2a-agent)
- [Build locally](#build-locally)
- [Publish a release](#publish-a-release)

## Why

An agent sometimes needs a machine it can break: one that runs docker and
compose, installs packages and starts services. The sandbox is that machine,
apart from the agent's VM. The agent reaches it only through the runner's A2A
gate, and the sandbox reaches the network only through the runner's proxy,
under the Run's network policy. How the runner builds and runs it is in
[docs/15-sandbox.md](../docs/15-sandbox.md).

## How it is built

```text
sandbox/Makefile                 the base, then the sandbox, with the packer of packer/
sandbox/.cz.yaml                 the sandbox version and its commitizen config
sandbox/naos-sandbox.pkr.hcl     the template on top of the base image
sandbox/files/install.sh         docker, compose, python3, socat and the services
sandbox/files/naos-sandboxd      the A2A agent the runner talks to
sandbox/files/naos-egress        pipes port 3128 to the runner over vsock
sandbox/files/naos-grow          grows the root filesystem to the disk
sandbox/files/seal.sh            drops sshd and locks root
```

The VM has no network interface. `naos-egress` reads `egress_port` from the
session the runner passes in `fw_cfg` and pipes every connection on port 3128
to that vsock port of the host. Docker, its containers and every login shell
use it as their HTTP proxy. The image manifest
`naos-sandbox-<version>.json` tags it `sandbox`, so the API never offers it as
the image of a Run.

## The A2A agent

`naos-sandboxd` serves [A2A](https://a2a-protocol.org) 1.0 JSON-RPC on vsock
port 5000 and answers only the host. Its agent card is at
`/.well-known/agent-card.json`, and its skills are:

| Skill | Data | Result |
|---|---|---|
| `exec` | `argv`, `cwd`, `env`, `stdin`, `timeout_seconds` | the exit code and the tail of the output |
| `read_file` | `path`, `offset` | text, or base64 for binary |
| `http` | `port`, `method`, `path`, `headers`, `body` | the reply of a service in the sandbox |

`SendMessage` takes one data part holding `skill`, and waits for the task unless
`configuration.returnImmediately` is set; `GetTask`, `ListTasks` and
`CancelTask` follow it. The session sets `max_jobs`, `job_timeout` and
`output_bytes`.

## Build locally

```bash
make -C packer install
make -C sandbox build
```

The image lands in `build/sandbox/naos-sandbox-<version>.qcow2` with its
manifest next to it. The tests run without a VM:

```bash
pytest -q sandbox/tests
```

## Publish a release

Bump with [commitizen](https://commitizen-tools.github.io/commitizen/) from
`sandbox/`, which adds the release to `sandbox/CHANGELOG.md` and creates the
`sandbox-<version>` tag, then push the tag:

```bash
cd sandbox && cz bump --yes
git push origin "sandbox-$(sed -n 's/^  version: //p' .cz.yaml)"
```

The workflow builds the base and the sandbox with `/dev/kvm` and publishes the
qcow2, the manifest and `SHA256SUMS`. The next naos release pins it, and
`install-stack.sh` registers it.
