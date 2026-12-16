from typing import Annotated, Any, Literal, Self

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field

from naos_api import policies
from naos_api.a2a import A2aPolicyIn
from naos_api.auth import Requires
from naos_api.browser import BrowserPolicyIn
from naos_api.features import Feature
from naos_api.mcp import McpPolicyIn
from naos_api.model import ModelPolicyIn
from naos_api.models import MAX_INT, Policy
from naos_api.mounts import MountPolicyIn
from naos_api.network import NetworkPolicyIn
from naos_api.routes.deps import MountRootsDep, SessionDep
from naos_api.shell import ShellPolicyIn
from naos_api.spec import PolicyKind, PolicyName, StrictModel


class MountPolicyCreate(StrictModel):
    kind: Literal["mount"]
    name: PolicyName | None = None
    document: MountPolicyIn


class NetworkPolicyCreate(StrictModel):
    kind: Literal["network"]
    name: PolicyName | None = None
    document: NetworkPolicyIn


class ShellPolicyCreate(StrictModel):
    kind: Literal["shell"]
    name: PolicyName | None = None
    document: ShellPolicyIn


class McpPolicyCreate(StrictModel):
    kind: Literal["mcp"]
    name: PolicyName | None = None
    document: McpPolicyIn


class ModelPolicyCreate(StrictModel):
    kind: Literal["model"]
    name: PolicyName | None = None
    document: ModelPolicyIn


class A2aPolicyCreate(StrictModel):
    kind: Literal["a2a"]
    name: PolicyName | None = None
    document: A2aPolicyIn


class BrowserPolicyCreate(StrictModel):
    kind: Literal["browser"]
    name: PolicyName | None = None
    document: BrowserPolicyIn


PolicyCreate = Annotated[
    MountPolicyCreate
    | NetworkPolicyCreate
    | ShellPolicyCreate
    | McpPolicyCreate
    | ModelPolicyCreate
    | A2aPolicyCreate
    | BrowserPolicyCreate,
    Field(discriminator="kind"),
]


class PolicyRead(BaseModel):
    id: str
    kind: PolicyKind
    name: str | None
    digest: str
    document: dict[str, Any]
    created_at: int
    profiles: list[str]
    runs_open: int
    runs_total: int

    @classmethod
    def viewed(cls, view: policies.PolicyView) -> Self:
        policy = view.policy
        return cls(
            id=policy.id,
            kind=policy.kind,
            name=policy.name,
            digest=policy.digest,
            document=policy.document,
            created_at=policy.created_at,
            profiles=view.profiles,
            runs_open=view.runs_open,
            runs_total=view.runs_total,
        )


def _read(session: SessionDep, policy: Policy) -> PolicyRead:
    return PolicyRead.viewed(policies.view_policies(session, [policy])[0])


router = APIRouter()


@router.post("/policies", status_code=201, dependencies=[Depends(Requires(Feature.POLICIES_WRITE))])
def create_policy(
    body: PolicyCreate, session: SessionDep, roots: MountRootsDep, response: Response
) -> PolicyRead:
    if isinstance(body, MountPolicyCreate):
        policy, created = policies.create_mount_policy(session, body.document, roots, body.name)
    elif isinstance(body, NetworkPolicyCreate):
        policy, created = policies.create_network_policy(session, body.document, body.name)
    elif isinstance(body, ShellPolicyCreate):
        policy, created = policies.create_shell_policy(session, body.document, body.name)
    elif isinstance(body, McpPolicyCreate):
        policy, created = policies.create_mcp_policy(session, body.document, body.name)
    elif isinstance(body, ModelPolicyCreate):
        policy, created = policies.create_model_policy(session, body.document, body.name)
    elif isinstance(body, A2aPolicyCreate):
        policy, created = policies.create_a2a_policy(session, body.document, body.name)
    else:
        policy, created = policies.create_browser_policy(session, body.document, body.name)
    if not created:
        response.status_code = 200
    return _read(session, policy)


@router.get("/policies")
def list_policies(
    session: SessionDep,
    kind: PolicyKind | None = None,
    q: Annotated[str | None, Query(max_length=128)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 100,
    offset: Annotated[int, Query(ge=0, le=MAX_INT)] = 0,
) -> list[PolicyRead]:
    page = policies.list_policies(session, kind, q, limit, offset)
    return [PolicyRead.viewed(view) for view in policies.view_policies(session, page)]


@router.get("/policies/{policy_id}")
def get_policy(policy_id: str, session: SessionDep) -> PolicyRead:
    return _read(session, policies.get_policy(session, policy_id))


@router.delete(
    "/policies/{policy_id}",
    status_code=204,
    dependencies=[Depends(Requires(Feature.POLICIES_WRITE))],
)
def delete_policy(policy_id: str, session: SessionDep) -> None:
    policies.delete_policy(session, policy_id)
