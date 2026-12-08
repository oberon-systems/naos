from typing import Annotated

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from naos_api import users
from naos_api.auth import Requires
from naos_api.clock import NowDep
from naos_api.features import Feature
from naos_api.routes.deps import SessionDep
from naos_api.users import GroupView, Principal, UserView

_manage = Requires(Feature.USERS_MANAGE)
ManagerDep = Annotated[Principal, Depends(_manage)]
router = APIRouter(tags=["users"], dependencies=[Depends(_manage)])

Name = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
# argon2 hashes all it is given, so the bound keeps a request cheap.
Password = Annotated[str, Field(min_length=1, max_length=1024)]


class MemberRead(BaseModel):
    id: str
    name: str


class UserRead(BaseModel):
    id: str
    name: str
    created_at: int
    disabled_at: int | None
    must_change: bool
    password_changed_at: int | None
    groups: list[MemberRead]

    @classmethod
    def of(cls, view: UserView) -> "UserRead":
        groups = [MemberRead(id=group.id, name=group.name) for group in view.groups]
        return cls(
            id=view.id,
            name=view.name,
            created_at=view.created_at,
            disabled_at=view.disabled_at,
            must_change=view.must_change,
            password_changed_at=view.password_changed_at,
            groups=groups,
        )


class GroupRead(BaseModel):
    id: str
    name: str
    builtin: bool
    created_at: int
    features: list[str]
    members: list[MemberRead]

    @classmethod
    def of(cls, view: GroupView) -> "GroupRead":
        members = [MemberRead(id=member.id, name=member.name) for member in view.members]
        return cls(
            id=view.id,
            name=view.name,
            builtin=view.builtin,
            created_at=view.created_at,
            features=view.features,
            members=members,
        )


class UserIn(BaseModel):
    name: Name
    password: Password


class RenameIn(BaseModel):
    name: Name


class ResetIn(BaseModel):
    password: Password


class GroupIn(BaseModel):
    name: Name
    features: list[Feature] = []


class GroupChange(BaseModel):
    name: Name | None = None
    features: list[Feature] | None = None


def _user(session: SessionDep, user_id: str) -> UserRead:
    users.get_user(session, user_id)
    return UserRead.of(users.users_view(session, user_id)[0])


def _group(session: SessionDep, group_id: str) -> GroupRead:
    users.get_group(session, group_id)
    return GroupRead.of(users.groups_view(session, group_id)[0])


@router.get("/features")
def list_features() -> list[str]:
    return [str(feature) for feature in Feature]


@router.get("/users")
def list_users(session: SessionDep) -> list[UserRead]:
    return [UserRead.of(view) for view in users.users_view(session)]


@router.post("/users", status_code=201)
def create_user(body: UserIn, session: SessionDep, now: NowDep) -> UserRead:
    user_id = users.create_user(session, body.name, body.password, now)
    return _user(session, user_id)


@router.get("/users/{user_id}")
def get_user(user_id: str, session: SessionDep) -> UserRead:
    return _user(session, user_id)


@router.patch("/users/{user_id}")
def rename_user(user_id: str, body: RenameIn, session: SessionDep) -> UserRead:
    users.rename_user(session, user_id, body.name)
    return _user(session, user_id)


@router.delete("/users/{user_id}", status_code=204)
def delete_user(user_id: str, session: SessionDep, actor: ManagerDep) -> Response:
    users.delete_user(session, actor, user_id)
    return Response(status_code=204)


# The password given is temporary: the user changes it at the next login.
@router.post("/users/{user_id}/password")
def reset_password(user_id: str, body: ResetIn, session: SessionDep, now: NowDep) -> UserRead:
    users.reset_password(session, user_id, body.password, now)
    return _user(session, user_id)


@router.post("/users/{user_id}/disable")
def disable_user(user_id: str, session: SessionDep, now: NowDep, actor: ManagerDep) -> UserRead:
    users.disable_user(session, actor, user_id, now)
    return _user(session, user_id)


@router.post("/users/{user_id}/enable")
def enable_user(user_id: str, session: SessionDep) -> UserRead:
    users.enable_user(session, user_id)
    return _user(session, user_id)


@router.get("/groups")
def list_groups(session: SessionDep) -> list[GroupRead]:
    return [GroupRead.of(view) for view in users.groups_view(session)]


@router.post("/groups", status_code=201)
def create_group(body: GroupIn, session: SessionDep, now: NowDep) -> GroupRead:
    group_id = users.create_group(session, body.name, body.features, now)
    return _group(session, group_id)


@router.get("/groups/{group_id}")
def get_group(group_id: str, session: SessionDep) -> GroupRead:
    return _group(session, group_id)


@router.patch("/groups/{group_id}")
def change_group(group_id: str, body: GroupChange, session: SessionDep) -> GroupRead:
    users.change_group(session, group_id, body.name, body.features)
    return _group(session, group_id)


@router.delete("/groups/{group_id}", status_code=204)
def delete_group(group_id: str, session: SessionDep) -> Response:
    users.delete_group(session, group_id)
    return Response(status_code=204)


@router.put("/groups/{group_id}/members/{user_id}")
def add_member(group_id: str, user_id: str, session: SessionDep) -> GroupRead:
    users.add_member(session, group_id, user_id)
    return _group(session, group_id)


@router.delete("/groups/{group_id}/members/{user_id}")
def remove_member(group_id: str, user_id: str, session: SessionDep) -> GroupRead:
    users.remove_member(session, group_id, user_id)
    return _group(session, group_id)
