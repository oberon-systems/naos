from collections.abc import Iterator
from typing import Any, cast

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from sqlmodel import Session, SQLModel, select
from starlette.websockets import WebSocketDisconnect

from naos_api import audit, users
from naos_api.app import create_app
from naos_api.auth import (
    Requires,
    RequiresConnection,
    require_operator_connection,
    require_principal,
)
from naos_api.features import EVERY, Feature
from naos_api.models import (
    AuditEvent,
    AuditEventUser,
    Group,
    GroupFeature,
    GroupMember,
    OperatorCredential,
    User,
    UserPassword,
)
from naos_api.users import Principal

CHOSEN = "beta-chosen-00001"


def _engine(client: TestClient) -> Any:
    return cast(FastAPI, client.app).state.db.engine


def _admin(client: TestClient) -> User:
    with Session(_engine(client)) as session:
        return session.exec(select(User).where(User.name == "admin")).one()


def _act_as(client: TestClient, principal: Principal) -> None:
    async def override() -> Principal:
        audit.acting.set(principal.who)
        return principal

    cast(FastAPI, client.app).dependency_overrides[require_principal] = override


def _as_admin(client: TestClient) -> Principal:
    admin = _admin(client)
    principal = Principal(admin.id, admin.name, EVERY, False)
    _act_as(client, principal)
    return principal


def _user(client: TestClient, name: str = "beta") -> dict[str, Any]:
    answer = client.post("/api/v1/users", json={"name": name, "password": CHOSEN})
    assert answer.status_code == 201, answer.text
    body: dict[str, Any] = answer.json()
    return body


def _group(client: TestClient, name: str = "builders", features: list[str] | None = None) -> str:
    body = {"name": name, "features": features or ["images.write"]}
    answer = client.post("/api/v1/groups", json=body)
    assert answer.status_code == 201, answer.text
    group_id: str = answer.json()["id"]
    return group_id


def _admins_id(client: TestClient) -> str:
    with Session(_engine(client)) as session:
        return session.exec(select(Group).where(Group.builtin)).one().id


@pytest.fixture
def admin_client(client: TestClient) -> Iterator[TestClient]:
    _as_admin(client)
    yield client


def test_a_new_user_must_change_the_password_given(admin_client: TestClient) -> None:
    created = _user(admin_client)

    assert created["name"] == "beta"
    assert created["must_change"] is True
    assert created["password_changed_at"] == created["created_at"]
    assert created["groups"] == []
    assert [row["name"] for row in admin_client.get("/api/v1/users").json()] == ["admin", "beta"]


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ({"name": "admin", "password": CHOSEN}, 409, "user_name_taken"),
        ({"name": "beta", "password": "short"}, 422, "password_too_short"),
        ({"name": "Beta", "password": CHOSEN}, 422, None),
        ({"name": "-beta", "password": CHOSEN}, 422, None),
    ],
)
def test_a_user_is_refused_a_taken_or_bad_name_or_a_short_password(
    admin_client: TestClient, body: dict[str, str], status: int, code: str | None
) -> None:
    answer = admin_client.post("/api/v1/users", json=body)

    assert answer.status_code == status
    if code is not None:
        assert answer.json()["error"] == code


def test_a_rename_keeps_the_id_and_the_audit_keeps_the_old_name(
    admin_client: TestClient,
) -> None:
    user_id = _user(admin_client)["id"]
    renamed = admin_client.patch(f"/api/v1/users/{user_id}", json={"name": "gamma"})
    taken = admin_client.patch(f"/api/v1/users/{user_id}", json={"name": "admin"})
    with Session(_engine(admin_client)) as session:
        event = session.exec(select(AuditEvent).where(AuditEvent.event == "user_renamed")).one()

    assert renamed.json()["id"] == user_id
    assert renamed.json()["name"] == "gamma"
    assert taken.status_code == 409
    assert event.data == {"user_id": user_id, "from": "beta", "to": "gamma"}


def test_a_reset_password_must_be_changed_and_ends_the_users_credentials(
    admin_client: TestClient,
) -> None:
    user_id = _user(admin_client)["id"]
    with Session(_engine(admin_client)) as session:
        stored = session.get(UserPassword, user_id)
        assert stored is not None
        stored.must_change = False
        session.add(stored)
        session.commit()

    reset = admin_client.post(f"/api/v1/users/{user_id}/password", json={"password": CHOSEN})
    with Session(_engine(admin_client)) as session:
        generation = session.get(OperatorCredential, user_id)

    assert reset.json()["must_change"] is True
    assert generation is not None and generation.generation == 1


def test_the_last_enabled_admin_stays(admin_client: TestClient) -> None:
    admin = _as_admin(admin_client)
    beta = _user(admin_client)["id"]
    admins = _admins_id(admin_client)
    _act_as(admin_client, Principal(beta, "beta", EVERY, False))

    for answer in (
        admin_client.post(f"/api/v1/users/{admin.user_id}/disable"),
        admin_client.delete(f"/api/v1/users/{admin.user_id}"),
        admin_client.delete(f"/api/v1/groups/{admins}/members/{admin.user_id}"),
    ):
        assert answer.status_code == 409, answer.text
        assert answer.json()["error"] == "last_admin"

    assert admin_client.put(f"/api/v1/groups/{admins}/members/{beta}").status_code == 200
    assert admin_client.post(f"/api/v1/users/{admin.user_id}/disable").status_code == 200
    _act_as(admin_client, Principal(admin.user_id, "admin", EVERY, False))
    assert admin_client.post(f"/api/v1/users/{beta}/disable").json()["error"] == "last_admin"


@pytest.mark.parametrize("action", ["disable", "delete"])
def test_an_admin_cannot_disable_or_delete_their_own_account(
    admin_client: TestClient, action: str
) -> None:
    admin = _as_admin(admin_client)
    path = f"/api/v1/users/{admin.user_id}"
    answer = (
        admin_client.post(f"{path}/disable") if action == "disable" else admin_client.delete(path)
    )

    assert answer.status_code == 409
    assert answer.json()["error"] == "own_account"


def test_a_group_grants_its_features_to_its_members(admin_client: TestClient) -> None:
    beta = _user(admin_client)["id"]
    group_id = _group(admin_client, features=["images.write", "runs.start", "images.write"])
    added = admin_client.put(f"/api/v1/groups/{group_id}/members/{beta}")
    with Session(_engine(admin_client)) as session:
        principal = users.principal_of(session, beta)

    assert added.json()["features"] == ["images.write", "runs.start"]
    assert [member["name"] for member in added.json()["members"]] == ["beta"]
    assert principal is not None
    assert principal.features == {Feature.IMAGES_WRITE, Feature.RUNS_START}
    assert admin_client.get(f"/api/v1/users/{beta}").json()["groups"][0]["name"] == "builders"


def test_a_group_is_renamed_and_its_features_replaced(admin_client: TestClient) -> None:
    group_id = _group(admin_client)
    _group(admin_client, name="readers")

    changed = admin_client.patch(
        f"/api/v1/groups/{group_id}", json={"name": "makers", "features": ["policies.write"]}
    )
    taken = admin_client.patch(f"/api/v1/groups/{group_id}", json={"name": "readers"})
    unknown = admin_client.patch(f"/api/v1/groups/{group_id}", json={"features": ["root"]})

    assert changed.json()["name"] == "makers"
    assert changed.json()["features"] == ["policies.write"]
    assert taken.json()["error"] == "group_name_taken"
    assert unknown.status_code == 422


def test_the_admins_group_cannot_be_changed_or_deleted(admin_client: TestClient) -> None:
    admins = _admins_id(admin_client)
    group = admin_client.get(f"/api/v1/groups/{admins}").json()

    changed = admin_client.patch(f"/api/v1/groups/{admins}", json={"features": []})
    deleted = admin_client.delete(f"/api/v1/groups/{admins}")

    assert group["builtin"] is True
    assert group["features"] == sorted(EVERY)
    assert changed.json()["error"] == deleted.json()["error"] == "builtin_group"


def test_a_delete_leaves_no_row_naming_the_user_or_the_group(admin_client: TestClient) -> None:
    beta = _user(admin_client)["id"]
    group_id = _group(admin_client)
    admin_client.put(f"/api/v1/groups/{group_id}/members/{beta}")
    admin_client.post(f"/api/v1/users/{beta}/password", json={"password": CHOSEN})

    assert admin_client.delete(f"/api/v1/users/{beta}").status_code == 204
    assert admin_client.delete(f"/api/v1/groups/{group_id}").status_code == 204
    with Session(_engine(admin_client)) as session:
        for model, column in users.USER_DEPENDENTS:
            assert session.exec(select(model).where(getattr(model, column) == beta)).all() == []
        for model, column in users.GROUP_DEPENDENTS:
            rows = session.exec(select(model).where(getattr(model, column) == group_id)).all()
            assert rows == []
        assert session.get(User, beta) is None
        assert session.get(Group, group_id) is None
    assert admin_client.get(f"/api/v1/users/{beta}").status_code == 404


def test_every_table_naming_a_user_or_a_group_is_cleaned_up_or_kept_as_history() -> None:
    tables = SQLModel.metadata.tables
    cleaned = {model.__tablename__ for model, _ in users.USER_DEPENDENTS + users.GROUP_DEPENDENTS}
    kept = {model.__tablename__ for model, _ in users.HISTORY}
    naming = {
        name
        for name, table in tables.items()
        if {"user_id", "group_id"} & set(table.columns.keys())
    }

    assert naming == (cleaned | kept) - {OperatorCredential.__tablename__}
    assert GroupFeature.__tablename__ in cleaned and GroupMember.__tablename__ in cleaned
    assert AuditEventUser.__tablename__ in kept


def test_a_member_cannot_be_added_to_a_missing_group_or_user(admin_client: TestClient) -> None:
    group_id = _group(admin_client)

    assert admin_client.put(f"/api/v1/groups/{group_id}/members/usr_missing").status_code == 404
    assert admin_client.put("/api/v1/groups/grp_missing/members/usr_missing").status_code == 404


def test_managing_users_needs_the_users_feature(client: TestClient) -> None:
    _act_as(client, Principal("usr_" + "b" * 32, "beta", frozenset({Feature.IMAGES_WRITE}), False))

    for method, path in (("GET", "/api/v1/users"), ("POST", "/api/v1/groups")):
        answer = client.request(method, path, json={"name": "x", "password": CHOSEN})
        assert answer.status_code == 403
        assert answer.json()["error"] == "feature_required"


@pytest.mark.parametrize(
    ("method", "path", "feature"),
    [
        ("POST", "/api/v1/images", Feature.IMAGES_WRITE),
        ("POST", "/api/v1/policies", Feature.POLICIES_WRITE),
        ("POST", "/api/v1/secrets", Feature.SECRETS_WRITE),
        ("POST", "/api/v1/runners/rnr_alpha/drain", Feature.RUNNERS_MANAGE),
        ("POST", "/api/v1/runs/run_alpha/merge", Feature.RUNS_MERGE),
        ("POST", "/api/v1/profiles/prof_alpha/runs", Feature.RUNS_START),
    ],
)
def test_a_change_without_its_feature_is_refused_before_it_runs(
    client: TestClient, method: str, path: str, feature: Feature
) -> None:
    _act_as(client, Principal("usr_" + "b" * 32, "beta", EVERY - {feature}, False))

    answer = client.request(method, path, json={})

    assert answer.status_code == 403
    assert answer.json()["error"] == "feature_required"


def test_reading_needs_no_feature(client: TestClient) -> None:
    _act_as(client, Principal("usr_" + "b" * 32, "beta", frozenset(), False))

    for path in ("/api/v1/runs", "/api/v1/images", "/api/v1/policies", "/api/v1/audit"):
        assert client.get(path).status_code == 200, path


def _calls(route: APIRoute | APIWebSocketRoute) -> list[Any]:
    found, pending = [], [route.dependant]
    while pending:
        dependant = pending.pop()
        found.append(dependant.call)
        pending.extend(dependant.dependencies)
    return found


def test_every_operator_route_that_changes_something_names_its_feature(settings: Any) -> None:
    unnamed = []
    for route in create_app().routes:
        if isinstance(route, APIRoute):
            calls = _calls(route)
            operator = require_principal in calls
            methods = route.methods or set()
            changes = bool(methods - {"GET", "HEAD"})
            if operator and changes and not any(isinstance(c, Requires) for c in calls):
                unnamed.append(f"{sorted(methods)} {route.path}")
        elif isinstance(route, APIWebSocketRoute) and route.path.endswith("/attach"):
            calls = _calls(route)
            assert require_operator_connection in calls
            assert any(isinstance(c, RequiresConnection) for c in calls), route.path

    assert unnamed == []


def test_an_attach_without_the_operate_feature_is_refused(client: TestClient) -> None:
    beta = Principal("usr_" + "b" * 32, "beta", EVERY - {Feature.RUNS_OPERATE}, False)
    cast(FastAPI, client.app).dependency_overrides[require_operator_connection] = lambda: beta

    with (
        pytest.raises(WebSocketDisconnect) as refused,
        client.websocket_connect("/api/v1/runs/run_alpha/attach"),
    ):
        pass

    assert refused.value.code == 1008


def test_a_user_change_is_audited_with_who_made_it(admin_client: TestClient) -> None:
    _user(admin_client)
    with Session(_engine(admin_client)) as session:
        event = session.exec(
            select(AuditEvent).where(
                AuditEvent.event == "user_created", AuditEvent.actor == "operator"
            )
        ).one()
        who = session.get(AuditEventUser, event.id)

    assert event.data["name"] == "beta"
    assert who is not None and who.user_name == "admin"
