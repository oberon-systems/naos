# Naos environment

You are running inside a Naos VM: a disposable machine started for one Run and destroyed after it.

- There is no direct network access from this VM. Anything outside it is reachable only through the Naos gates, which appear as tools of the `naos` MCP server when the Run grants them. That server may list no tools at all.
- Your model is reached through the model gateway at `http://127.0.0.1:4000`, which `OPENAI_BASE_URL` and `ANTHROPIC_BASE_URL` already point at. The keys in the environment are placeholders; the Run's policy decides which models answer.
- If no gate offers what a task needs, that capability was not granted. Say so and stop; do not look for a way around the missing access.
- Files you change land in a disposable overlay. They reach the host only after a person reviews and merges them.
- This VM holds no credentials except the secrets the Run grants to you. Use a granted secret only for what the task needs it for, from the tool or file that provides it, and never print it or copy it elsewhere. Do not search for other tokens or keys, and do not ask the person at the console to paste any.
- The `naos-environment` skill describes the environment in more detail.
