import secrets
from dataclasses import dataclass
from functools import cache

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlmodel import Session, col, select

from naos_api import audit, credentials
from naos_api.errors import PasswordTooShortError, PasswordUnchangedError, PasswordWrongError
from naos_api.features import EVERY
from naos_api.models import Group, GroupFeature, GroupMember, User, UserPassword

ADMIN = "admin"
ADMINS = "admins"
PASSWORD_MIN = 12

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
    audit.record(session, "group_created", actor="system", group_id=group_id, name=ADMINS)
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
