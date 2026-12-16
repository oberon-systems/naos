from typing import Annotated, Any

from pydantic import Field, StrictInt
from sqlmodel import Session, col, select

from naos_api.errors import PolicyError
from naos_api.images.agents import SANDBOX
from naos_api.images.service import check_image, check_tagged, consoles_of
from naos_api.models import Policy
from naos_api.spec import ImageRef, PolicyKind, PolicyRef, RuntimeSpec, StrictModel

KIB = 1024


class BrowserLimits(StrictModel):
    call_timeout_seconds: Annotated[StrictInt, Field(ge=1, le=300)] = 30
    snapshot_bytes: Annotated[StrictInt, Field(ge=4 * KIB, le=1024 * KIB)] = 256 * KIB
    screenshot_bytes: Annotated[StrictInt, Field(ge=16 * KIB, le=2048 * KIB)] = 512 * KIB


# Without a network policy the browser reaches no host at all.
class BrowserPolicyIn(StrictModel):
    image: ImageRef
    runtime: RuntimeSpec
    network: PolicyRef = PolicyRef()
    limits: BrowserLimits = BrowserLimits()


def check_browser_policy(session: Session, policy: BrowserPolicyIn) -> None:
    check_image(session, policy.image)
    check_tagged(session, policy.image.id, SANDBOX, "browser_image_not_sandbox")
    if policy.network.policy is None:
        return
    locked = (
        select(Policy)
        .where(col(Policy.id) == policy.network.policy)
        .with_for_update(key_share=True)
    )
    network = session.exec(locked).first()
    if network is None or network.kind != PolicyKind.NETWORK:
        raise PolicyError(
            f"network policy {policy.network.policy} does not exist", code="policy_not_found"
        )


def network_of(document: dict[str, Any]) -> str | None:
    network = document.get("network")
    policy = network.get("policy") if isinstance(network, dict) else None
    return policy if isinstance(policy, str) else None


def snapshot(session: Session, policy: Policy) -> dict[str, Any]:
    """The browser policy as a Run takes it: its image and network policy resolved."""
    spec = BrowserPolicyIn.model_validate(policy.document)
    image = check_image(session, spec.image)
    check_tagged(session, image.id, SANDBOX, "browser_image_not_sandbox")
    network = session.get(Policy, spec.network.policy) if spec.network.policy else None
    return {
        "policy_id": policy.id,
        "image": {
            "id": image.id,
            "digest": image.digest,
            "url": image.url,
            "console": consoles_of(session, [image.id])[image.id],
        },
        "runtime": spec.runtime.model_dump(mode="json"),
        "network": network.document if network else None,
        "limits": spec.limits.model_dump(mode="json"),
    }
