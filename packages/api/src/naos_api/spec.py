import hashlib
import json
from collections.abc import Mapping
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictInt,
    model_serializer,
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PolicyKind(StrEnum):
    MOUNT = "mount"
    NETWORK = "network"
    SHELL = "shell"
    MCP = "mcp"
    MODEL = "model"
    A2A = "a2a"
    BROWSER = "browser"


PolicyId = Annotated[str, Field(pattern=r"^[a-z][a-z0-9]*_[0-9a-f]{32}$")]
PolicyName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
ImageId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
RunnerId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_]{1,64}$")]


class ImageRef(StrictModel):
    id: ImageId
    digest: Digest


class RuntimeSpec(StrictModel):
    cpu: Annotated[StrictInt, Field(ge=1, le=64)]
    memory_mib: Annotated[StrictInt, Field(ge=256, le=262144)]
    disk_gib: Annotated[StrictInt, Field(ge=1, le=2048)]


class PolicyRef(StrictModel):
    policy: PolicyId | None = None


class MergeSpec(StrictModel):
    policy: Literal["always", "ask", "never"] = "ask"


# The agent of a Run. The image must have it: naos-session starts nothing it does not know.
Harness = Literal["goose", "claude", "gemini", "opencode", "pi", "codex", "kimi"]
DEFAULT_HARNESS: Harness = "goose"


class ProfileSpec(StrictModel):
    harness: Harness = DEFAULT_HARNESS
    runtime: RuntimeSpec
    mounts: PolicyRef = PolicyRef()
    network: PolicyRef = PolicyRef()
    shell: PolicyRef = PolicyRef()
    mcp: PolicyRef = PolicyRef()
    model: PolicyRef = PolicyRef()
    a2a: PolicyRef = PolicyRef()
    browser: PolicyRef = PolicyRef()
    merge: MergeSpec = MergeSpec()
    timeout: Annotated[StrictInt, Field(ge=60, le=86400)]

    # Defaults are left out, so specs stored before the choice keep their digests.
    @model_serializer(mode="wrap")
    def _chosen(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        document: dict[str, Any] = handler(self)
        if self.harness == DEFAULT_HARNESS:
            del document["harness"]
        if self.a2a.policy is None:
            del document["a2a"]
        if self.browser.policy is None:
            del document["browser"]
        return document

    def policy_refs(self) -> dict[PolicyKind, str | None]:
        return {
            PolicyKind.MOUNT: self.mounts.policy,
            PolicyKind.NETWORK: self.network.policy,
            PolicyKind.SHELL: self.shell.policy,
            PolicyKind.MCP: self.mcp.policy,
            PolicyKind.MODEL: self.model.policy,
            PolicyKind.A2A: self.a2a.policy,
            PolicyKind.BROWSER: self.browser.policy,
        }


class RunSpec(ProfileSpec):
    image: ImageRef
    # Unset lets any runner claim the Run.
    runner: RunnerId | None = None


def digest_of(document: Mapping[str, Any]) -> str:
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()
