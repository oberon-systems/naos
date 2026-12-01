from typing import Any

DEFAULT = "goose"
HARNESSES = {
    "goose": "Goose",
    "claude": "Claude Code",
    "gemini": "Gemini CLI",
    "opencode": "OpenCode",
    "pi": "Pi",
    "codex": "Codex",
    "kimi": "Kimi Code",
}


# The API leaves the default out of a stored spec.
def harness_of(spec: dict[str, Any]) -> str:
    return str(spec.get("harness", DEFAULT))


def harness_name(harness: str) -> str:
    return HARNESSES.get(harness, harness)
