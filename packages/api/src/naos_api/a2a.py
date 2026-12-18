from typing import Annotated, Any, Literal, Self

from pydantic import Field, StrictInt, model_validator

from naos_api.errors import PolicyError
from naos_api.spec import PolicyName, StrictModel

Skill = Literal["exec", "read_file", "http", "reset"]
SKILLS: tuple[Skill, ...] = ("exec", "read_file", "http", "reset")
PeerName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
AgentName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
MaxTasks = Annotated[StrictInt, Field(ge=1, le=16)]
A2aPolicyId = Annotated[str, Field(pattern=r"^a2apol_[0-9a-f]{32}$")]
MAX_AGENT_PEERS = 8
MAX_CALLERS = 16


class A2aPeerIn(StrictModel):
    name: PeerName = "sandbox"
    sandbox: PolicyName | None = None
    agent: AgentName | None = None
    run: PeerName | None = None
    skills: Annotated[list[Skill], Field(max_length=len(SKILLS))] | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        if [self.sandbox, self.agent, self.run].count(None) != 2:
            raise ValueError(
                "a peer names a sandbox profile, a registered agent or a name a run serves"
            )
        if self.sandbox is None and self.skills is not None:
            raise ValueError("only a sandbox peer's skills are chosen by the policy")
        return self


# A Run holding this policy serves its agent under `name` to the Runs holding an accepted policy.
class A2aServeIn(StrictModel):
    name: PeerName
    accept: Annotated[list[A2aPolicyId], Field(min_length=1, max_length=MAX_CALLERS)]
    max_tasks: Annotated[StrictInt, Field(ge=1, le=4)] = 1
    task_timeout_seconds: Annotated[StrictInt, Field(ge=30, le=3600)] = 600


class A2aPolicyIn(StrictModel):
    peers: Annotated[list[A2aPeerIn], Field(max_length=MAX_AGENT_PEERS + 1)] = []
    max_tasks: MaxTasks = 4
    serve: A2aServeIn | None = None

    @model_validator(mode="after")
    def _peers_or_serve(self) -> Self:
        if not self.peers and self.serve is None:
            raise ValueError("an a2a policy names a peer or serves its agent")
        return self


class A2aSandboxPeer(StrictModel):
    name: str
    sandbox: str
    skills: list[Skill]


# A2A carries no skill in a message, so a policy allows a remote agent whole.
class A2aAgentPeer(StrictModel):
    name: str
    agent: str


# The agent of whichever started Run serves `run` and accepts this policy.
class A2aRunPeer(StrictModel):
    name: str
    run: str


class A2aServe(StrictModel):
    name: str
    accept: list[str]
    max_tasks: int
    task_timeout_seconds: int


class A2aPolicy(StrictModel):
    peers: list[A2aSandboxPeer | A2aAgentPeer | A2aRunPeer]
    max_tasks: int
    serve: A2aServe | None = None

    # Without serve the document is what it was before the key, so its digest stays.
    def document(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


def resolve_a2a_policy(policy: A2aPolicyIn) -> A2aPolicy:
    peers: list[A2aSandboxPeer | A2aAgentPeer | A2aRunPeer] = []
    for peer in policy.peers:
        if any(held.name == peer.name for held in peers):
            raise PolicyError(f"a2a peer {peer.name} is named twice", code="a2a_peer_repeated")
        if peer.run is not None:
            peers.append(A2aRunPeer(name=peer.name, run=peer.run))
            continue
        if peer.sandbox is None:
            peers.append(A2aAgentPeer(name=peer.name, agent=str(peer.agent)))
            continue
        skills = list(SKILLS) if peer.skills is None else peer.skills
        if not skills:
            raise PolicyError(f"a2a peer {peer.name} grants no skill", code="a2a_peer_no_skill")
        if len(set(skills)) != len(skills):
            raise PolicyError(f"a2a peer {peer.name} repeats a skill", code="a2a_skill_repeated")
        # Ordered by SKILLS so documents granting the same set share one digest.
        ordered = [skill for skill in SKILLS if skill in skills]
        peers.append(A2aSandboxPeer(name=peer.name, sandbox=peer.sandbox, skills=ordered))
    if sum(isinstance(peer, A2aSandboxPeer) for peer in peers) > 1:
        raise PolicyError("an a2a policy names at most one sandbox", code="a2a_sandbox_repeated")
    if sum(not isinstance(peer, A2aSandboxPeer) for peer in peers) > MAX_AGENT_PEERS:
        raise PolicyError(
            f"an a2a policy names at most {MAX_AGENT_PEERS} remote agents and runs",
            code="a2a_agents_too_many",
        )
    serve = None
    if policy.serve is not None:
        if any(isinstance(peer, A2aRunPeer) and peer.run == policy.serve.name for peer in peers):
            raise PolicyError(
                f"an a2a policy cannot name {policy.serve.name}, the name it serves",
                code="a2a_serves_itself",
            )
        # Sorted and once each, so policies accepting the same callers share one digest.
        serve = A2aServe(**policy.serve.model_dump() | {"accept": sorted(set(policy.serve.accept))})
    return A2aPolicy(peers=peers, max_tasks=policy.max_tasks, serve=serve)


def _peers(document: dict[str, Any]) -> list[dict[str, Any]]:
    peers = document.get("peers")
    return [peer for peer in peers if isinstance(peer, dict)] if isinstance(peers, list) else []


def sandbox_names(document: dict[str, Any]) -> list[str]:
    return [str(peer["sandbox"]) for peer in _peers(document) if "sandbox" in peer]


def agent_names(document: dict[str, Any]) -> list[str]:
    return [str(peer["agent"]) for peer in _peers(document) if "agent" in peer]


def run_peers(document: dict[str, Any]) -> list[dict[str, Any]]:
    return [peer for peer in _peers(document) if "run" in peer]


def served(document: dict[str, Any] | None) -> dict[str, Any] | None:
    serve = (document or {}).get("serve")
    return serve if isinstance(serve, dict) else None
