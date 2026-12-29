# Images

Every image Naos builds, one directory each. Three are VM images that [Packer](https://www.packer.io) builds with the QEMU builder into `qcow2`; two are container images of the control plane, built with [Docker](https://www.docker.com).

| Directory | Image | Published as |
|---|---|---|
| [base/](base/README.md) | [Alpine Linux](https://alpinelinux.org) the VM images start from | never on its own |
| [agents/](agents/README.md) | the VM a Run boots, with the agents | GitHub release `image-<version>` |
| [sandbox/](sandbox/README.md) | the VM of a Run's sandbox or browser | GitHub release `sandbox-<version>` |
| `api/` | the API | `ghcr.io/<owner>/naos-api` |
| `web/` | the web UI | `ghcr.io/<owner>/naos-web` |

- [Why](#why)
- [How it is built](#how-it-is-built)
- [Build locally](#build-locally)
- [Publish a release](#publish-a-release)
- [Use an image in Naos](#use-an-image-in-naos)

## Why

A Run is only as isolated as the machine it boots. These templates pin the distribution, the agents and the serial layout the runner depends on, and they remove every way into the guest except the ones the runner uses.

## How it is built

`base` installs Alpine from its ISO; `agents` and `sandbox` each boot the `base` artifact and add their own part on top of it.

```text
images/Makefile                    pinned packer, targets of the VM images
images/base/                       Alpine install, serial layout, probes
images/agents/                     agents, session, seal; its .cz.yaml versions base too
images/sandbox/                    docker, the browser and the A2A agent
images/<name>/tests/               tests that need no VM, some of them need node
images/api/, images/web/           Dockerfile and hashed lock of the container images
.github/workflows/image.yml        agents: validate on pull request, release on tag
.github/workflows/sandbox.yml      sandbox: the same
```

Packer logs in over ssh as root while it builds, with a random password the Makefile generates for each build. The `agents` and `sandbox` builds end with `seal.sh`, so a shipped image has no sshd, no host keys, and locked accounts. The `base` image keeps sshd for the builds derived from it and is never published.

The container images are built from the repository root, by `make -C docker images` for a local [stack](../docker/README.md):

```bash
docker build -f images/api/Dockerfile -t naos-api:local .
docker build -f images/web/Dockerfile -t naos-web:local .
```

## Build locally

You need `qemu-system-x86_64`, `qemu-img`, write access to `/dev/kvm`, `curl` and `unzip`. `make install` in the repository root installs the packer `PACKER_VERSION` from `images/Makefile` into `.packer/bin/` and checks the download against HashiCorp's `SHA256SUMS`. `make shell` puts `.packer/bin` first on `PATH`, so `packer` is always that version.

```bash
make install
make -C images validate
make -C images build
```

`build` makes both `agents` and `sandbox`; `make -C images agents` or `make -C images sandbox` makes one of them, each with a base of its own. The artifacts land in `build/<image>/naos-<image>-<version>.qcow2`, next to a `manifest.json`, where `<version>` is `commitizen.version` in the `.cz.yaml` of the image; `base` takes that of `agents`. Both `build/` and `.packer/` are gitignored.

Boot a throwaway copy of `agents` the way the runner does: no network, the console on this terminal, the probes in `build/agents-boot.log`. Quit QEMU with `Ctrl-a x`; the disk is attached with `snapshot=on`, so the artifact never changes.

```bash
make -C images run
```

Run the runner's boot test against every built image of the version in `images/agents/.cz.yaml`:

```bash
make test-image
```

The test passes when both VMs boot, `boot.log` shows `naos-ready` and `naos-probe ok`, neither QEMU command line names the other VM's directory, a VM killed from outside is reported as not running, and the cached base image still matches its digest after the guests wrote to their disks.

`naos-probe` fails when the guest sees an unexpected number of disks, a 9p mount, a virtiofs mount other than the workspace share, a network interface other than `lo`, a virtio device other than the disks, the serial ports and the share, or no answer to a `ping` on the `naos.mcp` port. A Run with a model policy must see exactly its vsock device, and one without must see none. With a workspace it also fails when the share is not mounted, when a write gets through the share after a rw remount, and in `rw` mode when `naos` cannot write into the workspace or the write reaches the share.

## Publish a release

The version of an image lives only in its `.cz.yaml`; Alpine, goose and Flightdeck are pinned in the `pins.auto.pkrvars.hcl` next to each template, which packer loads by itself, Claude Code, Codex, Gemini CLI, Kimi Code, OpenCode and Pi in `agents/files/npm/package-lock.json`, Playwright MCP in `sandbox/files/npm/package-lock.json`, the QEMU plugin exactly in every template, packer itself and the container the workflows build in in `images/Makefile`. Dependabot proposes the npm updates and the `pins` workflow the rest, each 14 days after its upstream release. Bump the image version with [commitizen](https://commitizen-tools.github.io/commitizen/), which rewrites the file, adds the release to the `CHANGELOG.md` next to it from the commits that touch the image only, and creates the tag: `image-<version>` for `agents`, `sandbox-<version>` for `sandbox`. Bump on a clean tree: the bump commit takes every modified file. Push the tag: the workflow checks it against `.cz.yaml`, builds the base and the image in the `hashicorp/packer` container of the pinned version with `/dev/kvm` and creates a GitHub release holding `naos-<image>-<version>.qcow2`, its manifest `naos-<image>-<version>.json` and their `SHA256SUMS`.

```bash
cd images/agents
cz bump
git push origin "image-$(sed -n 's/^  version: //p' .cz.yaml)"
```

A pull request that touches an image runs its tests and validates its templates in the same container. The `api` and `web` images carry the version of their package and are published with it, on a `naos-api-<version>` or `naos-web-<version>` tag.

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

A Run then names the image by `id` and `digest` in its spec; [05 - VM and QEMU](../docs/05-vm-and-qemu.md) covers what happens next. `make smoke` walks the whole path in a temporary directory for the version in `images/agents/.cz.yaml`, which must already be released.
