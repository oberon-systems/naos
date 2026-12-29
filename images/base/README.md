# Base image

Plain [Alpine Linux](https://alpinelinux.org) with the `naos` account, the serial layout the runner expects and the isolation probes. The [agents](../agents/README.md) and [sandbox](../sandbox/README.md) images are built on it; how to build it is in [images/](../README.md#build-locally).

```text
images/base/pins.auto.pkrvars.hcl      Alpine version and ISO sha256
images/base/naos-base.pkr.hcl          Alpine install, serial layout, probes
images/base/http/answers               setup-alpine answer file
images/base/files/naos-probe           isolation probes, written to ttyS1
images/base/files/naos-workspace       mounts the Run's workspace share and overlay
```

| | |
|---|---|
| Template | `images/base/naos-base.pkr.hcl` |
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
