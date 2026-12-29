# Sandbox image

The VM image a Run's sandbox boots. [Packer](https://www.packer.io) builds it on
the [base image](../base/README.md), and a
[GitHub Actions](https://docs.github.com/actions) workflow publishes it on a
`sandbox-<version>` tag.

- [Why](#why)
- [How it is built](#how-it-is-built)
- [The A2A agent](#the-a2a-agent)
- [The browser role](#the-browser-role)
- [Build locally](#build-locally)
- [Publish a release](#publish-a-release)

## Why

An agent sometimes needs a machine it can break: one that runs docker and
compose, installs packages and starts services. The sandbox is that machine,
apart from the agent's VM. The agent reaches it only through the runner's A2A
gate, and the sandbox reaches the network only through the runner's proxy,
under the Run's network policy. How the runner builds and runs it is in
[docs/15-sandbox.md](../../docs/15-sandbox.md).

## How it is built

```text
images/sandbox/.cz.yaml                 the sandbox version and its commitizen config
images/sandbox/naos-sandbox.pkr.hcl     the template on top of the base image
images/sandbox/files/install.sh         docker, compose, chromium, python3, socat and the services
images/sandbox/files/npm/               the Playwright MCP version, kept current by Dependabot
images/sandbox/files/naos-runlevel      enters the runlevel of the role the session names
images/sandbox/files/naos-sandboxd      the A2A agent the runner talks to
images/sandbox/files/naos-egress        pipes port 3128 to the runner over vsock
images/sandbox/files/naos-chromium      the browser of the browser role
images/sandbox/files/naos-playwright    Playwright MCP over the browser's DevTools
images/sandbox/files/naos-bridge        pipes vsock 5001 and 5002 to the browser
images/sandbox/files/naos-browser-check the build check that Playwright MCP opens a page
images/sandbox/files/naos-grow          grows the root filesystem to the disk
images/sandbox/files/seal.sh            drops sshd and locks root
```

The VM has no network interface. `naos-egress` reads `egress_port` from the
session the runner passes in `fw_cfg` and pipes every connection on port 3128
to that vsock port of the host. Docker, its containers and every login shell
use it as their HTTP proxy. `naos-runlevel` reads `role` from the same
session: `sandbox`, or no role, enters the runlevel of docker and the A2A
agent, and `browser` the runlevel of the browser alone. The image manifest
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

## The browser role

A Run's browser boots this image in a VM of its own with role `browser`, so
nothing the agent can exec shares it with the browser. Headless
[Chromium](https://www.chromium.org) runs as the user `browser`, with its
profile in memory under `/run` and every request through port 3128. Its
DevTools listen on `127.0.0.1:9222`, and
[Playwright MCP](https://github.com/microsoft/playwright-mcp) drives it over
them from `127.0.0.1:8931`. The runner reaches the MCP server on vsock port
5001 and the DevTools on vsock port 5002; nothing else listens. The build
fails unless Playwright MCP opens a page in the browser.

The VM has no GPU, so the browser runs with `--disable-gpu`. Alpine's
Chromium also crashes its GPU process in that process's seccomp filter, so
`--disable-gpu-sandbox` drops that one filter; the renderers keep theirs.

## Build locally

```bash
make install
make -C images sandbox
```

The image lands in `build/sandbox/naos-sandbox-<version>.qcow2` with its
manifest next to it. The tests run without a VM:

```bash
pytest -q images/sandbox
```

## Publish a release

Bump with [commitizen](https://commitizen-tools.github.io/commitizen/) from
`images/sandbox/`, which adds the release to its `CHANGELOG.md` and creates the
`sandbox-<version>` tag, then push the tag:

```bash
cd images/sandbox && cz bump --yes
git push origin "sandbox-$(sed -n 's/^  version: //p' .cz.yaml)"
```

The workflow builds the base and the sandbox with `/dev/kvm` and publishes the
qcow2, the manifest and `SHA256SUMS`. The next naos release pins it, and
`install-stack.sh` registers it.
