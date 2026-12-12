#!/bin/sh
# The last build step. After it the only way in is the runner's A2A port.
set -eu

rc-update del sshd default
rm -f /etc/ssh/ssh_host_*
passwd -l root
passwd -l naos 2>/dev/null || true

printf 'auto lo\niface lo inet loopback\n' >/etc/network/interfaces

rm -rf /root/.ash_history /var/cache/apk/* /tmp/* /var/lib/docker/network/files/local-kv.db

fstrim /
