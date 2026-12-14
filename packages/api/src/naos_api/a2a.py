from typing import Annotated, Any, Literal, Self

from pydantic import Field, StrictInt, model_validator

from naos_api.errors import PolicyError
from naos_api.spec import PolicyName, StrictModel

Skill = Literal["exec", "read_file", "http", "reset"]
SKILLS: tuple[Skill, ...] = ("exec", "read_file", "http", "reset")
PeerName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
AgentName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
MaxTasks = Annotated[StrictInt, Field(ge=1, le=16)]
MAX_AGENT_PEERS = 8


class A2aPeerIn(StrictModel):
    name: PeerName = "sandbox"
    sandbox: PolicyName | None = None
    agent: AgentName | None = None
    skills: Annotated[list[Skill], Field(max_length=len(SKILLS))] | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        if (self.sandbox is None) == (self.agent is None):
            raise ValueError("a peer names either a sandbox profile or a registered agent")
        if self.agent is not None and self.skills is not None:
            raise ValueError("a remote agent's skills are not chosen by the policy")
        return self


class A2aPolicyIn(StrictModel):
    peers: Annotated[list[A2aPeerIn], Field(min_length=1, max_length=MAX_AGENT_PEERS + 1)]
    max_tasks: MaxTasks = 4


class A2aSandboxPeer(StrictModel):
    name: str
    sandbox: str
    skills: list[Skill]


# A2A carries no skill in a message, so a policy allows a remote agent whole.
class A2aAgentPeer(StrictModel):
    name: str
    agent: str


class A2aPolicy(StrictModel):
    peers: list[A2aSandboxPeer | A2aAgentPeer]
    max_tasks: int


def resolve_a2a_policy(policy: A2aPolicyIn) -> A2aPolicy:
    peers: list[A2aSandboxPeer | A2aAgentPeer] = []
    for peer in policy.peers:
        if any(held.name == peer.name for held in peers):
            raise PolicyError(f"a2a peer {peer.name} is named twice", code="a2a_peer_repeated")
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
    if sum(isinstance(peer, A2aAgentPeer) for peer in peers) > MAX_AGENT_PEERS:
        raise PolicyError(
            f"an a2a policy names at most {MAX_AGENT_PEERS} remote agents",
            code="a2a_agents_too_many",
        )
    return A2aPolicy(peers=peers, max_tasks=policy.max_tasks)


def _peers(document: dict[str, Any]) -> list[dict[str, Any]]:
    peers = document.get("peers")
    return [peer for peer in peers if isinstance(peer, dict)] if isinstance(peers, list) else []


def sandbox_names(document: dict[str, Any]) -> list[str]:
    return [str(peer["sandbox"]) for peer in _peers(document) if "sandbox" in peer]


def agent_names(document: dict[str, Any]) -> list[str]:
    return [str(peer["agent"]) for peer in _peers(document) if "agent" in peer]
