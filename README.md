# naos

Naos runs untrusted AI agents inside disposable [QEMU](https://www.qemu.org/)
VMs and treats every way out of the VM as a capability a Run must be granted.
The agent works on a read-only share of the host workspace, its changes land on
a separate disk instead of the host, and network, shell and MCP access go
through host-side gates. Anything not granted is denied.

The control plane is a [Python API](packages/api/README.md) that owns Runs and
their immutable policies, with an [operator interface](packages/web/README.md)
and a [terminal client](packages/cli/README.md) in front of it. A [Rust runner](packages/runner/README.md) on each host leases
Runs, boots them from a [Packer](https://www.packer.io/)-built
[image](packer/README.md) and enforces the policies.
[docs/00-architecture.md](docs/00-architecture.md) describes the whole design.

## Demo

[The first demonstration](https://youtu.be/ReOokJ831M4) of what naos does,
recorded on the smoke stand at a very early pre-alpha stage.

[![naos pre-alpha demo](https://img.youtube.com/vi/ReOokJ831M4/hqdefault.jpg)](https://youtu.be/ReOokJ831M4)

## Requirements

A runner host needs Linux on x86_64 with [KVM](https://linux-kvm.org/),
unprivileged user namespaces and
[virtiofsd](https://gitlab.com/virtio-fs/virtiofsd) 1.13 or newer. Install the
packages and give your user access to KVM:

```bash
sudo apt install qemu-system-x86 qemu-utils virtiofsd uidmap git
sudo usermod -aG kvm "$USER"
```

Log in again, then check the host:

```bash
/usr/libexec/virtiofsd --version
grep "^$USER:" /etc/subuid /etc/subgid
test -w /dev/kvm && echo kvm ok
```

Both `subuid` and `subgid` must list a range for your user; `useradd` creates
them by default. Debian 13 and Ubuntu 26.04 ship virtiofsd 1.13 or newer. Where
`--version` reports an older one, as on Ubuntu 24.04, build it with
[docs/host/build-virtiofsd.md](docs/host/build-virtiofsd.md); the runner
refuses a Run with a workspace until then.

## Install

A naos release installs in two commands: the stack on one host, a runner on
every host that runs agents. Both installers check the host first and ask for
what they need; [docs/13-install.md](docs/13-install.md) covers the flags,
the layouts, upgrades and uninstalling.

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-stack.sh | sh
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-runner.sh | sh
```

The terminal client, naos-cli, goes on any machine an operator works from; see
[packages/cli/README.md](packages/cli/README.md):

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-cli.sh | sh
```

To update, run the same install commands again: an installer updates what is
already installed to the new release and keeps its settings and data.

`uninstall` removes everything an installer put on the host, the data
included; it asks first, `--force` does not:

```bash
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-runner.sh | sh -s -- uninstall
curl -fsSL https://github.com/oberon-systems/naos/releases/latest/download/install-stack.sh | sh -s -- uninstall
```
