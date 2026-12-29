#!/bin/sh
# Runs as root inside the agents image build.
set -eu

files=/tmp/naos-files
home=/home/naos

# The base filesystem is as large as the base disk; it is grown to the disk of this image.
root=$(awk '$2 == "/" { print $1 }' /proc/mounts)
disk=${root%"${root##*[!0-9]}"}
apk add --no-cache --virtual .grow cloud-utils-growpart e2fsprogs-extra
growpart "$disk" "${root#"$disk"}"
resize2fs "$root"
apk del .grow

apk add --no-cache bash git libgcc libstdc++ nodejs npm ripgrep socat tmux util-linux-misc

# The versions and integrity hashes come from files/npm/package-lock.json.
agents=/usr/local/lib/naos-agents
install -d -m 0755 "$agents"
install -m 0644 "$files/npm/package.json" "$files/npm/package-lock.json" "$agents/"
(cd "$agents" && npm ci --omit=dev --no-audit --no-fund --ignore-scripts)
# No install script runs; claude-code's only copies its locked musl binary over the stub.
install -m 0755 "$agents/node_modules/@anthropic-ai/claude-code-linux-x64-musl/claude" \
    "$agents/node_modules/@anthropic-ai/claude-code/bin/claude.exe"
# opencode-ai's does the same with the build for this CPU; the baseline one runs on any.
mv "$agents/node_modules/opencode-linux-x64-baseline-musl/bin/opencode" \
    "$agents/node_modules/opencode-ai/bin/opencode.exe"
chmod 0755 "$agents/node_modules/opencode-ai/bin/opencode.exe"
rm -rf "$agents"/node_modules/opencode-linux-*
# A Run has no microphone, and the voice part of Codex takes 50 MB.
rm -rf "$agents"/node_modules/@openai/codex-linux-x64/vendor/*/codex-resources/voice
for agent in claude codex gemini kimi opencode pi; do
    ln -sf "$agents/node_modules/.bin/$agent" "/usr/local/bin/$agent"
    "$agent" --version
done

# The musl build is the one that runs on Alpine; the archive holds the binary alone.
goose=/tmp/goose
install -d "$goose"
wget -qO "$goose.tar.gz" "https://github.com/block/goose/releases/download/v${GOOSE_VERSION}/goose-x86_64-unknown-linux-musl.tar.gz"
echo "${GOOSE_SHA256}  $goose.tar.gz" | sha256sum -c -
tar -xzf "$goose.tar.gz" -C "$goose"
rm -f "$goose.tar.gz"
mv "$(find "$goose" -type f -name goose | head -n 1)" /usr/local/bin/goose
chown root:root /usr/local/bin/goose
chmod 0755 /usr/local/bin/goose
rm -rf "$goose"
goose --version

# Flightdeck, the mod of Claude Code: exactly the pinned commit, and only the files it runs.
# Claude Code trusts its hooks only when root alone can write them.
flightdeck=/tmp/flightdeck
git init -q "$flightdeck"
git -C "$flightdeck" fetch -q --depth 1 https://github.com/scasella/claude-flightdeck.git "$FLIGHTDECK_COMMIT"
[ "$(git -C "$flightdeck" rev-parse "FETCH_HEAD^{commit}")" = "$FLIGHTDECK_COMMIT" ]
marketplace=/usr/local/share/naos-claude
install -d -m 0755 "$marketplace/.claude-plugin" "$marketplace/plugins/flightdeck"
install -m 0644 "$files/claude/marketplace.json" "$marketplace/.claude-plugin/marketplace.json"
git -C "$flightdeck" archive FETCH_HEAD .claude-plugin/plugin.json hooks types LICENSE |
    tar -x -o -C "$marketplace/plugins/flightdeck"
chown -R root:root "$marketplace"
chmod -R u=rwX,go=rX "$marketplace"
rm -rf "$flightdeck"

install -d -m 0755 /etc/claude-code
install -m 0644 "$files/claude/managed-settings.json" /etc/claude-code/managed-settings.json
install -m 0644 "$files/claude/managed-mcp.json" /etc/claude-code/managed-mcp.json
install -d -m 0755 /etc/naos /etc/codex /etc/gemini-cli /etc/opencode
install -m 0444 "$files/AGENTS.md" /etc/naos/AGENTS.md
ln -sf /etc/naos/AGENTS.md /etc/claude-code/CLAUDE.md
install -m 0644 "$files/codex/config.toml" /etc/codex/config.toml
install -m 0644 "$files/gemini/settings.json" /etc/gemini-cli/settings.json
# naos-models writes the model of the Run there; Gemini CLI reads it only where root owns it.
ln -sf /run/naos/gemini.json /etc/gemini-cli/system-defaults.json
install -m 0644 "$files/opencode/opencode.json" /etc/opencode/opencode.json

install -m 0755 "$files/naos-session" /etc/init.d/naos-session
install -m 0755 "$files/naos-secrets" /etc/init.d/naos-secrets
install -m 0755 "$files/naos-gates" /etc/init.d/naos-gates
install -m 0755 "$files/naos-mcp" /usr/local/bin/naos-mcp
rm -f /usr/local/bin/claude
install -m 0755 "$files/naos-claude" /usr/local/bin/claude
install -m 0755 "$files/naos-mcpd" /usr/local/bin/naos-mcpd
install -m 0755 "$files/naos-a2ad" /usr/local/bin/naos-a2ad
install -m 0755 "$files/naos-a2a" /etc/init.d/naos-a2a
# The task command of each agent uses flags of its pinned CLI; their help still has to name them.
help=$(mktemp -d)
HOME=$help /usr/local/bin/naos-a2ad --check
rm -rf "$help"
install -m 0755 "$files/naos-models" /usr/local/bin/naos-models
/usr/local/bin/naos-models --check-gemini "$agents/node_modules/@google/gemini-cli/bundle"
install -m 0755 "$files/naos-model" /etc/init.d/naos-model
install -m 0644 "$files/naos-model.sh" /etc/profile.d/naos-model.sh
install -m 0755 "$files/naos-resize" /etc/init.d/naos-resize
install -m 0755 "$files/naos-resize.sh" /usr/local/bin/naos-resize
install -m 0644 "$files/naos-console.sh" /etc/profile.d/naos-console.sh
install -m 0644 "$files/tmux.conf" /etc/tmux.conf
rc-update add naos-secrets default
rc-update add naos-gates default
rc-update add naos-session default
rc-update add naos-a2a default
rc-update add naos-model default
rc-update add naos-resize default

# The agents keep their state in these directories, so they stay naos-owned;
# only the shipped skill and instructions inside them belong to root. OpenCode reads
# the skills of .claude.
install -d -o naos -g naos -m 0700 "$home/.pi"
for agent in .claude .codex .gemini .kimi-code .pi/agent; do
    install -d -o naos -g naos -m 0700 "$home/$agent" "$home/$agent/skills"
    install -d -o root -g root -m 0755 "$home/$agent/skills/naos-environment"
    install -o root -g root -m 0444 \
        "$files/skills/naos-environment/SKILL.md" \
        "$home/$agent/skills/naos-environment/SKILL.md"
done
ln -sf /etc/naos/AGENTS.md "$home/.codex/AGENTS.md"
ln -sf /etc/naos/AGENTS.md "$home/.gemini/GEMINI.md"
ln -sf /etc/naos/AGENTS.md "$home/.kimi-code/AGENTS.md"
ln -sf /etc/naos/AGENTS.md "$home/.pi/agent/AGENTS.md"

# Kimi Code can edit this one, so it is naos-owned.
install -o naos -g naos -m 0600 "$files/kimi/mcp.json" "$home/.kimi-code/mcp.json"

# Pi rewrites these two itself, so they are naos-owned; naos-models writes its models.
install -o naos -g naos -m 0600 "$files/pi/settings.json" "$home/.pi/agent/settings.json"
install -o naos -g naos -m 0600 "$files/pi/mcp.json" "$home/.pi/agent/mcp.json"
ln -sf /run/naos/pi-models.json "$home/.pi/agent/models.json"

# Goose rewrites its own config, so the file is naos-owned; the instructions stay root's.
install -d -o naos -g naos -m 0700 "$home/.config" "$home/.config/goose"
install -o naos -g naos -m 0600 "$files/goose/config.yaml" "$home/.config/goose/config.yaml"
ln -sf /etc/naos/AGENTS.md "$home/.config/goose/.goosehints"

# The placeholder key is approved; onboarding is skipped, since its check reaches
# api.anthropic.com past the gateway and fails without DNS.
install -o naos -g naos -m 0600 "$files/claude/claude.json" "$home/.claude.json"

rm -rf "$files" /root/.npm /var/cache/apk/*
