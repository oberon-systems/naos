from typing import Annotated, Literal

from pydantic import Field, StrictInt

from naos_api.errors import PolicyError
from naos_api.spec import PolicyName, StrictModel

Skill = Literal["exec", "read_file", "http", "reset"]
SKILLS: tuple[Skill, ...] = ("exec", "read_file", "http", "reset")
PeerName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
MaxTasks = Annotated[StrictInt, Field(ge=1, le=16)]


class A2aPeerIn(StrictModel):
    name: PeerName = "sandbox"
    sandbox: PolicyName
    skills: Annotated[list[Skill], Field(max_length=len(SKILLS))] = list(SKILLS)


# One peer for now: a Run holds at most one sandbox.
class A2aPolicyIn(StrictModel):
    peers: Annotated[list[A2aPeerIn], Field(min_length=1, max_length=1)]
    max_tasks: MaxTasks = 4


class A2aPeer(StrictModel):
    name: str
    sandbox: str
    skills: list[Skill]


class A2aPolicy(StrictModel):
    peers: list[A2aPeer]
    max_tasks: int


def resolve_a2a_policy(policy: A2aPolicyIn) -> A2aPolicy:
    peers = []
    for peer in policy.peers:
        if not peer.skills:
            raise PolicyError(f"a2a peer {peer.name} grants no skill", code="a2a_peer_no_skill")
        if len(set(peer.skills)) != len(peer.skills):
            raise PolicyError(f"a2a peer {peer.name} repeats a skill", code="a2a_skill_repeated")
        # Ordered by SKILLS so documents granting the same set share one digest.
        skills = [skill for skill in SKILLS if skill in peer.skills]
        peers.append(A2aPeer(name=peer.name, sandbox=peer.sandbox, skills=skills))
    return A2aPolicy(peers=peers, max_tasks=policy.max_tasks)


def sandbox_names(document: dict[str, object]) -> list[str]:
    peers = document.get("peers")
    if not isinstance(peers, list):
        return []
    return [str(peer["sandbox"]) for peer in peers if isinstance(peer, dict)]
