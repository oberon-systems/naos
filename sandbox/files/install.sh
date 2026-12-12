#!/bin/sh
# Runs as root inside the sandbox image build.
set -eu

files=/tmp/naos-files

# The base filesystem is as large as the base disk; naos-grow grows it at boot too.
root=$(awk '$2 == "/" { print $1 }' /proc/mounts)
disk=${root%"${root##*[!0-9]}"}
apk add --no-cache cloud-utils-growpart e2fsprogs-extra
growpart "$disk" "${root#"$disk"}"
resize2fs "$root"

apk add --no-cache bash busybox-static ca-certificates curl docker docker-cli-buildx docker-cli-compose git \
    iptables python3 socat util-linux-misc
docker --version
docker compose version

install -d -m 0755 /etc/docker /root/.docker
install -m 0644 "$files/daemon.json" /etc/docker/daemon.json
install -m 0600 "$files/docker-config.json" /root/.docker/config.json
install -m 0644 "$files/naos-proxy.sh" /etc/profile.d/naos-proxy.sh
install -m 0755 "$files/naos-sandboxd" /usr/local/bin/naos-sandboxd
install -m 0755 "$files/naos-sandboxd.init" /etc/init.d/naos-sandboxd
install -m 0755 "$files/naos-egress" /etc/init.d/naos-egress
install -m 0755 "$files/naos-grow" /etc/init.d/naos-grow
python3 -m py_compile /usr/local/bin/naos-sandboxd

# The agent probes of the base ping the MCP port, which a sandbox does not have.
rc-update del naos-probe default
rc-update add naos-grow default
rc-update add naos-egress default
rc-update add docker default
rc-update add naos-sandboxd default

rm -rf "$files" /var/cache/apk/*
