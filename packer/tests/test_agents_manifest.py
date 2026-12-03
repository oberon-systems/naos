"""The agents the image build installs and states in its manifest."""

import json
import re
from pathlib import Path
from typing import get_args

from naos_api.images.agents import Manifest
from naos_api.spec import Harness

ROOT = Path(__file__).parents[2]
AGENTS = json.loads((ROOT / "packer" / "agents" / "agents.json").read_text())


def test_the_build_states_every_agent_a_run_can_choose() -> None:
    names = [agent["name"] for agent in AGENTS]

    assert sorted(names) == sorted(get_args(Harness))
    Manifest.model_validate({"sha256": "a" * 64, "agents": AGENTS})


def test_the_runner_knows_the_same_agents() -> None:
    source = (ROOT / "packages/runner/src/libs/runtime/mod.rs").read_text()
    listed = re.search(r"const HARNESSES: &\[&str\] = &\[([^\]]*)\]", source)

    assert listed is not None
    assert sorted(re.findall(r'"([a-z]+)"', listed.group(1))) == sorted(get_args(Harness))
