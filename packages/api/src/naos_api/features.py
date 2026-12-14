from enum import StrEnum


class Feature(StrEnum):
    RUNS_START = "runs.start"
    RUNS_OPERATE = "runs.operate"
    RUNS_MERGE = "runs.merge"
    PROFILES_WRITE = "profiles.write"
    POLICIES_WRITE = "policies.write"
    IMAGES_WRITE = "images.write"
    SECRETS_WRITE = "secrets.write"
    MCP_SERVERS_WRITE = "mcp_servers.write"
    A2A_AGENTS_WRITE = "a2a_agents.write"
    RUNNERS_MANAGE = "runners.manage"
    USERS_MANAGE = "users.manage"


EVERY = frozenset(Feature)
