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

apk add --no-cache bash busybox-static ca-certificates chromium curl docker docker-cli-buildx \
    docker-cli-compose font-dejavu git iptables nodejs npm python3 socat util-linux-misc
docker --version
docker compose version
chromium-browser --version

# The browser role: Playwright MCP at the versions and hashes of files/npm/package-lock.json.
adduser -D -H -h /run/naos-browser -s /sbin/nologin browser
install -d -m 0755 /opt/naos-browser
install -m 0644 "$files/npm/package.json" "$files/npm/package-lock.json" /opt/naos-browser/
(cd /opt/naos-browser && npm ci --omit=dev --no-audit --no-fund --ignore-scripts)

install -d -m 0755 /etc/docker /root/.docker
install -m 0644 "$files/daemon.json" /etc/docker/daemon.json
install -m 0600 "$files/docker-config.json" /root/.docker/config.json
install -m 0644 "$files/naos-proxy.sh" /etc/profile.d/naos-proxy.sh
install -m 0755 "$files/naos-sandboxd" /usr/local/bin/naos-sandboxd
install -m 0755 "$files/naos-sandboxd.init" /etc/init.d/naos-sandboxd
install -m 0755 "$files/naos-egress" /etc/init.d/naos-egress
install -m 0755 "$files/naos-grow" /etc/init.d/naos-grow
for service in naos-chromium naos-playwright naos-bridge; do
    install -m 0755 "$files/$service" "/etc/init.d/$service"
done
install -D -m 0755 "$files/naos-runlevel" /usr/local/sbin/naos-runlevel
python3 -m py_compile /usr/local/bin/naos-sandboxd

# The browser starts as its user and Playwright MCP opens a page in it, or the build fails.
install -d -m 0700 -o browser -g browser /tmp/naos-check
python3 "$files/naos-browser-check" /etc/init.d/naos-chromium
rm -rf /tmp/naos-check

# The agent probes of the base ping the MCP port, which a sandbox does not have.
rc-update del naos-probe default
rc-update add naos-grow default
rc-update add naos-egress default

# Each role is a runlevel over default; inittab enters the one the session names.
for role in sandbox browser; do
    install -d -m 0755 "/etc/runlevels/$role"
    rc-update -s add default "$role"
done
rc-update add docker sandbox
rc-update add naos-sandboxd sandbox
rc-update add naos-chromium browser
rc-update add naos-playwright browser
rc-update add naos-bridge browser
sed -i 's|^::wait:/sbin/openrc default$|::wait:/usr/local/sbin/naos-runlevel|' /etc/inittab
grep -qx '::wait:/usr/local/sbin/naos-runlevel' /etc/inittab

rm -rf "$files" /root/.npm /var/cache/apk/*
