from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from sqlmodel import Session, case, col, delete, func, or_, select

from naos_api import a2a_agents, a2a_runs, audit, browser, mcp_servers, sandboxes
from naos_api.a2a import A2aPolicyIn, A2aSandboxPeer, resolve_a2a_policy
from naos_api.browser import BrowserPolicyIn
from naos_api.errors import NotFoundError, PolicyBusyError, PolicyError, PolicyNameError
from naos_api.lifecycle import TERMINAL
from naos_api.mcp import McpPolicyIn, external_servers, resolve_mcp_policy
from naos_api.model import ModelPolicyIn, resolve_model_policy
from naos_api.models import Policy, Profile, Run, RunA2a, RunBrowser, RunPolicy, Secret
from naos_api.mounts import MountPolicyIn, resolve_mount_policy
from naos_api.network import NetworkPolicyIn, resolve_network_policy
from naos_api.shell import ShellPolicyIn, resolve_shell_policy
from naos_api.spec import PolicyKind, ProfileSpec, digest_of

ID_PREFIX = {
    PolicyKind.MOUNT: "mntpol",
    PolicyKind.NETWORK: "netpol",
    PolicyKind.SHELL: "shellpol",
    PolicyKind.MCP: "mcppol",
    PolicyKind.MODEL: "modelpol",
    PolicyKind.A2A: "a2apol",
    PolicyKind.BROWSER: "browserpol",
}


def _find(session: Session, kind: PolicyKind, digest: str) -> Policy | None:
    statement = select(Policy).where(Policy.kind == kind, Policy.digest == digest)
    return session.exec(statement).first()


# A document is one policy and carries one name; a name never moves to another policy.
def _name(session: Session, policy: Policy, name: str) -> None:
    if policy.name == name:
        return
    if policy.name is not None:
        raise PolicyNameError(
            "this document is already stored under another name", code="policy_document_named"
        )
    taken = select(Policy).where(Policy.kind == policy.kind, Policy.name == name)
    if session.exec(taken).first() is not None:
        raise PolicyNameError(f"a {policy.kind} policy named {name} already exists")
    policy.name = name
    session.add(policy)
    named = {"policy_id": policy.id, "kind": str(policy.kind), "name": name}
    audit.record(session, "policy_named", actor="operator", **named)


def _store(
    session: Session, kind: PolicyKind, document: dict[str, Any], name: str | None = None
) -> tuple[Policy, bool]:
    digest = digest_of(document)
    existing = _find(session, kind, digest)
    if existing is not None:
        if name is not None:
            _name(session, existing, name)
            session.commit()
        return existing, False

    policy = Policy(
        id=f"{ID_PREFIX[kind]}_{uuid4().hex}", kind=kind, digest=digest, document=document
    )
    session.add(policy)
    audit.record(session, "policy_created", actor="operator", policy_id=policy.id, kind=str(kind))
    if name is not None:
        _name(session, policy, name)
    try:
        session.commit()
    except Exception:
        session.rollback()
        existing = _find(session, kind, digest)
        if existing is None:
            raise
        return existing, False
    return policy, True


def create_mount_policy(
    session: Session,
    policy: MountPolicyIn,
    allowed_roots: Sequence[str],
    name: str | None = None,
) -> tuple[Policy, bool]:
    resolved = resolve_mount_policy(policy, allowed_roots)
    return _store(session, PolicyKind.MOUNT, resolved.model_dump(mode="json"), name)


def create_network_policy(
    session: Session, policy: NetworkPolicyIn, name: str | None = None
) -> tuple[Policy, bool]:
    resolved = resolve_network_policy(policy)
    return _store(session, PolicyKind.NETWORK, resolved.model_dump(mode="json"), name)


def create_shell_policy(
    session: Session, policy: ShellPolicyIn, name: str | None = None
) -> tuple[Policy, bool]:
    resolved = resolve_shell_policy(policy)
    return _store(session, PolicyKind.SHELL, resolved.model_dump(mode="json"), name)


def create_mcp_policy(
    session: Session, policy: McpPolicyIn, name: str | None = None
) -> tuple[Policy, bool]:
    document = resolve_mcp_policy(policy).model_dump(mode="json")
    mcp_servers.check_names(session, external_servers(document))
    return _store(session, PolicyKind.MCP, document, name)


def create_model_policy(
    session: Session, policy: ModelPolicyIn, name: str | None = None
) -> tuple[Policy, bool]:
    resolved = resolve_model_policy(policy)
    named = {provider.credential for provider in resolved.providers}
    known = set(session.exec(select(Secret.name).where(col(Secret.name).in_(named))).all())
    for provider in resolved.providers:
        if provider.credential not in known:
            raise PolicyError(
                f"provider {provider.name} names credential {provider.credential}, "
                "which is not a secret",
                code="credential_not_secret",
            )
    return _store(session, PolicyKind.MODEL, resolved.model_dump(mode="json"), name)


def create_a2a_policy(
    session: Session, policy: A2aPolicyIn, name: str | None = None
) -> tuple[Policy, bool]:
    resolved = resolve_a2a_policy(policy)
    for peer in resolved.peers:
        if not isinstance(peer, A2aSandboxPeer):
            continue
        if sandboxes.profile_by_name(session, peer.sandbox, lock=True) is None:
            raise PolicyError(
                f"a2a peer {peer.name} names sandbox profile {peer.sandbox}, which does not exist",
                code="sandbox_profile_not_found",
            )
    document = resolved.document()
    a2a_agents.check_agents(session, document)
    a2a_runs.check_accept(session, document)
    return _store(session, PolicyKind.A2A, document, name)


def create_browser_policy(
    session: Session, policy: BrowserPolicyIn, name: str | None = None
) -> tuple[Policy, bool]:
    browser.check_browser_policy(session, policy)
    return _store(session, PolicyKind.BROWSER, policy.model_dump(mode="json"), name)


def list_policies(
    session: Session,
    kind: PolicyKind | None = None,
    query: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> Sequence[Policy]:
    statement = select(Policy)
    if kind is not None:
        statement = statement.where(col(Policy.kind) == kind)
    if query:
        needle = query.lower()
        statement = statement.where(
            or_(
                func.lower(col(Policy.id)).contains(needle),
                func.lower(col(Policy.digest)).contains(needle),
                func.lower(col(Policy.name)).contains(needle),
            )
        )
    ordered = statement.order_by(col(Policy.created_at).desc(), col(Policy.id))
    return session.exec(ordered.limit(limit).offset(offset)).all()


def get_policy(session: Session, policy_id: str) -> Policy:
    policy = session.get(Policy, policy_id)
    if policy is None:
        raise NotFoundError(f"policy {policy_id} does not exist", code="policy_not_found")
    return policy


RUN_COLUMNS = {
    PolicyKind.MOUNT: Run.mount_policy_id,
    PolicyKind.NETWORK: Run.network_policy_id,
    PolicyKind.SHELL: Run.shell_policy_id,
    PolicyKind.MCP: Run.mcp_policy_id,
    PolicyKind.MODEL: Run.model_policy_id,
}


def held_document(session: Session, run: Run, kind: PolicyKind) -> dict[str, Any] | None:
    """The document of a kind a Run holds now: its latest change, else the policy it names."""
    if kind == PolicyKind.A2A:
        held = session.get(RunA2a, run.id)
        return held.document if held else None
    changes = select(RunPolicy).where(col(RunPolicy.run_id) == run.id, col(RunPolicy.kind) == kind)
    change = session.exec(changes.order_by(col(RunPolicy.seq).desc())).first()
    if change is not None:
        return change.document
    policy_id = getattr(run, f"{kind}_policy_id")
    policy = session.get(Policy, policy_id) if policy_id else None
    return policy.document if policy else None


@dataclass(frozen=True)
class PolicyView:
    policy: Policy
    profiles: list[str]
    runs_open: int
    runs_total: int


def names_policy(policy_id: str) -> Any:
    held = select(RunA2a.run_id).where(col(RunA2a.policy_id) == policy_id)
    browsing = select(RunBrowser.run_id).where(col(RunBrowser.policy_id) == policy_id)
    return or_(
        *(col(column) == policy_id for column in RUN_COLUMNS.values()),
        col(Run.id).in_(held),
        col(Run.id).in_(browsing),
    )


# Profile specs are JSON, so the policies they name are read in Python, not queried.
def _naming(session: Session) -> dict[str, list[Profile]]:
    naming: dict[str, list[Profile]] = {}
    for profile in session.exec(select(Profile).order_by(col(Profile.name))).all():
        for policy_id in ProfileSpec.model_validate(profile.spec).policy_refs().values():
            if policy_id is not None:
                naming.setdefault(policy_id, []).append(profile)
    return naming


def profiles_naming(session: Session, policy_id: str) -> list[Profile]:
    return _naming(session).get(policy_id, [])


def browsers_naming(session: Session, policy_id: str) -> list[Policy]:
    """The browser policies whose network is this policy."""
    statement = select(Policy).where(col(Policy.kind) == PolicyKind.BROWSER)
    return [
        policy
        for policy in session.exec(statement.order_by(col(Policy.created_at))).all()
        if browser.network_of(policy.document) == policy_id
    ]


def view_policies(session: Session, policies: Sequence[Policy]) -> list[PolicyView]:
    if not policies:
        return []
    naming = _naming(session)
    open_run = case((col(Run.status).not_in(TERMINAL), 1), else_=0)
    counts: dict[str, tuple[int, int]] = {}
    for kind, column in RUN_COLUMNS.items():
        ids = [policy.id for policy in policies if policy.kind == kind]
        if not ids:
            continue
        for policy_id, total, opened in session.exec(
            select(column, func.count(), func.sum(open_run))
            .where(col(column).in_(ids))
            .group_by(column)
        ).all():
            counts[str(policy_id)] = (int(total), int(opened or 0))
    for kind, table in ((PolicyKind.A2A, RunA2a), (PolicyKind.BROWSER, RunBrowser)):
        ids = [policy.id for policy in policies if policy.kind == kind]
        if not ids:
            continue
        for policy_id, total, opened in session.exec(
            select(col(table.policy_id), func.count(), func.sum(open_run))
            .join(Run, col(Run.id) == col(table.run_id))
            .where(col(table.policy_id).in_(ids))
            .group_by(col(table.policy_id))
        ).all():
            counts[str(policy_id)] = (int(total), int(opened or 0))
    return [
        PolicyView(
            policy=policy,
            profiles=[profile.id for profile in naming.get(policy.id, [])],
            runs_total=counts.get(policy.id, (0, 0))[0],
            runs_open=counts.get(policy.id, (0, 0))[1],
        )
        for policy in policies
    ]


def _plural(count: int, noun: str, nouns: str | None = None) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {nouns or noun + 's'}"


# Only a Run that has not finished holds its policy; a finished one keeps the bare id.
def delete_policy(session: Session, policy_id: str) -> None:
    # Held to the commit, so a profile or Run naming the policy meanwhile is seen below or waits.
    session.exec(select(Policy).where(col(Policy.id) == policy_id).with_for_update()).first()
    policy = get_policy(session, policy_id)
    parts = []
    profiles = profiles_naming(session, policy_id)
    if profiles:
        names = ", ".join(profile.name for profile in profiles)
        parts.append(f"named by {_plural(len(profiles), 'profile')}: {names}")
    named = sandboxes.profiles_naming_policy(session, policy_id)
    if named:
        names = ", ".join(profile.name for profile in named)
        parts.append(f"named by {_plural(len(named), 'sandbox profile')}: {names}")
    callers = a2a_runs.accepting(session, policy_id)
    if callers:
        names = ", ".join(policy.name or policy.id for policy in callers)
        parts.append(f"accepted by {_plural(len(callers), 'a2a policy', 'a2a policies')}: {names}")
    browsers = browsers_naming(session, policy_id)
    if browsers:
        names = ", ".join(policy.name or policy.id for policy in browsers)
        counted = _plural(len(browsers), "browser policy", "browser policies")
        parts.append(f"named by {counted}: {names}")
    holding = names_policy(policy_id), col(Run.status).not_in(TERMINAL)
    runs = session.exec(select(Run).where(*holding).order_by(col(Run.seq))).all()
    if runs:
        held = ", ".join(f"#{run.seq} ({run.status})" for run in runs)
        parts.append(f"used by {_plural(len(runs), 'unfinished run')}: {held}")
    if parts:
        raise PolicyBusyError(f"policy {policy.name or policy_id} is {' and '.join(parts)}")
    taken = select(Run.id).where(*holding)
    result = session.exec(delete(Policy).where(col(Policy.id) == policy_id, ~taken.exists()))
    if result.rowcount == 1:
        audit.record(
            session,
            "policy_deleted",
            actor="operator",
            policy_id=policy_id,
            kind=str(policy.kind),
            name=policy.name,
        )
    session.commit()
    if result.rowcount != 1:
        raise PolicyBusyError(
            f"policy {policy.name or policy_id} was taken by a run", code="policy_taken"
        )


def check_refs(session: Session, spec: ProfileSpec) -> None:
    for kind, policy_id in spec.policy_refs().items():
        if policy_id is None:
            continue
        locked = select(Policy).where(col(Policy.id) == policy_id).with_for_update(key_share=True)
        policy = session.exec(locked).first()
        if policy is None or policy.kind != kind:
            raise PolicyError(f"{kind} policy {policy_id} does not exist", code="policy_not_found")
