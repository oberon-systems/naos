from typing import Any

from sqlmodel import (
    JSON,
    AutoString,
    BigInteger,
    Column,
    Field,
    LargeBinary,
    SQLModel,
    UniqueConstraint,
)

from naos_api.clock import now_ts
from naos_api.lifecycle import RunStatus
from naos_api.sealing import is_sealed
from naos_api.spec import PolicyKind

# Every integer column is a 32-bit integer, so no input past this reaches one.
MAX_INT = 2**31 - 1


class Sealed(AutoString):
    """Text that is always encrypted: anything else is refused before it reaches the database."""

    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> Any:
        if not is_sealed(value):
            raise ValueError("a secret value must be sealed before it is stored")
        return value


class Policy(SQLModel, table=True):
    __tablename__ = "policies"
    __table_args__ = (UniqueConstraint("kind", "digest"), UniqueConstraint("kind", "name"))

    id: str = Field(primary_key=True)
    kind: PolicyKind
    name: str | None = None
    digest: str
    document: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    created_at: int = Field(default_factory=now_ts)


class Runner(SQLModel, table=True):
    __tablename__ = "agents"

    id: str = Field(primary_key=True)
    name: str
    token_hash: str = Field(unique=True)
    token_expires_at: int
    prev_token_hash: str | None = Field(default=None, unique=True)
    prev_token_expires_at: int | None = None
    created_at: int = Field(default_factory=now_ts)
    last_heartbeat_at: int | None = None
    # The capacity of the last heartbeat, kept so the slots of a runner whose
    # lease has lapsed are still known.
    capacity: int | None = None
    revoked_at: int | None = None
    drained_at: int | None = None
    # What the agent reports about itself, and the address the API last saw it from.
    host: str | None = None
    address: str | None = None
    zone: str | None = None
    platform: str | None = None
    version: str | None = None
    labels: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    heartbeat_seconds: int | None = None


class Lease(SQLModel, table=True):
    __tablename__ = "leases"

    id: str = Field(primary_key=True)
    runner_id: str = Field(index=True)
    # Carries runner_id while the lease is live and NULL once it expires. A plain UNIQUE
    # over it is the portable form of "one live lease per runner": NULLs never collide.
    live_runner_id: str | None = Field(default=None, unique=True)
    acquired_at: int
    expires_at: int
    expired_at: int | None = None


class Run(SQLModel, table=True):
    __tablename__ = "runs"

    id: str = Field(primary_key=True)
    seq: int = Field(unique=True)
    status: RunStatus = Field(default=RunStatus.PENDING, index=True)
    status_reason: str | None = None
    spec: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    mount_policy_id: str | None = None
    network_policy_id: str | None = None
    shell_policy_id: str | None = None
    mcp_policy_id: str | None = None
    # The registry entries the mcp policy named, copied when the Run took that policy.
    mcp_document: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON(none_as_null=True))
    )
    model_policy_id: str | None = None
    profile_id: str | None = Field(default=None, index=True)
    runner_id: str | None = Field(default=None, index=True)
    lease_id: str | None = Field(default=None, index=True)
    idempotency_key: str = Field(unique=True)
    request_digest: str
    created_at: int = Field(default_factory=now_ts)
    updated_at: int = Field(default_factory=now_ts)
    started_at: int | None = None
    finished_at: int | None = None


class RunPolicy(SQLModel, table=True):
    __tablename__ = "run_policies"

    run_id: str = Field(primary_key=True)
    seq: int = Field(primary_key=True)
    kind: PolicyKind
    # Unset for a document written for this Run alone.
    policy_id: str | None = None
    previous_id: str | None = None
    document: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    created_at: int = Field(default_factory=now_ts)


class Profile(SQLModel, table=True):
    __tablename__ = "profiles"

    id: str = Field(primary_key=True)
    name: str = Field(unique=True)
    spec: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    digest: str
    created_at: int = Field(default_factory=now_ts)
    updated_at: int = Field(default_factory=now_ts)


class Merge(SQLModel, table=True):
    __tablename__ = "merges"

    run_id: str = Field(primary_key=True)
    entries: list[dict[str, Any]] = Field(sa_column=Column(JSON, nullable=False))
    decision: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    conflicts: list[dict[str, Any]] | None = Field(
        default=None, sa_column=Column(JSON(none_as_null=True))
    )
    report: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    created_at: int = Field(default_factory=now_ts)
    updated_at: int = Field(default_factory=now_ts)


class RunCheckpoint(SQLModel, table=True):
    __tablename__ = "run_checkpoints"

    run_id: str = Field(primary_key=True)
    seq: int = Field(primary_key=True)
    status: str
    entries: list[dict[str, Any]] | None = Field(
        default=None, sa_column=Column(JSON(none_as_null=True))
    )
    decision: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    conflicts: list[dict[str, Any]] | None = Field(
        default=None, sa_column=Column(JSON(none_as_null=True))
    )
    report: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    reason: str | None = None
    created_at: int = Field(default_factory=now_ts)
    updated_at: int = Field(default_factory=now_ts)


class RunSuspension(SQLModel, table=True):
    __tablename__ = "run_suspensions"

    run_id: str = Field(primary_key=True)
    suspended_by: str
    suspended_at: int = Field(default_factory=now_ts)


class RunGrant(SQLModel, table=True):
    __tablename__ = "run_grants"
    __table_args__ = (UniqueConstraint("run_id", "seq"),)

    id: str = Field(primary_key=True)
    run_id: str = Field(index=True)
    seq: int
    kind: str
    target: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    reason: str
    status: str
    code: str | None = None
    mode: str | None = None
    expires_at: int | None = None
    # The registry entry of a granted mcp server, copied when the grant was allowed.
    server: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    decided_by: str | None = None
    decided_at: int | None = None
    created_at: int = Field(default_factory=now_ts)
    updated_at: int = Field(default_factory=now_ts)


class GrantSettings(SQLModel, table=True):
    __tablename__ = "grant_settings"

    id: int = Field(primary_key=True)
    window_minutes: int
    updated_by: str | None = None
    updated_at: int = Field(default_factory=now_ts)


# The value lives on the table class only, so nothing built from SecretMeta can carry it.
class SecretMeta(SQLModel):
    id: str = Field(primary_key=True)
    name: str = Field(unique=True)
    expires_at: int | None = None
    created_at: int = Field(default_factory=now_ts)
    rotated_at: int | None = None
    mount: str | None = None


class Secret(SecretMeta, table=True):
    __tablename__ = "secrets"

    # Opened with naos_api.sealing, and only to be issued to a runner.
    value: str = Field(sa_column=Column(Sealed(), nullable=False))


class McpServer(SQLModel, table=True):
    __tablename__ = "mcp_servers"

    id: str = Field(primary_key=True)
    name: str = Field(unique=True)
    url: str
    credential: str | None = None
    timeout_seconds: int
    max_calls_per_minute: int
    disabled_at: int | None = None
    created_at: int = Field(default_factory=now_ts)
    updated_at: int = Field(default_factory=now_ts)


class AuditEvent(SQLModel, table=True):
    __tablename__ = "audit_events"

    seq: int | None = Field(default=None, primary_key=True)
    id: str = Field(unique=True)
    at: int
    received_at: int
    source: str
    event: str = Field(index=True)
    actor: str
    run_id: str | None = Field(default=None, index=True)
    vm_id: str | None = None
    runner_id: str | None = Field(default=None, index=True)
    data: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))


class ConsoleChunk(SQLModel, table=True):
    __tablename__ = "console_chunks"
    __table_args__ = (UniqueConstraint("run_id", "offset"),)

    seq: int | None = Field(default=None, primary_key=True)
    run_id: str = Field(index=True)
    offset: int
    end: int
    data: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    at: int


class ConsoleSize(SQLModel, table=True):
    __tablename__ = "console_sizes"

    run_id: str = Field(primary_key=True)
    cols: int
    rows: int
    owner: str
    view: str
    at: int


# Whether a runner lets naos-cli attach to its consoles itself, and where the CLI dials it.
class RunnerDirectConsole(SQLModel, table=True):
    __tablename__ = "runner_direct_consoles"

    runner_id: str = Field(primary_key=True)
    enabled: bool
    address: str
    port: int
    fingerprint: str | None = None
    updated_at: int


# One direct attach, taken once by the runner; only the ticket's hash is kept.
class ConsoleTicket(SQLModel, table=True):
    __tablename__ = "console_tickets"

    digest: str = Field(primary_key=True)
    run_id: str = Field(index=True)
    runner_id: str
    user_id: str
    user_name: str
    credential: str
    expires_at: int
    redeemed_at: int | None = None


class Image(SQLModel, table=True):
    __tablename__ = "images"

    id: str = Field(primary_key=True)
    version: str
    digest: str = Field(unique=True)
    url: str
    name: str | None = None
    size_bytes: int | None = Field(default=None, sa_type=BigInteger)
    built_at: int | None = None
    created_at: int = Field(default_factory=now_ts)


# An agent an image carries, as its build manifest states it; written once with the image.
class ImageHarness(SQLModel, table=True):
    __tablename__ = "image_harnesses"

    image_id: str = Field(primary_key=True)
    name: str = Field(primary_key=True)
    spec: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    created_at: int = Field(default_factory=now_ts)


# The console tty an image's build manifest states; written once with the image.
class ImageConsole(SQLModel, table=True):
    __tablename__ = "image_consoles"

    image_id: str = Field(primary_key=True)
    console: str
    created_at: int = Field(default_factory=now_ts)


# An image whose build manifest says its guest can freeze the workspace for a checkpoint.
class ImageCheckpoint(SQLModel, table=True):
    __tablename__ = "image_checkpoints"

    image_id: str = Field(primary_key=True)
    created_at: int = Field(default_factory=now_ts)


# What an image is for, as its build manifest states it; one without a manifest is an agent image.
class ImageTag(SQLModel, table=True):
    __tablename__ = "image_tags"

    image_id: str = Field(primary_key=True)
    tag: str = Field(primary_key=True)
    created_at: int = Field(default_factory=now_ts)


# A sandbox recipe by its digest: the shell script that prepares a branch, never changed.
class SandboxRecipe(SQLModel, table=True):
    __tablename__ = "sandbox_recipes"

    digest: str = Field(primary_key=True)
    script: str
    created_at: int = Field(default_factory=now_ts)


class SandboxProfile(SQLModel, table=True):
    __tablename__ = "sandbox_profiles"

    id: str = Field(primary_key=True)
    name: str = Field(unique=True)
    spec: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    digest: str
    created_at: int = Field(default_factory=now_ts)
    updated_at: int = Field(default_factory=now_ts)


# A branch a runner prepared from a sandbox image and a recipe, kept in its cache between Runs.
class SandboxBranch(SQLModel, table=True):
    __tablename__ = "sandbox_branches"

    runner_id: str = Field(primary_key=True)
    key: str = Field(primary_key=True)
    profile_id: str | None = None
    profile_name: str
    image_id: str
    image_digest: str
    recipe_digest: str | None = None
    status: str
    size_bytes: int | None = Field(default=None, sa_type=BigInteger)
    exit_code: int | None = None
    log_tail: str | None = None
    built_at: int | None = None
    used_at: int | None = None
    created_at: int = Field(default_factory=now_ts)
    updated_at: int = Field(default_factory=now_ts)


# The sandbox a Run may start, as its a2a policy and sandbox profile stood when it was created.
class RunSandbox(SQLModel, table=True):
    __tablename__ = "run_sandboxes"

    run_id: str = Field(primary_key=True)
    policy_id: str
    profile_id: str
    image_id: str
    branch_key: str
    document: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    created_at: int = Field(default_factory=now_ts)


# The a2a document a Run holds, remote agents copied from the registry; no policy for an edit.
class RunA2a(SQLModel, table=True):
    __tablename__ = "run_a2a"

    run_id: str = Field(primary_key=True)
    policy_id: str | None = None
    document: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    created_at: int = Field(default_factory=now_ts)


# A task the agent of one Run hands to the agent another Run serves; `run_id` is the caller.
class A2aRunTask(SQLModel, table=True):
    __tablename__ = "a2a_run_tasks"

    id: str = Field(primary_key=True)
    run_id: str = Field(index=True)
    serving_run_id: str = Field(index=True)
    peer: str
    served: str
    state: str
    text: str
    data: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    output: str | None = None
    output_data: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON(none_as_null=True))
    )
    error: str | None = None
    cancel: bool = False
    timeout_seconds: int
    created_at: int = Field(default_factory=now_ts)
    updated_at: int = Field(default_factory=now_ts)
    ended_at: int | None = None


# The browser a Run may start, as its browser policy stood when the Run was created.
class RunBrowser(SQLModel, table=True):
    __tablename__ = "run_browsers"

    run_id: str = Field(primary_key=True)
    policy_id: str = Field(index=True)
    image_id: str = Field(index=True)
    document: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    created_at: int = Field(default_factory=now_ts)


# A remote A2A agent; a Run reaches it only through the card an operator pinned.
class A2aAgent(SQLModel, table=True):
    __tablename__ = "a2a_agents"

    id: str = Field(primary_key=True)
    name: str = Field(unique=True)
    card_url: str
    credential: str | None = None
    auth: str = "bearer"
    header: str | None = None
    timeout_seconds: int
    max_calls_per_minute: int
    max_input_bytes: int
    card_digest: str | None = None
    interface_url: str | None = None
    pinned_at: int | None = None
    disabled_at: int | None = None
    created_at: int = Field(default_factory=now_ts)
    updated_at: int = Field(default_factory=now_ts)


# The card a runner last fetched for an agent, kept for the operator to read and pin.
class A2aAgentCard(SQLModel, table=True):
    __tablename__ = "a2a_agent_cards"

    agent: str = Field(primary_key=True)
    card: dict[str, Any] = Field(sa_column=Column(JSON, nullable=False))
    digest: str
    interface_url: str | None = None
    problem: str | None = None
    runner_id: str
    fetched_at: int


# The tools a registered MCP server listed when a runner last asked it for the policy editor.
class McpServerTools(SQLModel, table=True):
    __tablename__ = "mcp_server_tools"

    server: str = Field(primary_key=True)
    tools: list[dict[str, str]] = Field(sa_column=Column(JSON, nullable=False))
    runner_id: str
    listed_at: int


# A user's credential generation, keyed by the user id: a logout bumps it to end them all.
class OperatorCredential(SQLModel, table=True):
    __tablename__ = "operator_credentials"

    id: str = Field(primary_key=True)
    generation: int
    updated_at: int


class User(SQLModel, table=True):
    __tablename__ = "users"

    id: str = Field(primary_key=True)
    name: str = Field(unique=True)
    created_at: int
    disabled_at: int | None = None


class UserPassword(SQLModel, table=True):
    __tablename__ = "user_passwords"

    user_id: str = Field(primary_key=True)
    hash: str
    must_change: bool
    changed_at: int


class Group(SQLModel, table=True):
    __tablename__ = "groups"

    id: str = Field(primary_key=True)
    name: str = Field(unique=True)
    builtin: bool
    created_at: int


class GroupFeature(SQLModel, table=True):
    __tablename__ = "group_features"

    group_id: str = Field(primary_key=True)
    feature: str = Field(primary_key=True)


class GroupMember(SQLModel, table=True):
    __tablename__ = "group_members"

    group_id: str = Field(primary_key=True)
    user_id: str = Field(primary_key=True, index=True)


# The person behind an operator event, with the name they had when it happened.
class AuditEventUser(SQLModel, table=True):
    __tablename__ = "audit_event_users"

    event_id: str = Field(primary_key=True)
    user_id: str = Field(index=True)
    user_name: str
