"""The agents an image carries: what its build manifest states, kept once with the image."""

from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, field_validator, model_validator

from naos_api.model import Dialect
from naos_api.spec import Harness, StrictModel

Title = Annotated[str, Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z ._+-]{0,63}$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
# The guest tty the runner wires to the interactive console; older images state none.
Console = Literal["ttyS0", "hvc0"]
DEFAULT_CONSOLE: Console = "ttyS0"
Tag = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
AGENT = "agent"
SANDBOX = "sandbox"
DEFAULT_TAGS = (AGENT,)


class HarnessSpec(StrictModel):
    title: Title
    # The dialects of the providers whose models the agent can start on.
    apis: Annotated[list[Dialect], Field(min_length=1, max_length=3)]
    subscription: StrictBool = False

    @field_validator("apis")
    @classmethod
    def _once(cls, apis: list[Dialect]) -> list[Dialect]:
        if len(set(apis)) != len(apis):
            raise ValueError("an agent names an api twice")
        return sorted(apis)


class Agent(HarnessSpec):
    name: Harness


class Manifest(StrictModel):
    """The file the image build writes next to the qcow2."""

    sha256: Sha256
    console: Console = DEFAULT_CONSOLE
    # The guest freezes its workspace disk on the control port, so a Run on it can checkpoint.
    checkpoint: StrictBool = False
    tags: Annotated[list[Tag], Field(min_length=1, max_length=8)] = list(DEFAULT_TAGS)
    agents: Annotated[list[Agent], Field(max_length=16)] = []

    @model_validator(mode="after")
    def _named_once(self) -> Self:
        names = [agent.name for agent in self.agents]
        if len(set(names)) != len(names):
            raise ValueError("the manifest names an agent twice")
        if len(set(self.tags)) != len(self.tags):
            raise ValueError("the manifest names a tag twice")
        if AGENT in self.tags and not self.agents:
            raise ValueError("an agent image states at least one agent")
        return self

    def sorted_tags(self) -> list[str]:
        return sorted(self.tags)

    def sorted_agents(self) -> list[Agent]:
        return sorted(self.agents, key=lambda agent: agent.name)
