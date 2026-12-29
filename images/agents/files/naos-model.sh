# shellcheck shell=sh
# Agents reach their model through the gateway of this Run. The keys below are
# placeholders: the runner drops them and sets the provider's own.

export OPENAI_BASE_URL=http://127.0.0.1:4000/v1
export ANTHROPIC_BASE_URL=http://127.0.0.1:4000
export OPENAI_API_KEY=naos-placeholder
export ANTHROPIC_API_KEY=naos-placeholder
export GOOGLE_GEMINI_BASE_URL=http://127.0.0.1:4000
export GEMINI_API_KEY=naos-placeholder

# Goose takes the anthropic host from ANTHROPIC_HOST only, and ignores the
# GOOSE_PROVIDER__* its docs name; naos-session sets the provider and the model.
export ANTHROPIC_HOST=http://127.0.0.1:4000
export GOOSE_DISABLE_KEYRING=1

# naos-models writes this file; PI_OFFLINE stops Pi's requests to its own hosts.
export OPENCODE_CONFIG=/run/naos/opencode.json
export PI_OFFLINE=1
export KIMI_CODE_NO_AUTO_UPDATE=1
export KIMI_DISABLE_TELEMETRY=1

# shellcheck disable=SC1091  # written at boot by naos-session
[ -r /run/naos/agent.env ] && . /run/naos/agent.env
