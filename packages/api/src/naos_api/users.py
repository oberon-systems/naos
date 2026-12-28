import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlmodel import Session, col, delete, select

from naos_api import audit, credentials
from naos_api.errors import (
    BuiltinGroupError,
    GroupNameTakenError,
    LastAdminError,
    NotFoundError,
    OwnAccountError,
    PasswordTooShortError,
    PasswordUnchangedError,
    PasswordWrongError,
    PolicyError,
    UserNameTakenError,
)
from naos_api.features import EVERY, Feature
from naos_api.models import (
    AuditEventUser,
    ConsoleTicket,
    Group,
    GroupFeature,
    GroupMember,
    OperatorCredential,
    User,
    UserPassword,
)

ADMIN = "admin"
ADMINS = "admins"
PASSWORD_MIN = 12
NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")

# Every table that names a user or a group by a plain column; a delete walks them.
USER_DEPENDENTS: tuple[tuple[type[Any], str], ...] = (
    (UserPassword, "user_id"),
    (GroupMember, "user_id"),
    (OperatorCredential, "id"),
    (ConsoleTicket, "user_id"),
)
GROUP_DEPENDENTS: tuple[tuple[type[Any], str], ...] = (
    (GroupFeature, "group_id"),
    (GroupMember, "group_id"),
)
# Kept after a delete: the audit names who acted as they were named then.
HISTORY: tuple[tuple[type[Any], str], ...] = ((AuditEventUser, "user_id"),)

_hasher = PasswordHasher()


@dataclass(frozen=True)
class Principal:
    user_id: str
    name: str
    features: frozenset[str]
    must_change: bool

    @property
    def who(self) -> audit.Who:
        return audit.Who(self.user_id, self.name)


def new_user_id() -> str:
    return f"usr_{secrets.token_hex(16)}"


def new_group_id() -> str:
    return f"grp_{secrets.token_hex(16)}"


# Hashed once per process: the first admin's password is the same everywhere until changed.
@cache
def _initial_hash() -> str:
    return str(_hasher.hash(ADMIN))


# An unknown name is checked against this, so the answer takes as long as for a known one.
@cache
def _decoy() -> str:
    return str(_hasher.hash(secrets.token_hex(16)))


def _matches(stored: str, password: str) -> bool:
    try:
        return bool(_hasher.verify(stored, password))
    except (VerificationError, InvalidHashError):
        return False


def bootstrap(session: Session, now: int) -> None:
    """Creates admin/admin, who must change the password, and the admins group, once."""
    if session.exec(select(User.id).limit(1)).first() is not None:
        return
    user_id, group_id = new_user_id(), new_group_id()
    session.add(User(id=user_id, name=ADMIN, created_at=now))
    session.add(
        UserPassword(user_id=user_id, hash=_initial_hash(), must_change=True, changed_at=now)
    )
    session.add(Group(id=group_id, name=ADMINS, builtin=True, created_at=now))
    session.add(GroupMember(group_id=group_id, user_id=user_id))
    audit.record(session, "user_created", actor="system", user_id=user_id, name=ADMIN)
    audit.record(
        session,
        "group_created",
        actor="system",
        group_id=group_id,
        name=ADMINS,
        features=sorted(EVERY),
    )
    session.commit()


def by_name(session: Session, name: str) -> User | None:
    return session.exec(select(User).where(col(User.name) == name)).first()


def principal_of(session: Session, user_id: str) -> Principal | None:
    user = session.get(User, user_id)
    if user is None or user.disabled_at is not None:
        return None
    stored = session.get(UserPassword, user_id)
    groups = session.exec(
        select(Group)
        .join(GroupMember, col(GroupMember.group_id) == col(Group.id))
        .where(col(GroupMember.user_id) == user_id)
    ).all()
    features: frozenset[str]
    if any(group.builtin for group in groups):
        features = EVERY
    else:
        ids = [group.id for group in groups]
        rows = session.exec(
            select(GroupFeature.feature).where(col(GroupFeature.group_id).in_(ids))
        ).all()
        features = frozenset(rows) & EVERY
    return Principal(
        user_id=user.id,
        name=user.name,
        features=features,
        must_change=stored is not None and stored.must_change,
    )


def authenticate(session: Session, name: str, password: str) -> User | None:
    user = by_name(session, name)
    stored = None if user is None else session.get(UserPassword, user.id)
    if user is None or stored is None:
        _matches(_decoy(), password)
        return None
    if not _matches(stored.hash, password) or user.disabled_at is not None:
        return None
    if _hasher.check_needs_rehash(stored.hash):
        stored.hash = _hasher.hash(password)
        session.add(stored)
    return user


def change_password(
    session: Session, principal: Principal, current: str, new: str, now: int
) -> None:
    stored = session.get(UserPassword, principal.user_id)
    if stored is None or not _matches(stored.hash, current):
        raise PasswordWrongError("the current password does not match")
    if len(new) < PASSWORD_MIN:
        raise PasswordTooShortError(f"a password has at least {PASSWORD_MIN} characters")
    if new == current:
        raise PasswordUnchangedError("the new password is the current one")
    stored.hash = _hasher.hash(new)
    stored.must_change = False
    stored.changed_at = now
    session.add(stored)
    credentials.bump(session, principal.user_id, now)
    audit.record(session, "user_password_changed", actor="operator")


@dataclass(frozen=True)
class Member:
    id: str
    name: str


@dataclass(frozen=True)
class UserView:
    id: str
    name: str
    created_at: int
    disabled_at: int | None
    must_change: bool
    password_changed_at: int | None
    groups: list[Member]


@dataclass(frozen=True)
class GroupView:
    id: str
    name: str
    builtin: bool
    created_at: int
    features: list[str]
    members: list[Member]


def _named(name: str) -> str:
    if NAME.fullmatch(name) is None:
        raise PolicyError(
            "a name is 1-64 lowercase letters, digits, dots, dashes or underscores",
            code="name_invalid",
        )
    return name


def _hashed(password: str) -> str:
    if len(password) < PASSWORD_MIN:
        raise PasswordTooShortError(f"a password has at least {PASSWORD_MIN} characters")
    return str(_hasher.hash(password))


def get_user(session: Session, user_id: str, *, lock: bool = False) -> User:
    query = select(User).where(col(User.id) == user_id)
    user = session.exec(query.with_for_update(key_share=True) if lock else query).first()
    if user is None:
        raise NotFoundError(f"user {user_id} does not exist", code="user_not_found")
    return user


def get_group(session: Session, group_id: str, *, lock: bool = False) -> Group:
    query = select(Group).where(col(Group.id) == group_id)
    group = session.exec(query.with_for_update(key_share=True) if lock else query).first()
    if group is None:
        raise NotFoundError(f"group {group_id} does not exist", code="group_not_found")
    return group


def _members(session: Session, group_ids: Iterable[str]) -> dict[str, list[Member]]:
    rows = session.exec(
        select(GroupMember.group_id, User.id, User.name)
        .join(User, col(User.id) == col(GroupMember.user_id))
        .where(col(GroupMember.group_id).in_(list(group_ids)))
        .order_by(col(User.name))
    ).all()
    found: dict[str, list[Member]] = {}
    for group_id, user_id, name in rows:
        found.setdefault(group_id, []).append(Member(user_id, name))
    return found


def users_view(session: Session, user_id: str | None = None) -> list[UserView]:
    query = select(User).order_by(col(User.name))
    if user_id is not None:
        query = query.where(col(User.id) == user_id)
    found = session.exec(query).all()
    ids = [user.id for user in found]
    passwords = {
        row.user_id: row
        for row in session.exec(select(UserPassword).where(col(UserPassword.user_id).in_(ids)))
    }
    rows = session.exec(
        select(GroupMember.user_id, Group.id, Group.name)
        .join(Group, col(Group.id) == col(GroupMember.group_id))
        .where(col(GroupMember.user_id).in_(ids))
        .order_by(col(Group.name))
    ).all()
    groups: dict[str, list[Member]] = {}
    for member, group_id, name in rows:
        groups.setdefault(member, []).append(Member(group_id, name))
    return [
        UserView(
            id=user.id,
            name=user.name,
            created_at=user.created_at,
            disabled_at=user.disabled_at,
            must_change=user.id in passwords and passwords[user.id].must_change,
            password_changed_at=passwords[user.id].changed_at if user.id in passwords else None,
            groups=groups.get(user.id, []),
        )
        for user in found
    ]


def groups_view(session: Session, group_id: str | None = None) -> list[GroupView]:
    query = select(Group).order_by(col(Group.name))
    if group_id is not None:
        query = query.where(col(Group.id) == group_id)
    found = session.exec(query).all()
    ids = [group.id for group in found]
    features: dict[str, list[str]] = {}
    for row in session.exec(select(GroupFeature).where(col(GroupFeature.group_id).in_(ids))):
        features.setdefault(row.group_id, []).append(row.feature)
    members = _members(session, ids)
    return [
        GroupView(
            id=group.id,
            name=group.name,
            builtin=group.builtin,
            created_at=group.created_at,
            features=sorted(EVERY) if group.builtin else sorted(features.get(group.id, [])),
            members=members.get(group.id, []),
        )
        for group in found
    ]


def create_user(session: Session, name: str, password: str, now: int) -> str:
    _named(name)
    if by_name(session, name) is not None:
        raise UserNameTakenError(f"a user is already named {name}")
    hashed, user_id = _hashed(password), new_user_id()
    session.add(User(id=user_id, name=name, created_at=now))
    session.add(UserPassword(user_id=user_id, hash=hashed, must_change=True, changed_at=now))
    audit.record(session, "user_created", actor="operator", user_id=user_id, name=name)
    session.commit()
    return user_id


def rename_user(session: Session, user_id: str, name: str) -> None:
    user = get_user(session, user_id)
    _named(name)
    other = by_name(session, name)
    if other is not None and other.id != user_id:
        raise UserNameTakenError(f"a user is already named {name}")
    if user.name == name:
        return
    audit.record(
        session,
        "user_renamed",
        actor="operator",
        user_id=user_id,
        **{"from": user.name, "to": name},
    )
    user.name = name
    session.add(user)
    session.commit()


def _enabled_admins(session: Session) -> set[str]:
    rows = session.exec(
        select(GroupMember.user_id)
        .join(Group, col(Group.id) == col(GroupMember.group_id))
        .join(User, col(User.id) == col(GroupMember.user_id))
        .where(col(Group.builtin), col(User.disabled_at).is_(None))
    ).all()
    return set(rows)


# The admins group is locked first, so two admins cannot take each other out at once.
def _keep_an_admin(session: Session, user_id: str) -> None:
    session.exec(select(Group).where(col(Group.builtin)).with_for_update()).all()
    if _enabled_admins(session) == {user_id}:
        raise LastAdminError("the last enabled admin stays")


def _not_own(actor: Principal, user_id: str) -> None:
    if actor.user_id == user_id:
        raise OwnAccountError("an admin cannot do this to their own account")


def delete_user(session: Session, actor: Principal, user_id: str) -> None:
    user = get_user(session, user_id)
    _not_own(actor, user_id)
    _keep_an_admin(session, user_id)
    session.exec(delete(User).where(col(User.id) == user_id))
    for model, column in USER_DEPENDENTS:
        session.exec(delete(model).where(col(getattr(model, column)) == user_id))
    audit.record(session, "user_deleted", actor="operator", user_id=user_id, name=user.name)
    session.commit()


def reset_password(
    session: Session, user_id: str, password: str, now: int, actor: audit.Actor = "operator"
) -> None:
    user = get_user(session, user_id)
    hashed = _hashed(password)
    stored = session.get(UserPassword, user_id) or UserPassword(
        user_id=user_id, hash=hashed, must_change=True, changed_at=now
    )
    stored.hash, stored.must_change, stored.changed_at = hashed, True, now
    session.add(stored)
    credentials.bump(session, user_id, now)
    audit.record(session, "user_password_reset", actor=actor, user_id=user_id, name=user.name)
    session.commit()


def disable_user(session: Session, actor: Principal, user_id: str, now: int) -> None:
    user = get_user(session, user_id)
    _not_own(actor, user_id)
    if user.disabled_at is not None:
        return
    _keep_an_admin(session, user_id)
    user.disabled_at = now
    session.add(user)
    credentials.bump(session, user_id, now)
    audit.record(session, "user_disabled", actor="operator", user_id=user_id, name=user.name)
    session.commit()


def enable_user(session: Session, user_id: str) -> None:
    user = get_user(session, user_id)
    if user.disabled_at is None:
        return
    user.disabled_at = None
    session.add(user)
    audit.record(session, "user_enabled", actor="operator", user_id=user_id, name=user.name)
    session.commit()


def _group_name_free(session: Session, name: str, group_id: str | None) -> None:
    _named(name)
    other = session.exec(select(Group).where(col(Group.name) == name)).first()
    if other is not None and other.id != group_id:
        raise GroupNameTakenError(f"a group is already named {name}")


def create_group(session: Session, name: str, features: list[Feature], now: int) -> str:
    _group_name_free(session, name, None)
    group_id = new_group_id()
    chosen = sorted(set(features))
    session.add(Group(id=group_id, name=name, builtin=False, created_at=now))
    for feature in chosen:
        session.add(GroupFeature(group_id=group_id, feature=feature))
    audit.record(
        session, "group_created", actor="operator", group_id=group_id, name=name, features=chosen
    )
    session.commit()
    return group_id


def change_group(
    session: Session, group_id: str, name: str | None, features: list[Feature] | None
) -> None:
    group = get_group(session, group_id)
    if group.builtin:
        raise BuiltinGroupError("the admins group keeps its name and every feature")
    renamed_from = None
    if name is not None and name != group.name:
        _group_name_free(session, name, group_id)
        renamed_from, group.name = group.name, name
        session.add(group)
    chosen = None if features is None else sorted(set(features))
    if chosen is not None:
        session.exec(delete(GroupFeature).where(col(GroupFeature.group_id) == group_id))
        for feature in chosen:
            session.add(GroupFeature(group_id=group_id, feature=feature))
    audit.record(
        session,
        "group_changed",
        actor="operator",
        group_id=group_id,
        name=group.name,
        features=chosen,
        **{"from": renamed_from},
    )
    session.commit()


def delete_group(session: Session, group_id: str) -> None:
    group = get_group(session, group_id)
    if group.builtin:
        raise BuiltinGroupError("the admins group cannot be deleted")
    session.exec(delete(Group).where(col(Group.id) == group_id))
    for model, column in GROUP_DEPENDENTS:
        session.exec(delete(model).where(col(getattr(model, column)) == group_id))
    audit.record(session, "group_deleted", actor="operator", group_id=group_id, name=group.name)
    session.commit()


def add_member(session: Session, group_id: str, user_id: str) -> None:
    group = get_group(session, group_id, lock=True)
    user = get_user(session, user_id, lock=True)
    if session.get(GroupMember, (group_id, user_id)) is not None:
        return
    session.add(GroupMember(group_id=group_id, user_id=user_id))
    audit.record(
        session,
        "group_member_added",
        actor="operator",
        group_id=group_id,
        group=group.name,
        user_id=user_id,
        user=user.name,
    )
    session.commit()


def remove_member(session: Session, group_id: str, user_id: str) -> None:
    group = get_group(session, group_id)
    user = get_user(session, user_id)
    if session.get(GroupMember, (group_id, user_id)) is None:
        return
    if group.builtin:
        _keep_an_admin(session, user_id)
    session.exec(
        delete(GroupMember).where(
            col(GroupMember.group_id) == group_id, col(GroupMember.user_id) == user_id
        )
    )
    audit.record(
        session,
        "group_member_removed",
        actor="operator",
        group_id=group_id,
        group=group.name,
        user_id=user_id,
        user=user.name,
    )
    session.commit()
