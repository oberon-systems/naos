from typing import Any

import pytest
from pydantic import ValidationError

from naos_api.spec import PolicyKind, ProfileSpec, RunSpec, digest_of


def test_minimal_spec_grants_no_policies(spec_body: dict[str, Any]) -> None:
    minimal = {key: value for key, value in spec_body.items() if key != "model"}
    spec = RunSpec.model_validate(minimal)

    assert spec.merge.policy == "ask"
    assert set(spec.policy_refs()) == set(PolicyKind)
    assert all(ref is None for ref in spec.policy_refs().values())


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("status",), "STARTED"),
        (("runtime", "gpu"), 1),
        (("runtime", "cpu"), 0),
        (("runtime", "cpu"), 65),
        (("runtime", "cpu"), "4"),
        (("runtime", "cpu"), True),
        (("runtime", "memory_mib"), 128),
        (("runtime", "disk_gib"), 0),
        (("timeout",), 10),
        (("timeout",), 86401),
        (("image", "digest"), "sha256:xyz"),
        (("image", "digest"), "md5:" + "a" * 32),
        (("image", "id"), "../alpha"),
        (("merge",), {"policy": "auto"}),
        (("mounts",), {"policy": "../../etc"}),
        (("network",), {"policy": "netpol_1", "allow": ["*"]}),
        (("harness",), "kiro"),
        (("harness",), "Claude"),
        (("harness",), "claude; id"),
        (("harness",), ""),
        (("harness",), None),
    ],
)
def test_invalid_spec_is_rejected(
    spec_body: dict[str, Any], path: tuple[str, ...], value: object
) -> None:
    target = spec_body
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value

    with pytest.raises(ValidationError):
        RunSpec.model_validate(spec_body)


def test_digest_is_independent_of_key_order() -> None:
    assert digest_of({"a": 1, "b": {"c": 2, "d": 3}}) == digest_of({"b": {"d": 3, "c": 2}, "a": 1})
    assert digest_of({"a": 1}) != digest_of({"a": 2})


# What the release before the harness stored: these digests must never move.
PLAIN = {
    "runtime": {"cpu": 2, "memory_mib": 2048, "disk_gib": 10},
    "model": {"policy": "modelpol_" + "c" * 32},
    "timeout": 3600,
}
IMAGE = {"image": {"id": "image_alpha", "digest": "sha256:" + "a" * 64}}
PROFILE_DIGEST = "3dafc77197f3e6edcfd761158f855cee0f0b74b0bcd493456a4c35b0c1adea45"
RUN_DIGEST = "35080d72a3a22c2ee5a8bf3a23b7617dff960c5e7cd638540ce2c22d69e1abc3"


@pytest.mark.parametrize("chosen", [{}, {"harness": "goose"}])
def test_goose_keeps_the_digests_of_specs_without_a_harness(chosen: dict[str, str]) -> None:
    profile = ProfileSpec.model_validate(PLAIN | chosen)
    run = RunSpec.model_validate(PLAIN | IMAGE | chosen)

    assert profile.harness == run.harness == "goose"
    assert digest_of(profile.model_dump(mode="json")) == PROFILE_DIGEST
    assert digest_of(run.model_dump(mode="json")) == RUN_DIGEST


@pytest.mark.parametrize("harness", ["claude", "gemini", "opencode", "pi", "codex", "kimi"])
def test_another_harness_is_part_of_the_spec_and_its_digest(harness: str) -> None:
    document = RunSpec.model_validate(PLAIN | IMAGE | {"harness": harness}).model_dump(mode="json")

    assert document["harness"] == harness
    assert RunSpec.model_validate(document).harness == harness
    assert digest_of(document) != RUN_DIGEST
